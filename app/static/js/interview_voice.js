/**
 * interview_voice.js
 *
 * Continuous voice-only interview controller (Stage 13, Steps 1-2).
 * Connects the pure state machine in interview_flow.js with:
 *   1. Web Speech API TTS (window.speechSynthesis) for reading questions & transition cues
 *   2. Web Speech API STT (SpeechRecognition) with read-only live captions
 *   3. Echo prevention (recognition stopped while AI speaks, short acoustic tail delay)
 *   4. Chrome silence auto-restart, tab-visibility pause/resume, mic revocation fallback
 *   5. Double-submission guard and typed fallback when voice is unavailable
 */

document.addEventListener("DOMContentLoaded", function () {
  "use strict";

  const Flow = window.InterviewFlow;
  if (!Flow) {
    console.error("InterviewFlow module missing; falling back to typed mode.");
    return;
  }

  const { FLOW_CONFIG, STATES, transitionState, evaluateListeningTick } = Flow;
  const Metrics = window.InterviewMetrics || null;

  function syncRoom3dState(state) {
    try {
      if (window.InterviewRoom3D && typeof window.InterviewRoom3D.setFlowState === "function") {
        window.InterviewRoom3D.setFlowState(state);
      }
    } catch (e) {}
  }

  // Root & question metadata
  const rootEl = document.getElementById("voice-session-root");
  const questionTextElem = document.getElementById("question-text");
  const questionType = rootEl ? rootEl.dataset.questionType || "" : "";
  const isFollowup = rootEl ? rootEl.dataset.isFollowup === "1" : false;
  const isCodingQuestion = !isFollowup && Flow.isCodingQuestionType(questionType);
  const currentNumber = rootEl ? parseInt(rootEl.dataset.currentNumber || "1", 10) : 1;
  const totalQuestions = rootEl ? parseInt(rootEl.dataset.totalQuestions || "1", 10) : 1;
  const cameraFps = Math.max(1, parseInt((rootEl && rootEl.dataset.cameraFps) || "6", 10) || 6);
  const cameraDelegate = ((rootEl && rootEl.dataset.cameraDelegate) || "GPU").toUpperCase();
  const cameraDebug = rootEl ? rootEl.dataset.cameraDebug === "1" : false;
  const mediapipeWasmUrl = rootEl ? rootEl.dataset.mediapipeWasmUrl || "" : "";
  const mediapipeModelUrl = rootEl ? rootEl.dataset.mediapipeModelUrl || "" : "";
  const speechLang = (rootEl && rootEl.dataset.speechLang) || "en-IN";

  // Voice & Camera UI elements
  const voiceModePanel = document.getElementById("voice-mode-panel");
  const typedFallbackPanel = document.getElementById("typed-fallback-panel");
  const codingEditorPanel = document.getElementById("coding-editor-panel");
  const codingTextarea = document.getElementById("coding-textarea");
  const codingCharCount = document.getElementById("coding-char-count");
  const codingElapsedEl = document.getElementById("coding-elapsed");
  const btnSubmitCode = document.getElementById("btn-submit-code");
  const btnSkipCoding = document.getElementById("btn-skip-coding");
  const flowStatusBadge = document.getElementById("flow-status-badge");
  const flowStatusSubtext = document.getElementById("flow-status-subtext");
  const liveCaptionsEl = document.getElementById("live-captions");
  const noSpeechPromptEl = document.getElementById("no-speech-prompt");
  const autoplayPromptWrap = document.getElementById("autoplay-prompt-wrap");
  const btnHearQuestion = document.getElementById("btn-hear-question");
  const voiceFallbackMsg = document.getElementById("voice-fallback-msg");
  const voiceErrorNotice = document.getElementById("voice-error-notice");
  const cameraSelfViewBox = document.getElementById("camera-self-view-box");
  const cameraPreview = document.getElementById("camera-preview");
  const cameraStatusText = document.getElementById("camera-status-text");
  const btnToggleCameraView = document.getElementById("btn-toggle-camera-view");
  const cameraDebugOverlay = document.getElementById("camera-debug-overlay");

  // Always-visible buttons & end confirmation
  const btnToggleAiVoice = document.getElementById("btn-toggle-ai-voice");
  const btnRepeatQuestion = document.getElementById("btn-repeat-question");
  const btnDoneAnswering = document.getElementById("btn-done-answering");
  const btnEndInterview = document.getElementById("btn-end-interview");
  const endConfirmBox = document.getElementById("end-confirm-box");
  const btnCancelEnd = document.getElementById("btn-cancel-end");
  const endInterviewForm = document.getElementById("end-interview-form");

  // Answer form & hidden fields
  const form = document.getElementById("answer-form");
  const transcriptTextarea = document.getElementById("transcript");
  const inputMethodField = document.getElementById("input_method");
  const durationField = document.getElementById("speech_duration_ms");
  const pauseCountField = document.getElementById("long_pause_count");
  const isUnansweredField = document.getElementById("is_unanswered");
  const metricsJsonField = document.getElementById("metrics_json");

  // Controller state
  let flowState = STATES.IDLE;
  let isFallbackMode = false;
  let hasSubmitted = false;
  let recognition = null;
  let recognitionRunning = false;
  let ignoreRecognitionEnd = false;
  let pausedPreviousState = null;

  // AI Voice Synthesis Toggle State
  let isVoiceEnabled = true;
  try {
    isVoiceEnabled = localStorage.getItem("ai_interview_voice_enabled") !== "0";
  } catch (e) {
    isVoiceEnabled = true;
  }

  function updateVoiceToggleButton() {
    if (!btnToggleAiVoice) return;
    if (isVoiceEnabled) {
      btnToggleAiVoice.textContent = "🔊 Voice: On";
      btnToggleAiVoice.title = "Click to mute AI spoken question";
      btnToggleAiVoice.style.opacity = "1.0";
    } else {
      btnToggleAiVoice.textContent = "🔇 Voice: Muted";
      btnToggleAiVoice.title = "Click to unmute AI spoken question";
      btnToggleAiVoice.style.opacity = "0.75";
    }
  }
  updateVoiceToggleButton();

  // Timers
  let tickTimerId = null;
  let ttsSafetyTimerId = null;
  let autoplayCheckTimerId = null;
  let restartTimerId = null;
  let postSpeechDelayTimerId = null;
  let codingElapsedTimerId = null;
  let manualFallbackTimerId = null;
  let codingStartedAt = null;

  // Timing & delivery metrics
  let listeningStartedAt = null;
  let firstSpeechAt = null;
  let lastSpeechAt = null;
  let lastResultTimestamp = null;
  let activeSpeechSegmentStart = null;
  let accumulatedSpeechMs = 0;
  let longPauseCount = 0;
  let noSpeechPrompted = false;
  let monologuePrompted = false;

  // Transcript state
  const baseTranscript = transcriptTextarea ? transcriptTextarea.value.trim() : "";
  let finalTranscript = "";
  let interimTranscript = "";

  // Isolated Audio & Camera Metrics State (Steps 3-4)
  let mediaStream = null;
  let audioCtx = null;
  let analyserNode = null;
  let audioTimeData = null;
  let faceLandmarker = null;
  let faceLandmarkerReady = false;
  let audioSampleTimerId = null;
  let cameraSampleTimerId = null;
  let audioSamples = [];
  let cameraSamples = [];
  let cameraFrameTimesMs = [];
  let lastVideoTimestampMs = -1;
  let isCameraHidden = false;
  let cameraInitInFlight = false;

  /* =========================================================================
     UI Helpers
     ========================================================================= */

  /* =========================================================================
     Viva Demo Inspector Live Telemetry
     ========================================================================= */
  const vivaToggleBtn = document.getElementById("btn-toggle-viva-inspector");
  const vivaDrawer = document.getElementById("viva-inspector-drawer");
  const vivaCloseBtn = document.getElementById("btn-close-viva-inspector");

  const inspFlowState = document.getElementById("insp-flow-state");
  const inspFaceCount = document.getElementById("insp-face-count");
  const inspEyeContact = document.getElementById("insp-eye-contact");
  const inspEyeBar = document.getElementById("insp-eye-bar");
  const inspHeadSteadiness = document.getElementById("insp-head-steadiness");
  const inspHeadBar = document.getElementById("insp-head-bar");
  const inspCamFps = document.getElementById("insp-cam-fps");
  const inspWordCount = document.getElementById("insp-word-count");
  const inspWpm = document.getElementById("insp-wpm");
  const inspFillers = document.getElementById("insp-fillers");
  const inspPauses = document.getElementById("insp-pauses");

  function toggleVivaInspector() {
    if (vivaDrawer) {
      vivaDrawer.classList.toggle("open");
    }
  }

  if (vivaToggleBtn) {
    vivaToggleBtn.addEventListener("click", toggleVivaInspector);
  }
  if (vivaCloseBtn) {
    vivaCloseBtn.addEventListener("click", function () {
      if (vivaDrawer) vivaDrawer.classList.remove("open");
    });
  }

  // Hotkey support: Ctrl+I or F2 to toggle Viva Inspector
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey && (e.key === "i" || e.key === "I")) || e.key === "F2") {
      e.preventDefault();
      toggleVivaInspector();
    }
  });

  const FILLER_REGEXES = [
    /\bum\b/gi, /\buh\b/gi, /\bumm\b/gi, /\ber\b/gi, /\bah\b/gi,
    /\byou\s+know\b/gi, /\bi\s+mean\b/gi, /\bbasically\b/gi
  ];

  function updateVivaInspector() {
    if (!vivaDrawer) return;
    try {

    if (inspFlowState) {
      inspFlowState.textContent = flowState || "INITIALIZING";
      if (flowState === STATES.LISTENING) {
        inspFlowState.style.color = "#4ade80";
      } else if (flowState === STATES.ANALYZING) {
        inspFlowState.style.color = "#fbbf24";
      } else {
        inspFlowState.style.color = "#38bdf8";
      }
    }

    const combined = (getCombinedTranscript() || "").trim();
    const words = combined ? combined.split(/\s+/).filter(Boolean) : [];
    const wordCount = words.length;

    if (inspWordCount) {
      inspWordCount.textContent = wordCount + " words";
    }

    if (inspWpm && firstSpeechAt && wordCount > 0) {
      const mins = Math.max(0.05, (Date.now() - firstSpeechAt) / 60000);
      const curWpm = Math.round(wordCount / mins);
      inspWpm.textContent = curWpm + " WPM";
    }

    if (inspFillers) {
      let fCount = 0;
      let breakdown = [];
      FILLER_REGEXES.forEach(function (rgx) {
        const m = combined.match(rgx);
        if (m && m.length > 0) {
          fCount += m.length;
          breakdown.push(m[0].toLowerCase() + "×" + m.length);
        }
      });
      if (fCount > 0) {
        inspFillers.textContent = fCount + " (" + breakdown.join(", ") + ")";
        inspFillers.style.color = "#fbbf24";
      } else {
        inspFillers.textContent = "0 (clean)";
        inspFillers.style.color = "#4ade80";
      }
    }

    if (inspPauses) {
      inspPauses.textContent = String(longPauseCount || 0);
    }

    if (cameraSamples && cameraSamples.length > 0) {
      const lastSample = cameraSamples[cameraSamples.length - 1];
      if (inspFaceCount) {
        inspFaceCount.textContent = lastSample.faceVisible ? "1 (Centered)" : "0 (Not visible)";
        inspFaceCount.style.color = lastSample.faceVisible ? "#4ade80" : "#f87171";
      }

      if (Metrics) {
        const eyeCount = cameraSamples.filter(function (s) { return Metrics.isEyeContactFrame(s); }).length;
        const eyePct = Math.round((eyeCount / cameraSamples.length) * 100);
        if (inspEyeContact) inspEyeContact.textContent = eyePct + "%";
        if (inspEyeBar) inspEyeBar.style.width = eyePct + "%";

        const camSummary = typeof Metrics.summarizeCameraSamples === "function"
          ? Metrics.summarizeCameraSamples(cameraSamples)
          : null;
        const steadiness = camSummary && typeof camSummary.head_steadiness === "number"
          ? camSummary.head_steadiness
          : null;
        if (steadiness !== null) {
          if (inspHeadSteadiness) inspHeadSteadiness.textContent = Math.round(steadiness) + "%";
          if (inspHeadBar) inspHeadBar.style.width = Math.round(steadiness) + "%";
        }
      }

      if (inspCamFps && cameraFrameTimesMs && cameraFrameTimesMs.length > 0) {
        const lastDt = cameraFrameTimesMs[cameraFrameTimesMs.length - 1];
        inspCamFps.textContent = lastDt.toFixed(1) + " ms (" + cameraFps + " FPS)";
      }
    }
    } catch (inspErr) {
      if (cameraDebug) {
        console.debug("updateVivaInspector error:", inspErr);
      }
    }
  }

  function setStatusUI(badgeText, bgColor, textColor, subtext) {
    if (flowStatusBadge) {
      flowStatusBadge.textContent = badgeText;
      flowStatusBadge.style.background = bgColor;
      flowStatusBadge.style.color = textColor;
    }
    if (flowStatusSubtext && subtext !== undefined) {
      flowStatusSubtext.textContent = subtext;
    }
    updateVivaInspector();
  }

  function getCombinedTranscript() {
    const parts = [];
    if (baseTranscript) parts.push(baseTranscript);
    if (finalTranscript.trim()) parts.push(finalTranscript.trim());
    if (interimTranscript.trim()) parts.push(interimTranscript.trim());
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  let subtitleFadeTimerId = null;

  function renderLiveCaptions() {
    const combined = getCombinedTranscript();
    if (transcriptTextarea && !isFallbackMode) {
      transcriptTextarea.value = combined.slice(0, 3000);
    }
    if (!liveCaptionsEl) return;

    const isSubtitleMode = liveCaptionsEl.classList.contains("interview-3d-subtitle");
    if (isSubtitleMode) {
      if (subtitleFadeTimerId) {
        clearTimeout(subtitleFadeTimerId);
        subtitleFadeTimerId = null;
      }
      if (flowState === STATES.LISTENING && combined) {
        // Show the latest ~180 characters as a clean live subtitle that fades after silence
        const snippet = combined.length > 180 ? "…" + combined.slice(-177).trimStart() : combined;
        liveCaptionsEl.textContent = snippet;
        liveCaptionsEl.classList.add("is-visible");
        subtitleFadeTimerId = setTimeout(function () {
          liveCaptionsEl.classList.remove("is-visible");
        }, 2600);
      } else {
        liveCaptionsEl.classList.remove("is-visible");
      }
      return;
    }

    if (flowState === STATES.AI_SPEAKING && questionTextElem) {
      liveCaptionsEl.textContent = questionTextElem.textContent.trim();
      liveCaptionsEl.scrollTop = 0;
    } else if (combined) {
      liveCaptionsEl.textContent = combined;
      liveCaptionsEl.scrollTop = liveCaptionsEl.scrollHeight;
    } else if (flowState === STATES.LISTENING) {
      liveCaptionsEl.innerHTML =
        '<span style="color: var(--text-muted); font-style: italic;">Listening... start speaking your answer.</span>';
    } else {
      liveCaptionsEl.innerHTML =
        '<span style="color: var(--text-muted); font-style: italic;">Listening will start automatically after the question is read...</span>';
    }
  }

  function showErrorNotice(msg) {
    if (voiceErrorNotice) {
      voiceErrorNotice.textContent = msg;
      voiceErrorNotice.style.display = "block";
    }
  }

  function clearAllTimers() {
    if (tickTimerId) {
      clearInterval(tickTimerId);
      tickTimerId = null;
    }
    if (ttsSafetyTimerId) {
      clearTimeout(ttsSafetyTimerId);
      ttsSafetyTimerId = null;
    }
    if (autoplayCheckTimerId) {
      clearTimeout(autoplayCheckTimerId);
      autoplayCheckTimerId = null;
    }
    if (restartTimerId) {
      clearTimeout(restartTimerId);
      restartTimerId = null;
    }
    if (postSpeechDelayTimerId) {
      clearTimeout(postSpeechDelayTimerId);
      postSpeechDelayTimerId = null;
    }
    if (codingElapsedTimerId) {
      clearInterval(codingElapsedTimerId);
      codingElapsedTimerId = null;
    }
    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
  }

  function enterCodingEditorMode() {
    if (hasSubmitted) return;
    stopTickTimer();
    stopMetricsSampling();
    stopRecognitionSilently();
    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
    if (btnDoneAnswering) btnDoneAnswering.style.display = "none";
    stopAllMediaTracks();
    if (voiceModePanel) voiceModePanel.style.display = "none";
    if (typedFallbackPanel) typedFallbackPanel.style.display = "none";
    if (codingEditorPanel) codingEditorPanel.style.display = "block";
    if (inputMethodField) inputMethodField.value = "typed";
    if (metricsJsonField) metricsJsonField.value = "";
    if (!codingStartedAt) {
      codingStartedAt = Date.now();
    }
    if (codingElapsedTimerId) {
      clearInterval(codingElapsedTimerId);
    }
    codingElapsedTimerId = setInterval(function () {
      if (!codingElapsedEl || !codingStartedAt) return;
      const secs = Math.floor((Date.now() - codingStartedAt) / 1000);
      const mins = String(Math.floor(secs / 60)).padStart(2, "0");
      const rem = String(secs % 60).padStart(2, "0");
      codingElapsedEl.textContent = mins + ":" + rem;
    }, 1000);
    if (codingTextarea) {
      codingTextarea.focus();
    }
  }

  /* =========================================================================
     Isolated Audio & Camera Delivery Metrics (Steps 3-4, Never Breaks Flow)
     ========================================================================= */

  function stopMetricsSampling() {
    if (audioSampleTimerId) {
      clearInterval(audioSampleTimerId);
      audioSampleTimerId = null;
    }
    if (cameraSampleTimerId) {
      clearInterval(cameraSampleTimerId);
      cameraSampleTimerId = null;
    }
  }

  function stopCameraTracks() {
    stopMetricsSampling();
    try {
      if (mediaStream) {
        mediaStream.getVideoTracks().forEach(function (track) {
          try { track.stop(); } catch (e) {}
        });
      }
      if (cameraPreview) {
        cameraPreview.srcObject = null;
      }
    } catch (err) {}
  }

  function stopAllMediaTracks() {
    stopMetricsSampling();
    try {
      if (mediaStream) {
        mediaStream.getTracks().forEach(function (track) {
          try { track.stop(); } catch (e) {}
        });
        mediaStream = null;
      }
      if (cameraPreview) {
        cameraPreview.srcObject = null;
      }
      if (audioCtx && audioCtx.state !== "closed") {
        audioCtx.close().catch(function () {});
        audioCtx = null;
      }
      analyserNode = null;
      audioTimeData = null;
      if (faceLandmarker && typeof faceLandmarker.close === "function") {
        try { faceLandmarker.close(); } catch (e) {}
        faceLandmarker = null;
        faceLandmarkerReady = false;
      }
    } catch (err) {}
  }

  function setupAudioAnalyser(stream) {
    if (!stream || !Metrics) return;
    try {
      const audioTracks = stream.getAudioTracks();
      if (!audioTracks || audioTracks.length === 0) return;

      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;

      if (!audioCtx || audioCtx.state === "closed") {
        audioCtx = new AudioCtx();
      }
      if (audioCtx.state === "suspended" && typeof audioCtx.resume === "function") {
        audioCtx.resume().catch(function () {});
      }
      const source = audioCtx.createMediaStreamSource(new MediaStream(audioTracks));
      analyserNode = audioCtx.createAnalyser();
      analyserNode.fftSize = 1024;
      audioTimeData = new Float32Array(analyserNode.fftSize);
      source.connect(analyserNode);
    } catch (err) {
      analyserNode = null;
      audioTimeData = null;
    }
  }

  async function initMediaPipeLandmarker() {
    if (faceLandmarkerReady || isFollowup || hasSubmitted || isFallbackMode) return;
    try {
      const Vision = window.Vision;
      if (!Vision || !Vision.FilesetResolver || !Vision.FaceLandmarker || !mediapipeWasmUrl || !mediapipeModelUrl) {
        return;
      }
      const filesetResolver = await Vision.FilesetResolver.forVisionTasks(mediapipeWasmUrl);
      const baseOpts = {
        modelAssetPath: mediapipeModelUrl,
        delegate: cameraDelegate === "CPU" ? "CPU" : "GPU",
      };
      const landmarkerOpts = {
        baseOptions: baseOpts,
        runningMode: "VIDEO",
        numFaces: 1,
        outputFaceBlendshapes: true,
        outputFacialTransformationMatrixes: true,
      };

      try {
        faceLandmarker = await Vision.FaceLandmarker.createFromOptions(filesetResolver, landmarkerOpts);
      } catch (gpuErr) {
        // Automatic CPU fallback when GPU delegate fails
        if (baseOpts.delegate !== "CPU") {
          landmarkerOpts.baseOptions = { modelAssetPath: mediapipeModelUrl, delegate: "CPU" };
          faceLandmarker = await Vision.FaceLandmarker.createFromOptions(filesetResolver, landmarkerOpts);
        } else {
          throw gpuErr;
        }
      }
      faceLandmarkerReady = true;
      if (cameraStatusText) {
        cameraStatusText.textContent = "📷 Camera active (live local estimates)";
      }
    } catch (err) {
      faceLandmarker = null;
      faceLandmarkerReady = false;
      if (cameraStatusText) {
        cameraStatusText.textContent = "📷 Camera preview only (metrics unavailable)";
      }
    }
  }

  function attachCameraStreamUI(stream) {
    try {
      const videoTracks = stream ? stream.getVideoTracks() : [];
      if (!videoTracks || videoTracks.length === 0) {
        if (cameraSelfViewBox) cameraSelfViewBox.style.display = "none";
        if (btnToggleCameraView) btnToggleCameraView.style.display = "none";
        return false;
      }

      if (cameraPreview) {
        cameraPreview.srcObject = new MediaStream(videoTracks);
        cameraPreview.play().catch(function () {});
        cameraPreview.style.display = isCameraHidden ? "none" : "block";
      }
      if (cameraSelfViewBox) cameraSelfViewBox.style.display = "block";
      if (btnToggleCameraView) {
        btnToggleCameraView.style.display = "inline-flex";
        btnToggleCameraView.textContent = isCameraHidden ? "📷 Show camera" : "🙈 Hide camera";
      }

      // If webcam disconnects mid-interview, gracefully stop camera loop while voice continues
      videoTracks[0].addEventListener("ended", function () {
        if (cameraSampleTimerId) {
          clearInterval(cameraSampleTimerId);
          cameraSampleTimerId = null;
        }
        if (cameraStatusText) {
          cameraStatusText.textContent = "📷 Camera disconnected — continuing voice-only";
        }
      });
      return true;
    } catch (err) {
      return false;
    }
  }

  async function initAudioAndCameraMetrics() {
    if (cameraInitInFlight || hasSubmitted || isFallbackMode || document.hidden) return;
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") return;
    cameraInitInFlight = true;

    try {
      let acquired = null;
      if (!isFollowup) {
        try {
          acquired = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true },
            video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: "user" },
          });
        } catch (camOrMicErr) {
          // Camera denied or unavailable -> fall back cleanly to mic-only
          try {
            acquired = await navigator.mediaDevices.getUserMedia({
              audio: { echoCancellation: true, noiseSuppression: true },
            });
          } catch (micErr) {
            acquired = null;
          }
        }
      } else {
        try {
          acquired = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true },
          });
        } catch (err) {
          acquired = null;
        }
      }

      if (!acquired) return;
      if (hasSubmitted || isFallbackMode || document.hidden) {
        acquired.getTracks().forEach(function (t) {
          try { t.stop(); } catch (e) {}
        });
        return;
      }

      mediaStream = acquired;
      if (!isFollowup) {
        setupAudioAnalyser(mediaStream);
        const hasVideo = attachCameraStreamUI(mediaStream);
        if (hasVideo) {
          initMediaPipeLandmarker();
        }
      }
    } catch (err) {
      // Never allow media/metrics errors to interfere with interview flow
    } finally {
      cameraInitInFlight = false;
    }
  }

  function startMetricsSampling() {
    if (isFollowup || hasSubmitted || isFallbackMode || document.hidden || !Metrics) return;
    stopMetricsSampling();

    // 1. Audio RMS sampling loop (100 ms)
    try {
      if (analyserNode && audioTimeData) {
        const audioIntervalMs = Metrics.METRICS_CONFIG.AUDIO_SAMPLE_INTERVAL_MS || 100;
        audioSampleTimerId = setInterval(function () {
          if (flowState !== STATES.LISTENING || hasSubmitted || document.hidden || !analyserNode) return;
          try {
            analyserNode.getFloatTimeDomainData(audioTimeData);
            let sumSq = 0;
            for (let i = 0; i < audioTimeData.length; i++) {
              const v = audioTimeData[i];
              sumSq += v * v;
            }
            const rms = Math.sqrt(sumSq / audioTimeData.length);
            if (Number.isFinite(rms)) {
              audioSamples.push({ rms: rms, tMs: Date.now() });
            }
          } catch (err) {}
        }, audioIntervalMs);
      }
    } catch (err) {}

    // 2. Camera Face Landmarker sampling loop (CAMERA_SAMPLE_FPS)
    try {
      const camIntervalMs = Math.max(80, Math.round(1000 / cameraFps));
      cameraSampleTimerId = setInterval(function () {
        if (flowState !== STATES.LISTENING || hasSubmitted || document.hidden) return;
        if (!faceLandmarkerReady || !faceLandmarker || !cameraPreview || cameraPreview.readyState < 2) return;
        const videoTracks = mediaStream ? mediaStream.getVideoTracks() : [];
        if (!videoTracks || videoTracks.length === 0 || videoTracks[0].readyState !== "live") return;

        try {
          const ts = Math.max(lastVideoTimestampMs + 1, Math.floor(performance.now()));
          lastVideoTimestampMs = ts;
          const t0 = performance.now();
          const result = faceLandmarker.detectForVideo(cameraPreview, ts);
          const dt = performance.now() - t0;
          cameraFrameTimesMs.push(dt);

          const sample = Metrics.extractCameraFrameSample(result);
          cameraSamples.push(sample);
          updateVivaInspector();

          if (cameraDebug && cameraDebugOverlay) {
            const eyeOk = Metrics.isEyeContactFrame(sample);
            const avgDt =
              cameraFrameTimesMs.reduce(function (a, b) { return a + b; }, 0) /
              cameraFrameTimesMs.length;
            cameraDebugOverlay.textContent =
              "DEBUG | face_visible=" + sample.faceVisible +
              " | eye_contact=" + eyeOk +
              " | yaw=" + (sample.yawDeg !== null ? sample.yawDeg + "°" : "--") +
              " | pitch=" + (sample.pitchDeg !== null ? sample.pitchDeg + "°" : "--") +
              " | smile=" + (sample.smileScore !== null ? sample.smileScore : "--") +
              " | avg_frame=" + avgDt.toFixed(1) + "ms";
          }
        } catch (err) {}
      }, camIntervalMs);
    } catch (err) {}
  }

  /* =========================================================================
     Typed Fallback Mode (Unsupported Browser or Mic Permission Denied)
     ========================================================================= */

  function enterTypedFallback(reasonMsg, isError) {
    if (isFallbackMode || hasSubmitted) return;
    isFallbackMode = true;

    clearAllTimers();
    stopAllMediaTracks();
    stopRecognitionSilently();
    flowState = transitionState(flowState, "FALLBACK_TYPED");

    // Preserve any partial speech already recognized before the error
    const partial = getCombinedTranscript();
    if (transcriptTextarea) {
      if (partial && !transcriptTextarea.value.trim()) {
        transcriptTextarea.value = partial;
      }
      transcriptTextarea.required = true;
    }

    if (inputMethodField) inputMethodField.value = "typed";
    if (isUnansweredField) isUnansweredField.value = "0";
    if (durationField) durationField.value = "0";
    if (pauseCountField) pauseCountField.value = "0";

    if (voiceModePanel) voiceModePanel.style.display = "none";
    if (typedFallbackPanel) typedFallbackPanel.style.display = "block";
    if (noSpeechPromptEl) noSpeechPromptEl.style.display = "none";
    if (btnDoneAnswering) btnDoneAnswering.style.display = "none";

    if (isError && reasonMsg) {
      showErrorNotice(reasonMsg);
    } else if (voiceFallbackMsg) {
      if (reasonMsg) {
        voiceFallbackMsg.innerHTML = "ℹ️ <strong>Typed Fallback Mode:</strong> " + reasonMsg;
      }
      voiceFallbackMsg.style.display = "block";
    }

    if (transcriptTextarea) {
      transcriptTextarea.focus();
    }
  }

  /* =========================================================================
     Text-to-Speech (Question & Transition Cue)
     ========================================================================= */

  let availableVoices = [];

  function loadVoices() {
    if ("speechSynthesis" in window) {
      availableVoices = window.speechSynthesis.getVoices();
    }
  }

  if ("speechSynthesis" in window) {
    loadVoices();
    window.speechSynthesis.onvoiceschanged = loadVoices;
  }

  function getPreferredVoice() {
    if (!availableVoices.length && "speechSynthesis" in window) {
      availableVoices = window.speechSynthesis.getVoices();
    }
    return (
      availableVoices.find((v) => v.lang === "en-IN" && v.localService) ||
      availableVoices.find((v) => v.lang === "en-US" && v.localService) ||
      availableVoices.find((v) => v.lang === "en-IN") ||
      availableVoices.find((v) => v.lang === "en-US") ||
      availableVoices.find((v) => v.lang && v.lang.startsWith("en")) ||
      null
    );
  }

  let autoplayUnlockBound = false;
  function bindAutoplayUnlock() {
    if (autoplayUnlockBound) return;
    autoplayUnlockBound = true;
    function unlockHandler() {
      document.removeEventListener("pointerdown", unlockHandler);
      document.removeEventListener("keydown", unlockHandler);
      autoplayUnlockBound = false;
      if (!hasSubmitted && flowState === STATES.AI_SPEAKING && autoplayPromptWrap && autoplayPromptWrap.style.display !== "none") {
        autoplayPromptWrap.style.display = "none";
        speakQuestion();
      }
    }
    document.addEventListener("pointerdown", unlockHandler, { once: true });
    document.addEventListener("keydown", unlockHandler, { once: true });
  }

  function speakUtterance(text, options) {
    const opts = options || {};
    const onDone = typeof opts.onDone === "function" ? opts.onDone : function () {};
    const checkAutoplay = Boolean(opts.checkAutoplay);
    const maxWaitMs = opts.maxWaitMs || 20000;

    if (!isVoiceEnabled || !("speechSynthesis" in window) || !text) {
      onDone();
      return;
    }

    const wasBusy = window.speechSynthesis.speaking || window.speechSynthesis.pending;
    window.speechSynthesis.cancel();

    let finished = false;
    let started = false;

    function finishOnce() {
      if (finished) return;
      finished = true;
      if (ttsSafetyTimerId) {
        clearTimeout(ttsSafetyTimerId);
        ttsSafetyTimerId = null;
      }
      if (autoplayCheckTimerId) {
        clearTimeout(autoplayCheckTimerId);
        autoplayCheckTimerId = null;
      }
      onDone();
    }

    const utterance = new SpeechSynthesisUtterance(text);
    utterance.rate = 0.95;
    utterance.pitch = 1.0;

    const voice = getPreferredVoice();
    if (voice) {
      utterance.voice = voice;
      utterance.lang = voice.lang;
    } else {
      utterance.lang = "en-US";
    }

    utterance.onstart = function () {
      started = true;
      if (autoplayPromptWrap) autoplayPromptWrap.style.display = "none";
    };

    utterance.onend = finishOnce;
    utterance.onerror = finishOnce;

    // Safety timeout in case the browser never fires onend
    ttsSafetyTimerId = setTimeout(finishOnce, maxWaitMs);

    if (checkAutoplay) {
      autoplayCheckTimerId = setTimeout(function () {
        if (!started && !finished && !document.hidden && !window.speechSynthesis.speaking) {
          // Autoplay was blocked: cancel the stalled utterance and prompt user to click
          finished = true;
          if (ttsSafetyTimerId) {
            clearTimeout(ttsSafetyTimerId);
            ttsSafetyTimerId = null;
          }
          window.speechSynthesis.cancel();
          if (autoplayPromptWrap) autoplayPromptWrap.style.display = "block";
          bindAutoplayUnlock();
          setStatusUI(
            "🔊 Tap to start",
            "#dbeafe",
            "#1e40af",
            "Click anywhere or 'Tap to start' so AI voice can speak."
          );
        }
      }, 1200);
    }

    function doSpeak() {
      if (finished) return;
      try {
        window.speechSynthesis.speak(utterance);
        window.speechSynthesis.resume();
      } catch (err) {
        finishOnce();
      }
    }

    if (wasBusy) {
      setTimeout(doSpeak, 60);
    } else {
      doSpeak();
    }
  }

  function speakQuestion() {
    if (hasSubmitted) return;

    // Echo prevention: ensure STT and metrics sampling are stopped while AI speaks
    stopTickTimer();
    stopMetricsSampling();
    stopRecognitionSilently();
    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
    if (btnDoneAnswering) btnDoneAnswering.style.display = "none";

    if (!isFallbackMode) {
      flowState =
        flowState === STATES.IDLE
          ? transitionState(flowState, "START_SPEAKING")
          : transitionState(flowState, "REPEAT_QUESTION");
      if (flowState !== STATES.AI_SPEAKING) {
        flowState = STATES.AI_SPEAKING;
      }

      setStatusUI("🔊 AI speaking", "#dbeafe", "#1e40af", "Listen to the question...");
      renderLiveCaptions();
      syncRoom3dState(flowState);
    }

    const bridgeText = (rootEl && rootEl.dataset.conversationalBridge) ? rootEl.dataset.conversationalBridge.trim() : "";
    const questionText = questionTextElem ? questionTextElem.textContent.trim() : "";

    let textToSpeak = questionText;
    if (bridgeText && !isFallbackMode) {
      textToSpeak = bridgeText + ". " + questionText;
    }

    if (!isVoiceEnabled || !("speechSynthesis" in window) || !textToSpeak) {
      if (isCodingQuestion) {
        enterCodingEditorMode();
      } else if (!isFallbackMode) {
        startListening();
      }
      return;
    }

    const estimatedMaxMs = Math.min(25000, Math.max(7000, textToSpeak.split(/\s+/).length * 700 + 3500));

    speakUtterance(textToSpeak, {
      checkAutoplay: !isFallbackMode && !isCodingQuestion,
      maxWaitMs: estimatedMaxMs,
      onDone: function () {
        if (hasSubmitted || document.hidden) return;
        if (isCodingQuestion) {
          speakUtterance(FLOW_CONFIG.CODING_PROMPT_MESSAGE, {
            checkAutoplay: false,
            maxWaitMs: 8000,
            onDone: function () {
              if (!hasSubmitted) {
                enterCodingEditorMode();
              }
            },
          });
          return;
        }
        if (isFallbackMode) return;
        if (flowState !== STATES.AI_SPEAKING) return;

        // Short acoustic tail delay so speaker echo clears before mic opens
        postSpeechDelayTimerId = setTimeout(function () {
          if (!hasSubmitted && !isFallbackMode && !document.hidden && flowState === STATES.AI_SPEAKING) {
            startListening();
          }
        }, 180);
      },
    });
  }

  /* =========================================================================
     Speech-to-Text (Continuous Listening + State Machine Tick)
     ========================================================================= */

  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;

  function stopRecognitionSilently() {
    if (restartTimerId) {
      clearTimeout(restartTimerId);
      restartTimerId = null;
    }
    if (!recognition) return;
    ignoreRecognitionEnd = true;
    try {
      recognition.stop();
    } catch (err) {}
    recognitionRunning = false;
  }

  function safeStartRecognition() {
    if (!recognition || recognitionRunning || hasSubmitted || isFallbackMode || document.hidden) {
      return;
    }
    if (flowState !== STATES.LISTENING) {
      return;
    }
    ignoreRecognitionEnd = false;
    try {
      recognition.start();
      recognitionRunning = true;
    } catch (err) {
      // Recognition may still be winding down; onend will handle restart if needed
    }
  }

  function stopTickTimer() {
    if (tickTimerId) {
      clearInterval(tickTimerId);
      tickTimerId = null;
    }
  }

  function startListening() {
    if (hasSubmitted || isFallbackMode || isCodingQuestion || document.hidden) return;
    if (!SpeechRecognition) {
      enterTypedFallback("Voice input is not supported in this browser. You can type your answer below.", false);
      return;
    }

    if (flowState === STATES.AI_SPEAKING) {
      flowState = transitionState(flowState, "SPEECH_ENDED");
    } else if (flowState === STATES.IDLE) {
      flowState = transitionState(flowState, "START_LISTENING");
    }

    if (flowState !== STATES.LISTENING) {
      return;
    }

    const now = Date.now();
    if (listeningStartedAt === null) {
      listeningStartedAt = now;
    }
    // If resuming after tab-hidden or repeat-question after already speaking, refresh gap anchors
    if (firstSpeechAt !== null) {
      lastSpeechAt = now;
      lastResultTimestamp = now;
      activeSpeechSegmentStart = now;
    }

    setStatusUI("🎙️ Listening", "#dcfce7", "#166534", "Speak your answer clearly...");
    renderLiveCaptions();
    syncRoom3dState(flowState);
    if (inputMethodField) inputMethodField.value = "voice";

    safeStartRecognition();
    startMetricsSampling();
    stopTickTimer();
    tickTimerId = setInterval(onFlowTick, FLOW_CONFIG.TICK_INTERVAL_MS);

    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
    if (btnDoneAnswering) {
      btnDoneAnswering.style.display = "none";
      btnDoneAnswering.disabled = false;
      manualFallbackTimerId = setTimeout(function () {
        if (flowState === STATES.LISTENING && !hasSubmitted && !isFallbackMode && btnDoneAnswering) {
          btnDoneAnswering.style.display = "inline-flex";
        }
      }, 10000);
    }
  }

  function onFlowTick() {
    if (flowState !== STATES.LISTENING || hasSubmitted || isFallbackMode || document.hidden) {
      return;
    }

    const decision = evaluateListeningTick({
      now: Date.now(),
      listeningStartedAt: listeningStartedAt,
      firstSpeechAt: firstSpeechAt,
      lastSpeechAt: lastSpeechAt,
      transcript: getCombinedTranscript(),
      questionType: questionType,
      noSpeechPrompted: noSpeechPrompted,
      monologuePrompted: monologuePrompted,
    });

    if (decision.action === "prompt_no_speech") {
      noSpeechPrompted = true;
      if (noSpeechPromptEl) {
        noSpeechPromptEl.textContent = decision.message || FLOW_CONFIG.NO_SPEECH_PROMPT_MESSAGE;
        noSpeechPromptEl.style.display = "block";
      }
    } else if (decision.action === "prompt_monologue") {
      monologuePrompted = true;
      if (noSpeechPromptEl) {
        noSpeechPromptEl.textContent = decision.message || FLOW_CONFIG.MONOLOGUE_ALERT_MESSAGE;
        noSpeechPromptEl.style.display = "block";
      }
    } else if (decision.action === "end_silence") {
      handleAnswerComplete(false, "silence_timeout");
    } else if (decision.action === "end_max_time") {
      handleAnswerComplete(false, "max_duration");
    } else if (decision.action === "end_unanswered") {
      handleAnswerComplete(true, "no_speech_timeout");
    }
  }

  function handleRepeatTranscriptRequest() {
    finalTranscript = "";
    interimTranscript = "";
    firstSpeechAt = null;
    lastSpeechAt = null;
    lastResultTimestamp = null;
    activeSpeechSegmentStart = null;
    noSpeechPrompted = false;
    monologuePrompted = false;
    if (noSpeechPromptEl) noSpeechPromptEl.style.display = "none";
    renderLiveCaptions();
    updateVivaInspector();
    console.info("[VoiceInterview] Repeat request detected; replaying question with TTS.");
    speakQuestion();
  }

  function handleAnswerComplete(isUnanswered, endReason) {
    if (hasSubmitted) return;
    if (
      flowState === STATES.ANSWER_ENDING ||
      flowState === STATES.SUBMITTING ||
      flowState === STATES.FINISHED
    ) {
      return;
    }

    const currentTranscript = getCombinedTranscript().trim();
    if (Flow.isRepeatRequest && Flow.isRepeatRequest(currentTranscript)) {
      handleRepeatTranscriptRequest();
      return;
    }

    // Never mark as unanswered if candidate actually spoke words
    if (currentTranscript.length > 0 && Flow.countWords(currentTranscript) >= 1) {
      isUnanswered = false;
    }

    console.info("[VoiceInterview] Answer ended:", {
      reason: endReason || "unknown",
      isUnanswered: Boolean(isUnanswered),
      wordCount: Flow.countWords(currentTranscript),
    });

    flowState = transitionState(flowState, "END_ANSWER");
    stopTickTimer();
    stopMetricsSampling();
    stopRecognitionSilently();
    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
    if (btnDoneAnswering) btnDoneAnswering.style.display = "none";

    if (activeSpeechSegmentStart !== null) {
      accumulatedSpeechMs += Date.now() - activeSpeechSegmentStart;
      activeSpeechSegmentStart = null;
    }

    if (btnRepeatQuestion) btnRepeatQuestion.disabled = true;
    if (btnEndInterview) btnEndInterview.disabled = true;
    if (btnDoneAnswering) {
      btnDoneAnswering.disabled = true;
      btnDoneAnswering.style.display = "none";
    }
    if (manualFallbackTimerId) {
      clearTimeout(manualFallbackTimerId);
      manualFallbackTimerId = null;
    }
    if (noSpeechPromptEl) noSpeechPromptEl.style.display = "none";

    setStatusUI(
      "⏳ Processing",
      "#fef3c7",
      "#92400e",
      isUnanswered ? "No speech detected — moving on..." : "Saving your answer..."
    );

    submitAnswerForm(isUnanswered);
  }

  function submitAnswerForm(isUnanswered) {
    if (hasSubmitted) return;
    hasSubmitted = true;
    flowState = transitionState(flowState, "SUBMIT");
    syncRoom3dState(flowState);

    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }

    const finalText = getCombinedTranscript().trim().slice(0, 3000);
    const actualWords = Flow.countWords(finalText);
    const hasSpokenText = actualWords > 0;
    isUnanswered = !hasSpokenText;

    if (inputMethodField) inputMethodField.value = "voice";
    if (isUnansweredField) isUnansweredField.value = hasSpokenText ? "0" : "1";

    if (transcriptTextarea) {
      transcriptTextarea.required = false;
      transcriptTextarea.value = hasSpokenText ? finalText : "";
    }

    if (durationField) {
      durationField.value = hasSpokenText ? String(Math.max(0, Math.round(accumulatedSpeechMs))) : "0";
    }
    if (pauseCountField) {
      let resolvedLongPauses = longPauseCount;
      if (
        hasSpokenText &&
        !isFollowup &&
        !isFallbackMode &&
        Metrics &&
        typeof Metrics.countLongPausesFromAudioSamples === "function" &&
        audioSamples.length > 0
      ) {
        resolvedLongPauses = Metrics.countLongPausesFromAudioSamples(
          audioSamples,
          FLOW_CONFIG.LONG_PAUSE_THRESHOLD_MS
        );
      }
      pauseCountField.value = hasSpokenText ? String(resolvedLongPauses) : "0";
    }
    if (metricsJsonField) {
      if (hasSpokenText && !isFollowup && !isFallbackMode && Metrics) {
        try {
          const metricsPayload = Metrics.buildAnswerMetricsPayload(audioSamples, cameraSamples);
          metricsJsonField.value =
            metricsPayload.audio_used || metricsPayload.camera_used
              ? JSON.stringify(metricsPayload)
              : "";
        } catch (err) {
          metricsJsonField.value = "";
        }
      } else {
        metricsJsonField.value = "";
      }
    }

    if (cameraDebug && cameraFrameTimesMs.length > 0) {
      const avgFrameMs =
        cameraFrameTimesMs.reduce(function (a, b) { return a + b; }, 0) /
        cameraFrameTimesMs.length;
      console.log(
        "[MediaPipe] avg frame time:",
        avgFrameMs.toFixed(2),
        "ms across",
        cameraFrameTimesMs.length,
        "frames"
      );
    }

    // Stop camera & mic tracks immediately once answer capture finishes
    try {
      stopAllMediaTracks();
    } catch (e) {}

    if (!form) return;

    function recoverFromSubmitStall(msg) {
      hasSubmitted = false;
      flowState = STATES.LISTENING;
      if (btnRepeatQuestion) btnRepeatQuestion.disabled = false;
      if (btnEndInterview) btnEndInterview.disabled = false;
      if (btnDoneAnswering) {
        btnDoneAnswering.disabled = false;
        btnDoneAnswering.style.display = "inline-flex";
      }
      setStatusUI("🎙️ Listening", "#dcfce7", "#166534", msg || "Connection issue — click 'Done answering' to retry.");
      showErrorNotice(msg || "Could not advance automatically. Click 'Done answering' to retry.");
    }

    if (typeof window.fetch === "function") {
      let safetyNavTimerId = null;
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      const abortTimerId = controller
        ? setTimeout(function () {
            try { controller.abort(); } catch (e) {}
          }, 8000)
        : null;

      function goToNextScreen(url) {
        if (safetyNavTimerId) { clearTimeout(safetyNavTimerId); safetyNavTimerId = null; }
        if (abortTimerId) { clearTimeout(abortTimerId); }
        if ("speechSynthesis" in window) { window.speechSynthesis.cancel(); }
        const rawTarget = url || window.location.href;
        try {
          const currentUrlObj = new URL(window.location.href);
          const targetUrlObj = new URL(rawTarget, window.location.origin);
          if (targetUrlObj.pathname === currentUrlObj.pathname) {
            targetUrlObj.searchParams.set("_nav", Date.now().toString());
            window.location.replace(targetUrlObj.toString());
          } else {
            window.location.href = targetUrlObj.toString();
          }
        } catch (e) {
          window.location.reload();
        }
      }

      safetyNavTimerId = setTimeout(function () {
        console.warn("Processing watchdog fired (12s) — falling back to native submit.");
        try {
          form.submit();
        } catch (e) {
          recoverFromSubmitStall("Submission timed out. Click 'Done answering' to continue.");
        }
      }, 12000);

      const bodyParams = new URLSearchParams(new FormData(form));
      const fetchOpts = {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-Requested-With": "fetch",
          "Accept": "application/json",
        },
        body: bodyParams,
      };
      if (controller) fetchOpts.signal = controller.signal;

      const tFetchStart = performance.now();
      if (cameraDebug) {
        console.log("[TIMING] fetch POST start", form.action, "t=", tFetchStart.toFixed(1));
      }
      window
        .fetch(form.action, fetchOpts)
        .then(function (res) {
          if (abortTimerId) clearTimeout(abortTimerId);
          if (safetyNavTimerId) { clearTimeout(safetyNavTimerId); safetyNavTimerId = null; }
          const ctype = (res.headers && res.headers.get("content-type")) || "";
          if (!res.ok && res.status >= 400) {
            if (ctype.indexOf("application/json") !== -1) {
              return res.json().then(function (errData) {
                recoverFromSubmitStall((errData && errData.error) || ("Server returned status " + res.status + ". Click 'Done answering' to retry."));
              });
            }
            recoverFromSubmitStall("Server returned status " + res.status + ". Click 'Done answering' to retry.");
            return;
          }
          if (ctype.indexOf("application/json") !== -1) {
            return res.json().then(function (data) {
              if (!data || !data.next_url) {
                recoverFromSubmitStall((data && data.error) || "Invalid server response. Click 'Done answering' to retry.");
                return;
              }
              if (cameraDebug) {
                console.log("[TIMING] fetch JSON next_url", data.next_url, "elapsed_ms=", (performance.now() - tFetchStart).toFixed(1));
              }
              goToNextScreen(data.next_url);
            });
          }
          if (cameraDebug) {
            console.log("[TIMING] fetch POST response", res.status, res.url, "elapsed_ms=", (performance.now() - tFetchStart).toFixed(1));
          }
          goToNextScreen(res.url || window.location.href);
        })
        .catch(function (err) {
          if (abortTimerId) clearTimeout(abortTimerId);
          if (safetyNavTimerId) { clearTimeout(safetyNavTimerId); safetyNavTimerId = null; }
          console.warn("Voice answer fetch failed, falling back to native form submit:", err);
          try {
            form.submit();
          } catch (e) {
            recoverFromSubmitStall("Network error while saving. Click 'Done answering' to retry.");
          }
        });
      return;
    }

    form.submit();
  }

  /* =========================================================================
     Initialize SpeechRecognition (if supported)
     ========================================================================= */

  if (!SpeechRecognition) {
    enterTypedFallback(
      "Voice input is optimized for Google Chrome or Microsoft Edge. You can type your answer below.",
      false
    );
  } else {
    recognition = new SpeechRecognition();
    recognition.lang = speechLang;
    recognition.continuous = true;
    recognition.interimResults = true;

    recognition.onstart = function () {
      recognitionRunning = true;
    };

    recognition.onresult = function (event) {
      if (flowState !== STATES.LISTENING || hasSubmitted || isFallbackMode) {
        return;
      }

      const now = Date.now();
      const prevCombined = getCombinedTranscript();
      let addedFinal = "";
      let newInterim = "";

      for (let i = event.resultIndex; i < event.results.length; ++i) {
        const part = event.results[i][0].transcript;
        if (event.results[i].isFinal) {
          addedFinal += part + " ";
          finalTranscript += part + " ";
        } else {
          newInterim += part;
        }
      }
      interimTranscript = newInterim;

      const combined = getCombinedTranscript();
      if (addedFinal.trim().length > 0 && Flow.isRepeatRequest && Flow.isRepeatRequest(combined)) {
        handleRepeatTranscriptRequest();
        return;
      }
      const hasNewSpeechInEvent =
        (addedFinal.trim().length > 0 || newInterim.trim().length > 0) &&
        combined !== prevCombined;
      renderLiveCaptions();
      updateVivaInspector();

      if (combined.length > 0 && hasNewSpeechInEvent) {
        if (firstSpeechAt === null) {
          firstSpeechAt = now;
          activeSpeechSegmentStart = now;
          if (noSpeechPromptEl) noSpeechPromptEl.style.display = "none";
        }

        if (lastResultTimestamp !== null) {
          const gap = now - lastResultTimestamp;
          if (gap >= FLOW_CONFIG.LONG_PAUSE_THRESHOLD_MS) {
            longPauseCount += 1;
            if (pauseCountField) pauseCountField.value = String(longPauseCount);
          }
        }

        lastResultTimestamp = now;
        lastSpeechAt = now;

        // Guard against exceeding server's 3000-character limit during long answers
        if (combined.length >= 2950) {
          handleAnswerComplete(false, "max_length");
        }
      }
    };

    // Chrome stops recognition on silence: commit interim words and auto-restart without losing transcript
    recognition.onend = function () {
      recognitionRunning = false;
      if (ignoreRecognitionEnd) {
        ignoreRecognitionEnd = false;
        return;
      }
      if (flowState === STATES.LISTENING && !hasSubmitted && !isFallbackMode && !document.hidden) {
        if (interimTranscript && interimTranscript.trim().length > 0) {
          finalTranscript += interimTranscript.trim() + " ";
          interimTranscript = "";
          renderLiveCaptions();
        }
        console.info("[VoiceInterview] SpeechRecognition onend while LISTENING; restarting and preserving transcript.");
        restartTimerId = setTimeout(function () {
          safeStartRecognition();
        }, 60);
      }
    };

    recognition.onerror = function (event) {
      console.warn("[VoiceInterview] SpeechRecognition onerror:", event.error);
      if (event.error === "no-speech") {
        // Expected on silence; listening tick handles 15s prompt & 30s timeout
        return;
      }
      if (event.error === "aborted" && ignoreRecognitionEnd) {
        return;
      }

      if (event.error === "not-allowed" || event.error === "service-not-allowed") {
        enterTypedFallback(
          "Microphone permission was denied or revoked. Please allow microphone access in your browser or type your answer below.",
          true
        );
      } else if (event.error === "audio-capture") {
        enterTypedFallback(
          "No working microphone detected (it may have been unplugged). You can type your answer below.",
          true
        );
      } else if (event.error === "network") {
        enterTypedFallback(
          "Network issue with the browser speech service. You can continue typing your answer below.",
          true
        );
      }
    };
  }

  /* =========================================================================
     Edge Cases: Tab Visibility, Mic Unplug, Controls, Exit Cleanup
     ========================================================================= */

  const tabSwitchField = document.getElementById("tab_switch_count");
  let tabSwitchCount = parseInt((tabSwitchField && tabSwitchField.value) || "0", 10) || 0;

  // Pause cleanly & stop all camera tracks when tab is hidden, logging tab switches for proctoring
  document.addEventListener("visibilitychange", function () {
    if (document.hidden && !hasSubmitted) {
      tabSwitchCount += 1;
      if (tabSwitchField) {
        tabSwitchField.value = tabSwitchCount.toString();
      }
      const inspTabSwitches = document.getElementById("insp-tab-switches");
      if (inspTabSwitches) {
        inspTabSwitches.textContent = tabSwitchCount + " switch(es) detected";
        inspTabSwitches.style.color = "#f87171";
      }
    }

    if (hasSubmitted || isFallbackMode || isCodingQuestion) return;

    if (document.hidden) {
      stopCameraTracks();
      if (flowState === STATES.AI_SPEAKING || flowState === STATES.LISTENING) {
        pausedPreviousState = flowState;
        clearAllTimers();
        if ("speechSynthesis" in window) {
          window.speechSynthesis.cancel();
        }
        stopRecognitionSilently();
        if (activeSpeechSegmentStart !== null) {
          accumulatedSpeechMs += Date.now() - activeSpeechSegmentStart;
          activeSpeechSegmentStart = null;
        }
        setStatusUI(
          "⏸️ Paused",
          "#f1f5f9",
          "#475569",
          "Tab hidden — return to this tab to resume."
        );
      }
    } else if (pausedPreviousState) {
      const prev = pausedPreviousState;
      pausedPreviousState = null;
      // Re-acquire mic & optional camera cleanly when returning to tab
      initAudioAndCameraMetrics();
      if (prev === STATES.AI_SPEAKING) {
        speakQuestion();
      } else if (prev === STATES.LISTENING) {
        startListening();
      }
    }
  });

  // Hide / show mirrored self-view button (display only)
  if (btnToggleCameraView && cameraPreview) {
    btnToggleCameraView.addEventListener("click", function () {
      isCameraHidden = !isCameraHidden;
      cameraPreview.style.display = isCameraHidden ? "none" : "block";
      btnToggleCameraView.textContent = isCameraHidden ? "📷 Show camera" : "🙈 Hide camera";
    });
  }

  // Detect microphone unplugged mid-session
  if (navigator.mediaDevices && typeof navigator.mediaDevices.addEventListener === "function") {
    navigator.mediaDevices.addEventListener("devicechange", function () {
      if (isFallbackMode || hasSubmitted) return;
      if (typeof navigator.mediaDevices.enumerateDevices !== "function") return;
      navigator.mediaDevices
        .enumerateDevices()
        .then(function (devices) {
          const hasMic = devices.some(function (d) {
            return d.kind === "audioinput";
          });
          if (!hasMic) {
            enterTypedFallback(
              "Your microphone appears to have been disconnected. You can finish typing your answer below.",
              true
            );
          }
        })
        .catch(function () {});
    });
  }

  // AI Voice Synthesis Toggle Button
  if (btnToggleAiVoice) {
    btnToggleAiVoice.addEventListener("click", function () {
      isVoiceEnabled = !isVoiceEnabled;
      try {
        localStorage.setItem("ai_interview_voice_enabled", isVoiceEnabled ? "1" : "0");
      } catch (e) {}
      updateVoiceToggleButton();
      if (!isVoiceEnabled && "speechSynthesis" in window && window.speechSynthesis.speaking) {
        window.speechSynthesis.cancel();
        if (!hasSubmitted && !isFallbackMode) {
          if (isCodingQuestion) {
            enterCodingEditorMode();
          } else {
            startListening();
          }
        }
      }
    });
  }

  // Always-visible Repeat question button
  if (btnRepeatQuestion) {
    btnRepeatQuestion.addEventListener("click", function () {
      if (hasSubmitted) return;
      if (autoplayPromptWrap) autoplayPromptWrap.style.display = "none";
      if (activeSpeechSegmentStart !== null) {
        accumulatedSpeechMs += Date.now() - activeSpeechSegmentStart;
        activeSpeechSegmentStart = null;
      }
      speakQuestion();
    });
  }

  // Delayed manual fallback button (appears after ~10s if auto-submit hasn't fired)
  if (btnDoneAnswering) {
    btnDoneAnswering.addEventListener("click", function () {
      if (hasSubmitted || flowState !== STATES.LISTENING) return;
      handleAnswerComplete(false, "manual_button");
    });
  }

  // Autoplay blocked fallback button
  if (btnHearQuestion) {
    btnHearQuestion.addEventListener("click", function () {
      if (hasSubmitted) return;
      if (autoplayPromptWrap) autoplayPromptWrap.style.display = "none";
      speakQuestion();
    });
  }

  // Always-visible End interview button with inline confirmation
  if (btnEndInterview && endConfirmBox) {
    btnEndInterview.addEventListener("click", function () {
      endConfirmBox.style.display = "block";
    });
  }

  if (btnCancelEnd && endConfirmBox) {
    btnCancelEnd.addEventListener("click", function () {
      endConfirmBox.style.display = "none";
    });
  }

  if (endInterviewForm) {
    endInterviewForm.addEventListener("submit", function () {
      hasSubmitted = true;
      flowState = STATES.FINISHED;
      clearAllTimers();
      stopAllMediaTracks();
      stopRecognitionSilently();
      if ("speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    });
  }

  // Typed fallback manual form submission guard
  if (form) {
    form.addEventListener("submit", function (e) {
      if (!isFallbackMode) {
        // Voice flow submits via fetch / submitAnswerForm directly
        return;
      }
      if (hasSubmitted) {
        e.preventDefault();
        return;
      }
      hasSubmitted = true;
      stopAllMediaTracks();
      if (inputMethodField) inputMethodField.value = "typed";
      if (isUnansweredField) isUnansweredField.value = "0";
      if (durationField) durationField.value = "0";
      if (pauseCountField) pauseCountField.value = "0";
      if (metricsJsonField) metricsJsonField.value = "";
      if ("speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    });
  }

  // Clean up speech, camera tracks, and timers on page exit
  function cleanupOnExit() {
    clearAllTimers();
    stopAllMediaTracks();
    stopRecognitionSilently();
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  }
  window.addEventListener("beforeunload", cleanupOnExit);
  window.addEventListener("pagehide", cleanupOnExit);

  // Coding editor controls (no voice/auto-advance, Tab inserts 4 spaces)
  if (isCodingQuestion) {
    if (voiceModePanel) voiceModePanel.style.display = "none";
    if (codingEditorPanel) codingEditorPanel.style.display = "block";
    if (codingTextarea) {
      codingTextarea.addEventListener("input", function () {
        if (codingCharCount) {
          codingCharCount.textContent = String(codingTextarea.value.length);
        }
      });
      codingTextarea.addEventListener("keydown", function (e) {
        if (e.key === "Tab") {
          e.preventDefault();
          const start = codingTextarea.selectionStart;
          const end = codingTextarea.selectionEnd;
          const val = codingTextarea.value;
          codingTextarea.value = val.substring(0, start) + "    " + val.substring(end);
          codingTextarea.selectionStart = codingTextarea.selectionEnd = start + 4;
          if (codingCharCount) {
            codingCharCount.textContent = String(codingTextarea.value.length);
          }
        }
      });
    }
    if (btnSubmitCode) {
      btnSubmitCode.addEventListener("click", function () {
        if (hasSubmitted || !form) return;
        const codeVal = codingTextarea ? codingTextarea.value : "";
        if (!codeVal.trim()) {
          showErrorNotice("Please write your code before submitting, or click Skip question.");
          return;
        }
        hasSubmitted = true;
        clearAllTimers();
        if (transcriptTextarea) transcriptTextarea.value = codeVal;
        if (inputMethodField) inputMethodField.value = "typed";
        if (isUnansweredField) isUnansweredField.value = "0";
        if (metricsJsonField) metricsJsonField.value = "";
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
        form.submit();
      });
    }
    if (btnSkipCoding) {
      btnSkipCoding.addEventListener("click", function () {
        if (hasSubmitted || !form) return;
        hasSubmitted = true;
        clearAllTimers();
        if (transcriptTextarea) transcriptTextarea.value = "";
        if (inputMethodField) inputMethodField.value = "typed";
        if (isUnansweredField) isUnansweredField.value = "1";
        if (metricsJsonField) metricsJsonField.value = "";
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
        form.submit();
      });
    }
  }

  // Re-acquire mic + optional camera cleanly in voice mode (never blocks question speech)
  if (SpeechRecognition && !isFallbackMode && !isCodingQuestion) {
    initAudioAndCameraMetrics();
  }

  // Kick off the interview question automatically on page load
  // If optional 3D room walk-in intro is active on Q1, wait briefly (capped) without delaying mic/camera init
  if (
    window.InterviewRoom3D &&
    typeof window.InterviewRoom3D.waitForIntro === "function" &&
    !isFallbackMode
  ) {
    setStatusUI("🚪 Entering room", "#dbeafe", "#1e40af", "Walking into the interview room...");
    window.InterviewRoom3D
      .waitForIntro()
      .then(function () {
        if (!hasSubmitted && !isFallbackMode) {
          speakQuestion();
        }
      })
      .catch(function () {
        if (!hasSubmitted && !isFallbackMode) {
          speakQuestion();
        }
      });
  } else {
    speakQuestion();
  }
});
