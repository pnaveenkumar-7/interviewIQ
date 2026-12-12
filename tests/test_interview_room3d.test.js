const test = require("node:test");
const assert = require("node:assert/strict");

const {
  ROOM3D_CONFIG,
  easeInOutCubic,
  computeResponsiveFov,
  computeSpeechClipWeights,
  shouldPlayArrivalIntro,
  resolveRoom3dFeatureState,
} = require("../app/static/js/interview_room3d_logic.js");

test("ROOM3D_CONFIG doorway waypoint passes cleanly between jambs and chair", () => {
  const waypoints = ROOM3D_CONFIG.CAMERA_WAYPOINTS;
  assert.equal(waypoints.length, 4);
  // Waypoint 0 is exterior (+Z > 5.05), Waypoint 1 is dead center at doorway Z=5.05
  assert.ok(waypoints[0][2] > 5.05);
  assert.equal(waypoints[1][2], 5.05);
  assert.ok(Math.abs(waypoints[1][0]) < 0.7);
  assert.ok(waypoints[1][1] > 0.06 && waypoints[1][1] < 2.2);
  // Final settled point clears Candidate_Back (Z=0.61) without clipping
  assert.ok(waypoints[3][2] < 0.61);
});

test("easeInOutCubic smoothly clamps endpoints and midpoint", () => {
  assert.equal(easeInOutCubic(-0.2), 0);
  assert.equal(easeInOutCubic(0), 0);
  assert.equal(easeInOutCubic(0.5), 0.5);
  assert.equal(easeInOutCubic(1), 1);
  assert.equal(easeInOutCubic(1.5), 1);
});

test("computeResponsiveFov widens cleanly on narrow mobile viewports", () => {
  assert.equal(computeResponsiveFov(1280, 720), ROOM3D_CONFIG.DESKTOP_FOV);
  assert.equal(computeResponsiveFov(375, 460), ROOM3D_CONFIG.MOBILE_FOV);
  const mid = computeResponsiveFov(500, 460);
  assert.ok(mid > ROOM3D_CONFIG.DESKTOP_FOV && mid < ROOM3D_CONFIG.MOBILE_FOV);
});

test("computeSpeechClipWeights modulates gestures during AI_SPEAKING and obeys reducedMotion", () => {
  const speaking = computeSpeechClipWeights("AI_SPEAKING", false);
  const listening = computeSpeechClipWeights("LISTENING", false);
  const reduced = computeSpeechClipWeights("AI_SPEAKING", true);

  assert.ok(speaking["Shoulder_RAction.002"] > listening["Shoulder_RAction.002"]);
  assert.ok(speaking["Head_PivotAction.002"] > listening["Head_PivotAction.002"]);
  assert.equal(speaking["EyeAction.002"], 1.0);
  assert.equal(listening["EyeAction.002"], 1.0);

  Object.values(reduced).forEach((w) => assert.equal(w, 0));
});

test("shouldPlayArrivalIntro only animates walk-in on first main question without skip or reduced motion", () => {
  assert.equal(
    shouldPlayArrivalIntro({ currentNumber: 1, isFollowup: false, reducedMotion: false, skipIntroParam: false }),
    true
  );
  assert.equal(
    shouldPlayArrivalIntro({ currentNumber: 2, isFollowup: false, reducedMotion: false, skipIntroParam: false }),
    false
  );
  assert.equal(
    shouldPlayArrivalIntro({ currentNumber: 1, isFollowup: true, reducedMotion: false, skipIntroParam: false }),
    false
  );
  assert.equal(
    shouldPlayArrivalIntro({ currentNumber: 1, isFollowup: false, reducedMotion: true, skipIntroParam: false }),
    false
  );
  assert.equal(
    shouldPlayArrivalIntro({ currentNumber: 1, isFollowup: false, reducedMotion: false, skipIntroParam: true }),
    false
  );
});

test("resolveRoom3dFeatureState falls back gracefully when disabled or WebGL unavailable", () => {
  assert.deepEqual(
    resolveRoom3dFeatureState({ enabledFlag: false, queryParam: null, hasWebGL: true, reducedMotion: false }),
    { shouldInit3d: false, skipIntroImmediate: true, fallbackReason: "disabled" }
  );
  assert.deepEqual(
    resolveRoom3dFeatureState({ enabledFlag: true, queryParam: null, hasWebGL: false, reducedMotion: false }),
    { shouldInit3d: false, skipIntroImmediate: true, fallbackReason: "no_webgl" }
  );
  assert.deepEqual(
    resolveRoom3dFeatureState({ enabledFlag: false, queryParam: "1", hasWebGL: true, reducedMotion: true }),
    { shouldInit3d: true, skipIntroImmediate: true, fallbackReason: null }
  );
});
