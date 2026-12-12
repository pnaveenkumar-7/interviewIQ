/**
 * interview_room3d_logic.js
 *
 * Pure geometry, curve, and animation-weight helpers for the optional
 * Three.js Animated 3D Interview Room (viva-explainable, Node-testable).
 *
 * Reference measurements for the bundled interview_room.glb (original work by
 * Naveen Kumar P, released under the repository's MIT License):
 *   - Open doorway: X in [-0.70, +0.70], Y in [0.06, 2.20], Z = 5.05 (no blocking door mesh)
 *   - Candidate_Back chair: (0, 0.78, 0.61), top ~1.10m
 *   - Desk_Top: (0, 0.73, -1.95)
 *   - Interviewer root: (0, 0, -2.60) facing +Z
 *   - CamTarget empty: (0, 1.28, -2.45)
 */

(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.InterviewRoom3DLogic = factory();
  }
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const ROOM3D_CONFIG = Object.freeze({
    INTRO_DURATION_MS: 2400,
    MAX_INTRO_WAIT_MS: 3800,
    DEFAULT_MAX_DPR: 1.5,
    DESKTOP_FOV: 55,
    MOBILE_FOV: 62,
    CAMERA_WAYPOINTS: Object.freeze([
      Object.freeze([0.0, 1.56, 7.2]),     // Exterior walkway looking through open doorway
      Object.freeze([0.0, 1.50, 5.05]),    // Center of doorway (clears jambs +/-0.70m and header 2.20m)
      Object.freeze([0.10, 1.38, 2.5]),    // Entering room interior smoothly
      Object.freeze([0.26, 1.28, 0.22]),   // Angled, lower seated eye position emphasizing desk/room depth
    ]),
    LOOKAT_WAYPOINTS: Object.freeze([
      Object.freeze([0.0, 1.40, 1.5]),    // Aimed through doorway into lit office
      Object.freeze([0.0, 1.34, -1.2]),   // Shifting toward desk
      Object.freeze([0.0, 1.28, -2.45]),  // Locked on CamTarget / interviewer
    ]),
    CLIP_GROUPS: Object.freeze({
      CONTINUOUS: Object.freeze(["Torso_PivotAction.002", "EyeAction.002", "Eye.001Action.002"]),
      HEAD: Object.freeze(["Head_PivotAction.002"]),
      GESTURE: Object.freeze([
        "Shoulder_RAction.002",
        "Elbow_RAction.002",
        "Wrist_RAction.002",
        "Shoulder_LAction.002",
        "Elbow_LAction.002",
      ]),
    }),
  });

  function clamp(val, min, max) {
    return Math.max(min, Math.min(max, val));
  }

  function easeInOutCubic(t) {
    const x = clamp(Number(t) || 0, 0, 1);
    return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
  }

  /**
   * Selects responsive camera FOV so both doorway walls and desk frame cleanly on phones.
   */
  function computeResponsiveFov(width, height) {
    if (!width || !height || height <= 0) return ROOM3D_CONFIG.DESKTOP_FOV;
    const aspect = width / height;
    if (aspect < 0.9) return ROOM3D_CONFIG.MOBILE_FOV;
    if (aspect < 1.35) {
      const ratio = (1.35 - aspect) / (1.35 - 0.9);
      return Math.round(
        ROOM3D_CONFIG.DESKTOP_FOV + ratio * (ROOM3D_CONFIG.MOBILE_FOV - ROOM3D_CONFIG.DESKTOP_FOV)
      );
    }
    return ROOM3D_CONFIG.DESKTOP_FOV;
  }

  /**
   * Returns target animation clip weights [0..1] for each clip based on interview state.
   * Keeps idle torso/blink subtle and raises small arm/head gestures only while speaking.
   */
  function computeSpeechClipWeights(flowState, reducedMotion) {
    if (reducedMotion) {
      return {
        "Torso_PivotAction.002": 0,
        "Head_PivotAction.002": 0,
        "EyeAction.002": 0,
        "Eye.001Action.002": 0,
        "Shoulder_LAction.002": 0,
        "Elbow_LAction.002": 0,
        "Shoulder_RAction.002": 0,
        "Elbow_RAction.002": 0,
        "Wrist_RAction.002": 0,
      };
    }

    const speaking = flowState === "AI_SPEAKING";
    const listening = flowState === "LISTENING";

    const torsoWeight = speaking ? 0.72 : 0.50;
    const headWeight = speaking ? 0.70 : listening ? 0.35 : 0.25;
    const rightArmWeight = speaking ? 0.55 : listening ? 0.12 : 0.08;
    const leftArmWeight = speaking ? 0.35 : 0.15;

    return {
      "Torso_PivotAction.002": torsoWeight,
      "Head_PivotAction.002": headWeight,
      "EyeAction.002": 1.0,
      "Eye.001Action.002": 1.0,
      "Shoulder_LAction.002": leftArmWeight,
      "Elbow_LAction.002": leftArmWeight,
      "Shoulder_RAction.002": rightArmWeight,
      "Elbow_RAction.002": rightArmWeight,
      "Wrist_RAction.002": rightArmWeight * 0.85,
    };
  }

  /**
   * Decides whether to play the animated walk-in intro or start settled inside the room.
   */
  function shouldPlayArrivalIntro({ currentNumber, isFollowup, reducedMotion, skipIntroParam }) {
    if (reducedMotion || skipIntroParam) return false;
    if (isFollowup) return false;
    return Number(currentNumber) === 1;
  }

  /**
   * Pure decision helper for whether 3D room initialization should run vs fallback cleanly.
   */
  function resolveRoom3dFeatureState({ enabledFlag, queryParam, hasWebGL, reducedMotion }) {
    let active = Boolean(enabledFlag);
    if (queryParam === "1" || queryParam === "true") active = true;
    if (queryParam === "0" || queryParam === "false") active = false;

    if (!active) {
      return { shouldInit3d: false, skipIntroImmediate: true, fallbackReason: "disabled" };
    }
    if (!hasWebGL) {
      return { shouldInit3d: false, skipIntroImmediate: true, fallbackReason: "no_webgl" };
    }
    return {
      shouldInit3d: true,
      skipIntroImmediate: Boolean(reducedMotion),
      fallbackReason: null,
    };
  }

  return {
    ROOM3D_CONFIG,
    clamp,
    easeInOutCubic,
    computeResponsiveFov,
    computeSpeechClipWeights,
    shouldPlayArrivalIntro,
    resolveRoom3dFeatureState,
  };
});
