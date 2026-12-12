/**
 * interview_metrics.js
 *
 * Pure aggregation functions and tunable thresholds for live browser-side
 * voice delivery (Web Audio AnalyserNode) and camera non-verbal estimates
 * (MediaPipe Face Landmarker).
 *
 * Exported for both browser (window.InterviewMetrics) and Node (module.exports)
 * without a bundler so all summary math can be unit tested directly.
 *
 * Privacy principle: Only numeric per-answer summaries leave the browser.
 * No audio or video is ever recorded, uploaded, or stored.
 */

(function (root) {
  "use strict";

  /* =========================================================================
     Tunable Metrics Constants (Single Source of Truth)
     ========================================================================= */
  const METRICS_CONFIG = Object.freeze({
    // Audio AnalyserNode sampling (Web Audio API)
    AUDIO_SAMPLE_INTERVAL_MS: 100,        // 10 Hz RMS volume sampling while LISTENING
    AUDIO_SPEECH_RMS_THRESHOLD: 0.02,     // RMS >= 0.02 treated as active speech

    // Camera Face Landmarker sampling
    CAMERA_SAMPLE_FPS: 6,                 // Default 6 frames/sec while LISTENING
    CAMERA_DELEGATE: "GPU",               // "GPU" with automatic "CPU" fallback

    // Non-verbal threshold rules
    MAX_EYE_CONTACT_YAW_DEG: 15,          // |yaw| <= 15 deg counts toward eye contact
    MAX_EYE_CONTACT_PITCH_DEG: 12,        // |pitch| <= 12 deg counts toward eye contact
    MAX_EYE_GAZE_SCORE: 0.45,             // Eye look blendshapes <= 0.45 (not looking away)
    HEAD_STEADINESS_MAX_STDDEV_DEG: 12,   // Combined yaw/pitch stddev >= 12 deg -> 0 steadiness
    SMILE_SCORE_THRESHOLD: 0.30,          // Avg(mouthSmileLeft, mouthSmileRight) >= 0.30
  });

  function roundTo(val, decimals) {
    const factor = Math.pow(10, decimals);
    const rounded = Math.round(val * factor) / factor;
    return rounded === 0 ? 0 : rounded;
  }

  function clamp(val, minVal, maxVal) {
    return Math.min(maxVal, Math.max(minVal, val));
  }

  function computeStdDev(values) {
    if (!values || values.length === 0) {
      return 0;
    }
    const mean = values.reduce((acc, v) => acc + v, 0) / values.length;
    const variance =
      values.reduce((acc, v) => acc + Math.pow(v - mean, 2), 0) / values.length;
    return Math.sqrt(variance);
  }

  /* =========================================================================
     Voice Delivery Metrics (Web Audio RMS Samples)
     ========================================================================= */

  /**
   * Aggregates an array of RMS volume samples collected during LISTENING.
   * Each element can be `{ rms: number, tMs?: number }` or a plain finite number.
   *
   * Returns:
   *   {
   *     audio_used: boolean,
   *     avg_volume: number | null,          // 0.0 - 1.0
   *     volume_variation: number | null,    // 0.0 - 1.0 (RMS std dev)
   *     longest_pause_sec: number | null,   // seconds >= 0.0
   *     speaking_time_ratio: number | null, // 0.0 - 1.0
   *   }
   */
  function summarizeAudioSamples(samples, config) {
    const cfg = Object.assign({}, METRICS_CONFIG, config || {});
    if (!Array.isArray(samples) || samples.length === 0) {
      return {
        audio_used: false,
        avg_volume: null,
        volume_variation: null,
        longest_pause_sec: null,
        speaking_time_ratio: null,
      };
    }

    const normalized = [];
    for (let i = 0; i < samples.length; i++) {
      const item = samples[i];
      const rms = typeof item === "number" ? item : item && item.rms;
      if (typeof rms !== "number" || !Number.isFinite(rms) || rms < 0) {
        continue;
      }
      const tMs =
        item && typeof item === "object" && typeof item.tMs === "number" && Number.isFinite(item.tMs)
          ? item.tMs
          : i * cfg.AUDIO_SAMPLE_INTERVAL_MS;
      normalized.push({
        rms: clamp(rms, 0, 1),
        tMs: tMs,
      });
    }

    if (normalized.length === 0) {
      return {
        audio_used: false,
        avg_volume: null,
        volume_variation: null,
        longest_pause_sec: null,
        speaking_time_ratio: null,
      };
    }

    const rmsValues = normalized.map((s) => s.rms);
    const meanRms = rmsValues.reduce((a, b) => a + b, 0) / rmsValues.length;
    const stdRms = computeStdDev(rmsValues);

    let activeCount = 0;
    for (let i = 0; i < normalized.length; i++) {
      if (normalized[i].rms >= cfg.AUDIO_SPEECH_RMS_THRESHOLD) {
        activeCount += 1;
      }
    }

    // Count only silence gaps strictly between speech segments (exclude pre-speech and trailing silence)
    const gapsMs = extractBetweenSpeechGapsMs(normalized, cfg.AUDIO_SPEECH_RMS_THRESHOLD);
    const longestPauseMs = gapsMs.length > 0 ? Math.max.apply(null, gapsMs) : 0;

    return {
      audio_used: true,
      avg_volume: roundTo(clamp(meanRms, 0, 1), 4),
      volume_variation: roundTo(clamp(stdRms, 0, 1), 4),
      longest_pause_sec: roundTo(clamp(longestPauseMs / 1000.0, 0, 600), 2),
      speaking_time_ratio: roundTo(clamp(activeCount / normalized.length, 0, 1), 4),
    };
  }

  /**
   * Returns an array of silence gap durations (ms) strictly between active speech samples.
   * Excludes initial silence before the first spoken sample and trailing silence after the last.
   */
  function extractBetweenSpeechGapsMs(normalized, speechRmsThreshold) {
    const gapsMs = [];
    let hasSeenSpeech = false;
    let silentStartMs = null;

    for (let i = 0; i < normalized.length; i++) {
      const sample = normalized[i];
      const isActive = sample.rms >= speechRmsThreshold;

      if (isActive) {
        if (hasSeenSpeech && silentStartMs !== null) {
          gapsMs.push(Math.max(0, sample.tMs - silentStartMs));
          silentStartMs = null;
        }
        hasSeenSpeech = true;
      } else if (hasSeenSpeech && silentStartMs === null) {
        // Anchor start of silence to the preceding active sample timestamp
        silentStartMs = i > 0 ? normalized[i - 1].tMs : sample.tMs;
      }
    }
    return gapsMs;
  }

  /**
   * Counts between-speech pauses >= thresholdMs (default 3000 ms) from audio samples,
   * using the exact same gap definition as summarizeAudioSamples.
   */
  function countLongPausesFromAudioSamples(samples, thresholdMs, config) {
    const cfg = Object.assign({}, METRICS_CONFIG, config || {});
    const limitMs = typeof thresholdMs === "number" && thresholdMs > 0 ? thresholdMs : 3000;
    if (!Array.isArray(samples) || samples.length === 0) {
      return 0;
    }

    const normalized = [];
    for (let i = 0; i < samples.length; i++) {
      const item = samples[i];
      if (!item || typeof item !== "object") continue;
      const rms = Number(item.rms);
      if (!Number.isFinite(rms) || rms < 0) continue;
      const tMs = Number.isFinite(Number(item.tMs))
        ? Number(item.tMs)
        : i * cfg.AUDIO_SAMPLE_INTERVAL_MS;
      normalized.push({ rms: clamp(rms, 0, 1), tMs: tMs });
    }

    if (normalized.length === 0) return 0;
    const gapsMs = extractBetweenSpeechGapsMs(normalized, cfg.AUDIO_SPEECH_RMS_THRESHOLD);
    let count = 0;
    for (let i = 0; i < gapsMs.length; i++) {
      if (gapsMs[i] >= limitMs) count += 1;
    }
    return count;
  }

  /* =========================================================================
     Camera Frame Extraction & Aggregation (MediaPipe Face Landmarker)
     ========================================================================= */

  /**
   * Extracts approximate head yaw and pitch (in degrees) from a MediaPipe
   * 4x4 column-major facial transformation matrix.
   */
  function extractYawPitchFromMatrix(matrixData) {
    if (!matrixData || matrixData.length < 16) {
      return { yawDeg: null, pitchDeg: null };
    }
    // Column-major 4x4 matrix: forward (+Z) column is indices 8, 9, 10
    const fx = matrixData[8];
    const fy = matrixData[9];
    const fz = matrixData[10];
    if (
      typeof fx !== "number" ||
      typeof fy !== "number" ||
      typeof fz !== "number" ||
      !Number.isFinite(fx) ||
      !Number.isFinite(fy) ||
      !Number.isFinite(fz)
    ) {
      return { yawDeg: null, pitchDeg: null };
    }
    const radToDeg = 180.0 / Math.PI;
    const yawDeg = Math.atan2(fx, fz) * radToDeg;
    const pitchDeg = Math.atan2(-fy, Math.hypot(fx, fz)) * radToDeg;
    return {
      yawDeg: roundTo(yawDeg, 2),
      pitchDeg: roundTo(pitchDeg, 2),
    };
  }

  /**
   * Converts a MediaPipe FaceLandmarkerResult into a lightweight numeric frame sample.
   */
  function extractCameraFrameSample(mpResult) {
    if (
      !mpResult ||
      !Array.isArray(mpResult.faceLandmarks) ||
      mpResult.faceLandmarks.length === 0
    ) {
      return {
        faceVisible: false,
        yawDeg: null,
        pitchDeg: null,
        eyeGazeMax: null,
        smileScore: null,
      };
    }

    let yawDeg = null;
    let pitchDeg = null;
    if (
      Array.isArray(mpResult.facialTransformationMatrixes) &&
      mpResult.facialTransformationMatrixes.length > 0 &&
      mpResult.facialTransformationMatrixes[0] &&
      mpResult.facialTransformationMatrixes[0].data
    ) {
      const pose = extractYawPitchFromMatrix(mpResult.facialTransformationMatrixes[0].data);
      yawDeg = pose.yawDeg;
      pitchDeg = pose.pitchDeg;
    }

    let eyeGazeMax = null;
    let smileScore = null;
    if (
      Array.isArray(mpResult.faceBlendshapes) &&
      mpResult.faceBlendshapes.length > 0 &&
      Array.isArray(mpResult.faceBlendshapes[0].categories)
    ) {
      const scoreMap = {};
      const cats = mpResult.faceBlendshapes[0].categories;
      for (let i = 0; i < cats.length; i++) {
        if (cats[i] && cats[i].categoryName) {
          scoreMap[cats[i].categoryName] = cats[i].score;
        }
      }

      const gazeKeys = [
        "eyeLookInLeft",
        "eyeLookInRight",
        "eyeLookOutLeft",
        "eyeLookOutRight",
        "eyeLookUpLeft",
        "eyeLookUpRight",
        "eyeLookDownLeft",
        "eyeLookDownRight",
      ];
      const gazeVals = gazeKeys
        .map((k) => scoreMap[k])
        .filter((v) => typeof v === "number" && Number.isFinite(v));
      if (gazeVals.length > 0) {
        eyeGazeMax = roundTo(Math.max.apply(null, gazeVals), 3);
      }

      const smileL = scoreMap.mouthSmileLeft;
      const smileR = scoreMap.mouthSmileRight;
      if (typeof smileL === "number" && typeof smileR === "number") {
        smileScore = roundTo((smileL + smileR) / 2.0, 3);
      }
    }

    return {
      faceVisible: true,
      yawDeg: yawDeg,
      pitchDeg: pitchDeg,
      eyeGazeMax: eyeGazeMax,
      smileScore: smileScore,
    };
  }

  /**
   * Returns true when a face-visible frame satisfies both head-pose and eye-gaze thresholds.
   */
  function isEyeContactFrame(sample, config) {
    const cfg = Object.assign({}, METRICS_CONFIG, config || {});
    if (!sample || !sample.faceVisible) {
      return false;
    }
    if (typeof sample.yawDeg !== "number" || typeof sample.pitchDeg !== "number") {
      return false;
    }
    if (Math.abs(sample.yawDeg) > cfg.MAX_EYE_CONTACT_YAW_DEG) {
      return false;
    }
    if (Math.abs(sample.pitchDeg) > cfg.MAX_EYE_CONTACT_PITCH_DEG) {
      return false;
    }
    if (
      typeof sample.eyeGazeMax === "number" &&
      Number.isFinite(sample.eyeGazeMax) &&
      sample.eyeGazeMax > cfg.MAX_EYE_GAZE_SCORE
    ) {
      return false;
    }
    return true;
  }

  /**
   * Returns true when a face-visible frame meets the smile blendshape threshold.
   */
  function isSmileFrame(sample, config) {
    const cfg = Object.assign({}, METRICS_CONFIG, config || {});
    if (!sample || !sample.faceVisible) {
      return false;
    }
    return (
      typeof sample.smileScore === "number" &&
      Number.isFinite(sample.smileScore) &&
      sample.smileScore >= cfg.SMILE_SCORE_THRESHOLD
    );
  }

  /**
   * Aggregates per-frame camera samples collected while LISTENING.
   */
  function summarizeCameraSamples(samples, config) {
    const cfg = Object.assign({}, METRICS_CONFIG, config || {});
    if (!Array.isArray(samples) || samples.length === 0) {
      return {
        camera_used: false,
        face_visible_pct: null,
        eye_contact_pct: null,
        head_steadiness: null,
        smile_pct: null,
      };
    }

    const totalFrames = samples.length;
    const visibleFrames = samples.filter((s) => s && s.faceVisible === true);
    const faceVisiblePct = roundTo(clamp((visibleFrames.length / totalFrames) * 100.0, 0, 100), 1);

    if (visibleFrames.length === 0) {
      return {
        camera_used: true,
        face_visible_pct: 0.0,
        eye_contact_pct: null,
        head_steadiness: null,
        smile_pct: null,
      };
    }

    let eyeContactCount = 0;
    let smileCount = 0;
    let smileSampleCount = 0;
    const yaws = [];
    const pitches = [];

    for (let i = 0; i < visibleFrames.length; i++) {
      const frame = visibleFrames[i];
      if (isEyeContactFrame(frame, cfg)) {
        eyeContactCount += 1;
      }
      if (typeof frame.smileScore === "number" && Number.isFinite(frame.smileScore)) {
        smileSampleCount += 1;
        if (isSmileFrame(frame, cfg)) {
          smileCount += 1;
        }
      }
      if (typeof frame.yawDeg === "number" && Number.isFinite(frame.yawDeg)) {
        yaws.push(frame.yawDeg);
      }
      if (typeof frame.pitchDeg === "number" && Number.isFinite(frame.pitchDeg)) {
        pitches.push(frame.pitchDeg);
      }
    }

    const eyeContactPct = roundTo(
      clamp((eyeContactCount / visibleFrames.length) * 100.0, 0, 100),
      1
    );

    let headSteadiness = null;
    if (yaws.length > 0 && pitches.length > 0) {
      const combinedStdDev = (computeStdDev(yaws) + computeStdDev(pitches)) / 2.0;
      const rawSteadiness =
        100.0 * (1.0 - combinedStdDev / cfg.HEAD_STEADINESS_MAX_STDDEV_DEG);
      headSteadiness = roundTo(clamp(rawSteadiness, 0, 100), 1);
    }

    const smilePct =
      smileSampleCount > 0
        ? roundTo(clamp((smileCount / smileSampleCount) * 100.0, 0, 100), 1)
        : null;

    return {
      camera_used: true,
      face_visible_pct: faceVisiblePct,
      eye_contact_pct: eyeContactPct,
      head_steadiness: headSteadiness,
      smile_pct: smilePct,
    };
  }

  /**
   * Combines audio and camera per-answer summaries into one JSON-ready payload.
   */
  function buildAnswerMetricsPayload(audioSamples, cameraSamples, config) {
    const audioSummary = summarizeAudioSamples(audioSamples, config);
    const cameraSummary = summarizeCameraSamples(cameraSamples, config);
    return Object.assign({}, audioSummary, cameraSummary);
  }

  const exported = {
    METRICS_CONFIG: METRICS_CONFIG,
    summarizeAudioSamples: summarizeAudioSamples,
    countLongPausesFromAudioSamples: countLongPausesFromAudioSamples,
    extractYawPitchFromMatrix: extractYawPitchFromMatrix,
    extractCameraFrameSample: extractCameraFrameSample,
    isEyeContactFrame: isEyeContactFrame,
    isSmileFrame: isSmileFrame,
    summarizeCameraSamples: summarizeCameraSamples,
    buildAnswerMetricsPayload: buildAnswerMetricsPayload,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  if (root) {
    root.InterviewMetrics = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
