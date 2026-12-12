(function () {
  "use strict";

  const video = document.getElementById("face-video");
  const canvas = document.getElementById("face-canvas");
  const imageField = document.getElementById("face-image-data");
  const startButton = document.getElementById("start-camera");
  const captureButton = document.getElementById("capture-face");
  const scanButton = document.getElementById("scan-face-btn");
  const restartButton = document.getElementById("restart-camera-btn");
  const form = document.getElementById("face-form");
  const loadingIndicator = document.getElementById("camera-loading");
  const scanOverlay = document.getElementById("scan-overlay");
  const status = document.getElementById("capture-status");

  if (!video || !canvas || !imageField) {
    return;
  }

  let stream = null;

  async function openCamera(isAutoScan) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      if (status) status.textContent = "Camera access is not available in this browser.";
      if (loadingIndicator) loadingIndicator.textContent = "Webcam not supported.";
      return;
    }
    try {
      if (status) status.textContent = "Accessing camera...";
      stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: "user", width: { ideal: 640 }, height: { ideal: 480 } }
      });
      video.srcObject = stream;
      video.style.display = "block";
      if (loadingIndicator) loadingIndicator.style.display = "none";
      if (scanOverlay) scanOverlay.style.display = "block";
      if (captureButton) captureButton.disabled = false;
      if (scanButton) scanButton.disabled = false;
      if (status) {
        status.textContent = isAutoScan
          ? "Camera active. Center your face inside the guide and click 'Scan & Verify Face'."
          : "Center your face in the frame and capture.";
      }
      if (restartButton) restartButton.style.display = "none";
    } catch (error) {
      if (status) status.textContent = "Camera permission was not available. Please allow camera access in your browser.";
      if (loadingIndicator) loadingIndicator.innerHTML = '<span style="color:#ef4444;">Camera blocked.</span><br><small style="color:#94a3b8;">Please grant webcam permission and try again.</small>';
      if (restartButton) restartButton.style.display = "inline-block";
    }
  }

  function captureFrame() {
    if (!video.videoWidth || !video.videoHeight) {
      return false;
    }
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    imageField.value = canvas.toDataURL("image/jpeg", 0.90);
    return true;
  }

  // Interview Identity Check (Scan button present): auto-start camera
  if (scanButton) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () { openCamera(true); });
    } else {
      openCamera(true);
    }

    if (restartButton) {
      restartButton.addEventListener("click", function () { openCamera(true); });
    }

    scanButton.addEventListener("click", function () {
      if (!captureFrame()) {
        if (status) status.textContent = "Waiting for camera stream to stabilize. Please try again.";
        return;
      }
      scanButton.disabled = true;
      scanButton.textContent = "⏳ Scanning Face...";
      if (status) status.textContent = "Analyzing facial features with neural network...";
      if (form) form.submit();
    });
  }

  // Registration Mode (Manual open/capture buttons present)
  if (startButton) {
    startButton.addEventListener("click", function () { openCamera(false); });
  }

  if (captureButton) {
    captureButton.addEventListener("click", function () {
      if (!captureFrame()) {
        if (status) status.textContent = "Wait for the camera image, then capture again.";
        return;
      }
      status.textContent = "Image captured. It will be sent for matching only when you submit this form.";
    });
  }

  window.addEventListener("pagehide", function () {
    if (stream) {
      stream.getTracks().forEach(function (track) { track.stop(); });
    }
  });
})();
