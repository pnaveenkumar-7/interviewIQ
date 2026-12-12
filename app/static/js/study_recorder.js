(function () {
  const root = document.getElementById("voice-session-root");
  if (!root || root.dataset.studyRecording !== "1") return;

  const uploadUrl = root.dataset.recordingUploadUrl;
  const qNum = root.dataset.currentNumber || "0";
  const toast = document.getElementById("study-recording-toast");
  const dot = document.getElementById("study-rec-dot");
  const textEl = document.getElementById("study-rec-text");
  const csrfInput = document.querySelector('input[name="csrf_token"]');

  let recorder = null;
  let chunks = [];
  let streams = [];
  let uploaded = false;

  function setToast(msg, color) {
    if (textEl) textEl.textContent = msg;
    if (dot && color) dot.style.background = color;
  }

  function stopTracks() {
    streams.forEach((s) => {
      try { s.getTracks().forEach((t) => t.stop()); } catch (e) {}
    });
    streams = [];
  }

  async function uploadBlob(blob) {
    if (!blob || blob.size === 0 || !uploadUrl || uploaded) return;
    uploaded = true;
    const fd = new FormData();
    if (csrfInput) fd.append("csrf_token", csrfInput.value);
    fd.append("question_number", qNum);
    fd.append("recording", blob, `q${qNum}.webm`);
    try {
      await fetch(uploadUrl, { method: "POST", body: fd, keepalive: true });
    } catch (e) {}
  }

  function stopAndUpload() {
    if (!recorder || recorder.state === "inactive") return;
    try { recorder.stop(); } catch (e) {}
  }

  async function initRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia || typeof MediaRecorder === "undefined") {
      setToast("Screen recording not supported in this browser.", "#94a3b8");
      return;
    }
    try {
      const displayStream = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: 15 },
        audio: true,
      });
      streams.push(displayStream);

      const tracks = [...displayStream.getVideoTracks()];
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const dest = ctx.createMediaStreamDestination();
      let hasAudio = false;

      if (displayStream.getAudioTracks().length > 0) {
        ctx.createMediaStreamSource(displayStream).connect(dest);
        hasAudio = true;
      }
      try {
        const micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        streams.push(micStream);
        ctx.createMediaStreamSource(micStream).connect(dest);
        hasAudio = true;
      } catch (micErr) {
        // Proceed with display audio only if mic unavailable
      }
      if (hasAudio) {
        tracks.push(...dest.stream.getAudioTracks());
      }

      const combined = new MediaStream(tracks);
      const mime = MediaRecorder.isTypeSupported("video/webm;codecs=vp8,opus")
        ? "video/webm;codecs=vp8,opus"
        : "video/webm";
      recorder = new MediaRecorder(combined, { mimeType: mime, videoBitsPerSecond: 400000 });
      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) chunks.push(ev.data);
      };
      recorder.onstop = () => {
        const blob = new Blob(chunks, { type: "video/webm" });
        stopTracks();
        uploadBlob(blob);
      };
      recorder.start(2000);
      setToast("Recording screen + microphone for faculty review.", "#ef4444");
    } catch (err) {
      setToast("Screen recording skipped — continuing interview.", "#94a3b8");
      setTimeout(() => { if (toast) toast.style.display = "none"; }, 3500);
    }
  }

  window.addEventListener("beforeunload", stopAndUpload);
  window.addEventListener("pagehide", stopAndUpload);
  document.addEventListener("submit", stopAndUpload, true);

  initRecording();
})();
