const test = require("node:test");
const assert = require("node:assert/strict");

const {
  METRICS_CONFIG,
  summarizeAudioSamples,
  countLongPausesFromAudioSamples,
  extractYawPitchFromMatrix,
  extractCameraFrameSample,
  isEyeContactFrame,
  isSmileFrame,
  summarizeCameraSamples,
  buildAnswerMetricsPayload,
} = require("../app/static/js/interview_metrics.js");

test("summarizeAudioSamples handles empty and invalid inputs cleanly", () => {
  assert.deepEqual(summarizeAudioSamples([]), {
    audio_used: false,
    avg_volume: null,
    volume_variation: null,
    longest_pause_sec: null,
    speaking_time_ratio: null,
  });

  assert.deepEqual(summarizeAudioSamples([null, { rms: NaN }, { rms: -0.2 }]), {
    audio_used: false,
    avg_volume: null,
    volume_variation: null,
    longest_pause_sec: null,
    speaking_time_ratio: null,
  });
});

test("summarizeAudioSamples computes volume, variation, pause, and speaking ratio accurately", () => {
  // 10 samples at 100ms intervals: 4 active (>= 0.02), 4 silent (< 0.02), 2 active
  const samples = [
    { rms: 0.1, tMs: 0 },
    { rms: 0.12, tMs: 100 },
    { rms: 0.08, tMs: 200 },
    { rms: 0.1, tMs: 300 },
    { rms: 0.005, tMs: 400 },
    { rms: 0.004, tMs: 500 },
    { rms: 0.005, tMs: 600 },
    { rms: 0.006, tMs: 700 },
    { rms: 0.1, tMs: 800 },
    { rms: 0.1, tMs: 900 },
  ];

  const summary = summarizeAudioSamples(samples);
  assert.equal(summary.audio_used, true);
  assert.equal(summary.speaking_time_ratio, 0.6); // 6 / 10
  // Silence anchored at t=300 (last active) -> resumed at t=800 -> 500ms = 0.5s
  assert.equal(summary.longest_pause_sec, 0.5);
  assert.ok(summary.avg_volume > 0.05 && summary.avg_volume < 0.08);
  assert.ok(summary.volume_variation > 0.04);
});

test("summarizeAudioSamples respects threshold edges", () => {
  const thresh = METRICS_CONFIG.AUDIO_SPEECH_RMS_THRESHOLD;
  const atThreshold = summarizeAudioSamples([{ rms: thresh, tMs: 0 }]);
  assert.equal(atThreshold.speaking_time_ratio, 1);
  assert.equal(atThreshold.longest_pause_sec, 0);

  const justBelow = summarizeAudioSamples([{ rms: thresh - 0.0001, tMs: 0 }]);
  assert.equal(justBelow.speaking_time_ratio, 0);
  assert.equal(justBelow.longest_pause_sec, 0);
});

test("summarizeAudioSamples and countLongPausesFromAudioSamples exclude pre-speech and trailing silence", () => {
  // 2.0s pre-speech silence, 0.5s speech, 3.2s mid-answer pause, 0.5s speech, 4.5s trailing auto-advance silence
  const samples = [
    { rms: 0.002, tMs: 0 },
    { rms: 0.002, tMs: 1000 },
    { rms: 0.002, tMs: 2000 },
    { rms: 0.1, tMs: 2100 },
    { rms: 0.1, tMs: 2500 },
    { rms: 0.002, tMs: 2600 },
    { rms: 0.002, tMs: 4000 },
    { rms: 0.002, tMs: 5600 },
    { rms: 0.1, tMs: 5700 },
    { rms: 0.1, tMs: 6100 },
    { rms: 0.002, tMs: 6200 },
    { rms: 0.002, tMs: 10600 },
  ];

  const summary = summarizeAudioSamples(samples);
  // Only the 2500 -> 5700 gap (3200 ms = 3.2s) is counted, NOT the 4.5s trailing silence
  assert.equal(summary.longest_pause_sec, 3.2);
  assert.equal(countLongPausesFromAudioSamples(samples, 3000), 1);

  // Continuous speech with only 4.5s trailing silence -> 0s longest pause, 0 long pauses
  const noMidPause = [
    { rms: 0.002, tMs: 0 },
    { rms: 0.1, tMs: 1500 },
    { rms: 0.1, tMs: 3000 },
    { rms: 0.002, tMs: 3100 },
    { rms: 0.002, tMs: 7600 },
  ];
  assert.equal(summarizeAudioSamples(noMidPause).longest_pause_sec, 0);
  assert.equal(countLongPausesFromAudioSamples(noMidPause, 3000), 0);
});

test("summarizeCameraSamples handles empty and all-face-missing cases", () => {
  assert.deepEqual(summarizeCameraSamples([]), {
    camera_used: false,
    face_visible_pct: null,
    eye_contact_pct: null,
    head_steadiness: null,
    smile_pct: null,
  });

  const allMissing = summarizeCameraSamples([
    { faceVisible: false },
    { faceVisible: false },
    { faceVisible: false },
  ]);
  assert.deepEqual(allMissing, {
    camera_used: true,
    face_visible_pct: 0,
    eye_contact_pct: null,
    head_steadiness: null,
    smile_pct: null,
  });
});

test("summarizeCameraSamples computes normal case and threshold edges accurately", () => {
  // Threshold edge checks
  assert.equal(
    isEyeContactFrame({ faceVisible: true, yawDeg: 15, pitchDeg: 12, eyeGazeMax: 0.45 }),
    true
  );
  assert.equal(
    isEyeContactFrame({ faceVisible: true, yawDeg: 15.1, pitchDeg: 0, eyeGazeMax: 0.1 }),
    false
  );
  assert.equal(
    isEyeContactFrame({ faceVisible: true, yawDeg: 0, pitchDeg: 12.1, eyeGazeMax: 0.1 }),
    false
  );
  assert.equal(
    isEyeContactFrame({ faceVisible: true, yawDeg: 0, pitchDeg: 0, eyeGazeMax: 0.46 }),
    false
  );

  assert.equal(isSmileFrame({ faceVisible: true, smileScore: 0.3 }), true);
  assert.equal(isSmileFrame({ faceVisible: true, smileScore: 0.29 }), false);

  // 5 total frames: 4 visible (80%), 3 with eye contact (75% of visible), 2 smiling (50% of visible)
  const frames = [
    { faceVisible: true, yawDeg: 0, pitchDeg: 0, eyeGazeMax: 0.2, smileScore: 0.4 },
    { faceVisible: true, yawDeg: 2, pitchDeg: -2, eyeGazeMax: 0.2, smileScore: 0.35 },
    { faceVisible: true, yawDeg: -2, pitchDeg: 2, eyeGazeMax: 0.3, smileScore: 0.1 },
    { faceVisible: true, yawDeg: 22, pitchDeg: 0, eyeGazeMax: 0.2, smileScore: 0.1 },
    { faceVisible: false, yawDeg: null, pitchDeg: null, eyeGazeMax: null, smileScore: null },
  ];

  const summary = summarizeCameraSamples(frames);
  assert.equal(summary.camera_used, true);
  assert.equal(summary.face_visible_pct, 80);
  assert.equal(summary.eye_contact_pct, 75);
  assert.equal(summary.smile_pct, 50);
  assert.ok(summary.head_steadiness > 0 && summary.head_steadiness < 100);
});

test("extractYawPitchFromMatrix and extractCameraFrameSample parse MediaPipe structures", () => {
  // Identity 4x4 matrix -> yaw=0, pitch=0
  const identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
  assert.deepEqual(extractYawPitchFromMatrix(identity), { yawDeg: 0, pitchDeg: 0 });

  const mpSample = extractCameraFrameSample({
    faceLandmarks: [[{ x: 0.5, y: 0.5, z: 0 }]],
    facialTransformationMatrixes: [{ data: identity }],
    faceBlendshapes: [
      {
        categories: [
          { categoryName: "eyeLookOutLeft", score: 0.2 },
          { categoryName: "mouthSmileLeft", score: 0.5 },
          { categoryName: "mouthSmileRight", score: 0.3 },
        ],
      },
    ],
  });
  assert.equal(mpSample.faceVisible, true);
  assert.equal(mpSample.yawDeg, 0);
  assert.equal(mpSample.pitchDeg, 0);
  assert.equal(mpSample.eyeGazeMax, 0.2);
  assert.equal(mpSample.smileScore, 0.4);

  const combined = buildAnswerMetricsPayload([{ rms: 0.08, tMs: 0 }], [mpSample]);
  assert.equal(combined.audio_used, true);
  assert.equal(combined.camera_used, true);
  assert.equal(combined.face_visible_pct, 100);
  assert.equal(combined.smile_pct, 100);
});
