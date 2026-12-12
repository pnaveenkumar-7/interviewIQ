/**
 * interview_room3d.js
 *
 * Renders the Animated 3D Interview Room using local Three.js + GLTFLoader.
 * Kept strictly separate from the optional student webcam (MediaPipe) stream.
 * Falls back gracefully to the existing 2D interface on any WebGL or asset error.
 */

import * as THREE from "three";
import { GLTFLoader } from "../vendor/three/addons/loaders/GLTFLoader.js";
import { OrbitControls } from "../vendor/three/addons/controls/OrbitControls.js";

const Logic = window.InterviewRoom3DLogic;

function createController() {
  const rootEl = document.getElementById("voice-session-root");
  const stageEl = document.getElementById("room3d-stage");
  const canvas = document.getElementById("room3d-canvas");
  const loadingEl = document.getElementById("room3d-loading");
  const loadingTextEl = document.getElementById("room3d-loading-text");
  const skipBtn = document.getElementById("btn-skip-intro");
  const fallbackNoticeEl = document.getElementById("room3d-fallback-notice");

  if (!rootEl || !stageEl || !canvas || !Logic) {
    return null;
  }

  const reducedMotion = Boolean(
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
  const queryParams = new URLSearchParams(window.location.search || "");
  const queryRoom3d = queryParams.get("room3d");
  const skipIntroParam = queryParams.get("skipintro") === "1";

  const modelUrl = rootEl.dataset.room3dModelUrl || "";
  const introDurationMs = Math.max(
    400,
    parseInt(rootEl.dataset.room3dIntroMs || String(Logic.ROOM3D_CONFIG.INTRO_DURATION_MS), 10) ||
      Logic.ROOM3D_CONFIG.INTRO_DURATION_MS
  );
  const maxDpr = Math.max(
    1,
    Math.min(
      2,
      parseFloat(rootEl.dataset.room3dDpr || String(Logic.ROOM3D_CONFIG.DEFAULT_MAX_DPR)) ||
        Logic.ROOM3D_CONFIG.DEFAULT_MAX_DPR
    )
  );
  const currentNumber = parseInt(rootEl.dataset.currentNumber || "1", 10) || 1;
  const isFollowup = rootEl.dataset.isFollowup === "1";

  let renderer = null;
  let scene = null;
  let camera = null;
  let mixer = null;
  let actionsByName = {};
  let currentWeights = {};
  let targetWeights = Logic.computeSpeechClipWeights("IDLE", reducedMotion);

  let cameraCurve = null;
  let lookAtCurve = null;
  let introActive = false;
  let introCompleted = false;
  let introStartTimeMs = 0;
  let introResolvers = [];

  let rafId = null;
  let clock = new THREE.Clock();
  let isPaused = false;
  let resizeObserver = null;
  let controls = null;
  let seatedCamPos = new THREE.Vector3(0.26, 1.28, 0.22);
  let camTargetPos = new THREE.Vector3(0, 1.28, -2.45);
  let mouseNdcX = 0;
  let mouseNdcY = 0;
  let smoothNdcX = 0;
  let smoothNdcY = 0;
  let isPointerDragging = false;

  const PARALLAX_RADIUS_X = 0.08;
  const PARALLAX_RADIUS_Y = 0.045;
  const BREATH_SPEED = 0.0014;
  const BREATH_AMPLITUDE_Y = 0.008;

  function onMouseMove(e) {
    mouseNdcX = (e.clientX / Math.max(1, window.innerWidth)) * 2 - 1;
    mouseNdcY = -((e.clientY / Math.max(1, window.innerHeight)) * 2 - 1);
  }

  function triggerFallback(reasonText) {
    try {
      if (stageEl) stageEl.style.display = "none";
      document.body.classList.remove("room3d-interview-active");
      if (fallbackNoticeEl) {
        fallbackNoticeEl.textContent =
          reasonText || "3D interview room is unavailable on this device — continuing with standard view.";
        fallbackNoticeEl.style.display = "block";
      }
    } catch (e) {}
    resolveIntroWaiters();
    dispose();
  }

  function enableSeatedControls() {
    if (!controls || !camera) return;
    seatedCamPos.copy(camera.position);
    controls.target.copy(camTargetPos);
    controls.enabled = true;
    controls.update();
  }

  function resolveIntroWaiters() {
    introCompleted = true;
    introActive = false;
    if (skipBtn) skipBtn.style.display = "none";
    enableSeatedControls();
    const cbs = introResolvers.slice();
    introResolvers = [];
    cbs.forEach((fn) => {
      try {
        fn();
      } catch (e) {}
    });
  }

  function updateCanvasSize() {
    if (!renderer || !camera || !stageEl) return;
    const rect = stageEl.getBoundingClientRect();
    const width = Math.max(240, Math.floor(rect.width || stageEl.clientWidth || 640));
    const height = Math.max(180, Math.floor(rect.height || stageEl.clientHeight || 340));
    camera.fov = Logic.computeResponsiveFov(width, height);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    renderer.setSize(width, height, false);
  }

  function buildLighting(targetScene) {
    // Soft fill representing skylight + interior bounce
    const hemi = new THREE.HemisphereLight(0xf8fafc, 0xcbd5e1, 1.05);
    targetScene.add(hemi);

    // Key directional sunlight angled slightly from front-window/upper interior
    const keyLight = new THREE.DirectionalLight(0xfff7ed, 1.45);
    keyLight.position.set(1.8, 3.6, 2.2);
    keyLight.castShadow = true;
    keyLight.shadow.mapSize.set(1024, 1024);
    keyLight.shadow.camera.near = 0.5;
    keyLight.shadow.camera.far = 14;
    keyLight.shadow.camera.left = -4.5;
    keyLight.shadow.camera.right = 4.5;
    keyLight.shadow.camera.top = 4.5;
    keyLight.shadow.camera.bottom = -4.5;
    keyLight.shadow.bias = -0.0005;
    targetScene.add(keyLight);

    // Warm interior desk/floor lamp accent (matches FloorLamp_Shade at 3.4, 1.7, -3.4)
    const lampLight = new THREE.PointLight(0xffe8cc, 1.4, 10, 1.5);
    lampLight.position.set(3.2, 1.75, -3.1);
    targetScene.add(lampLight);

    // Subtle cool ceiling panels near front & back of the office
    const ceilFront = new THREE.PointLight(0xe0f2fe, 0.85, 12, 1.5);
    ceilFront.position.set(0, 2.85, 1.5);
    targetScene.add(ceilFront);

    const ceilBack = new THREE.PointLight(0xe0f2fe, 0.95, 12, 1.5);
    ceilBack.position.set(0, 2.85, -2.0);
    targetScene.add(ceilBack);
  }

  function setupCurves(camTargetWorldPos) {
    const camPts = Logic.ROOM3D_CONFIG.CAMERA_WAYPOINTS.map(
      (p) => new THREE.Vector3(p[0], p[1], p[2])
    );
    cameraCurve = new THREE.CatmullRomCurve3(camPts, false, "catmullrom", 0.35);

    const lookPts = Logic.ROOM3D_CONFIG.LOOKAT_WAYPOINTS.slice(0, -1).map(
      (p) => new THREE.Vector3(p[0], p[1], p[2])
    );
    lookPts.push(camTargetWorldPos.clone());
    lookAtCurve = new THREE.CatmullRomCurve3(lookPts, false, "catmullrom", 0.35);
  }

  function applyCameraAtProgress(rawT) {
    if (!camera || !cameraCurve || !lookAtCurve) return;
    const eased = Logic.easeInOutCubic(rawT);
    const pos = cameraCurve.getPoint(eased);
    const look = lookAtCurve.getPoint(eased);
    camera.position.copy(pos);
    camera.lookAt(look);
  }

  function setupAnimations(gltf) {
    if (!gltf.animations || !gltf.animations.length) return;
    mixer = new THREE.AnimationMixer(gltf.scene);
    const initialWeights = Logic.computeSpeechClipWeights("IDLE", reducedMotion);

    gltf.animations.forEach((clip) => {
      const action = mixer.clipAction(clip);
      const startW = Object.prototype.hasOwnProperty.call(initialWeights, clip.name)
        ? initialWeights[clip.name]
        : 0;
      action.setEffectiveTimeScale(0.85);
      action.setEffectiveWeight(startW);
      action.play();
      actionsByName[clip.name] = action;
      currentWeights[clip.name] = startW;
    });
  }

  function stepAnimationWeights(deltaSec) {
    if (!mixer) return;
    const blendRate = Math.min(1, deltaSec * 4.5);
    Object.keys(actionsByName).forEach((name) => {
      const action = actionsByName[name];
      const goal = Object.prototype.hasOwnProperty.call(targetWeights, name)
        ? targetWeights[name]
        : 0;
      const prev = Object.prototype.hasOwnProperty.call(currentWeights, name)
        ? currentWeights[name]
        : 0;
      const next = prev + (goal - prev) * blendRate;
      currentWeights[name] = next;
      action.setEffectiveWeight(next);
    });
    mixer.update(deltaSec);
  }

  function renderFrame() {
    if (isPaused || !renderer || !scene || !camera) return;
    rafId = window.requestAnimationFrame(renderFrame);

    const delta = Math.min(0.05, clock.getDelta());

    if (introActive) {
      const elapsed = performance.now() - introStartTimeMs;
      const t = Math.min(1, elapsed / introDurationMs);
      applyCameraAtProgress(t);
      if (t >= 1) {
        resolveIntroWaiters();
      }
    } else if (introCompleted && !reducedMotion) {
      if (isPointerDragging && controls) {
        controls.update();
        seatedCamPos.copy(camera.position);
      } else {
        smoothNdcX += (mouseNdcX - smoothNdcX) * Math.min(1, delta * 5.0);
        smoothNdcY += (mouseNdcY - smoothNdcY) * Math.min(1, delta * 5.0);
        const breathY = Math.sin(Date.now() * BREATH_SPEED) * BREATH_AMPLITUDE_Y;

        camera.position.set(
          seatedCamPos.x + smoothNdcX * PARALLAX_RADIUS_X,
          seatedCamPos.y + smoothNdcY * PARALLAX_RADIUS_Y + breathY,
          seatedCamPos.z
        );
        camera.lookAt(camTargetPos);
      }
    }

    stepAnimationWeights(delta);
    renderer.render(scene, camera);
  }

  function init() {
    try {
      const testGl = canvas.getContext("webgl2") || canvas.getContext("webgl");
      const feature = Logic.resolveRoom3dFeatureState({
        enabledFlag: rootEl.dataset.room3dEnabled === "1",
        queryParam: queryRoom3d,
        hasWebGL: Boolean(testGl),
        reducedMotion,
      });

      if (!feature.shouldInit3d) {
        if (feature.fallbackReason === "no_webgl") {
          triggerFallback("WebGL is unavailable on this browser — using standard interview view.");
        } else {
          if (stageEl) stageEl.style.display = "none";
          resolveIntroWaiters();
        }
        return;
      }

      document.body.classList.add("room3d-interview-active");

      if (!modelUrl) {
        triggerFallback("3D room asset path missing — continuing in standard view.");
        return;
      }

      renderer = new THREE.WebGLRenderer({
        canvas,
        antialias: true,
        powerPreference: "high-performance",
      });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, maxDpr));
      renderer.outputColorSpace = THREE.SRGBColorSpace;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.05;
      renderer.shadowMap.enabled = true;
      renderer.shadowMap.type = THREE.PCFSoftShadowMap;

      scene = new THREE.Scene();
      scene.background = new THREE.Color(0xdbeafe);
      scene.fog = new THREE.Fog(0xdbeafe, 14, 38);

      camera = new THREE.PerspectiveCamera(Logic.ROOM3D_CONFIG.DESKTOP_FOV, 16 / 9, 0.08, 70);
      buildLighting(scene);
      updateCanvasSize();

      controls = new OrbitControls(camera, canvas);
      controls.enabled = false;
      controls.enableDamping = true;
      controls.dampingFactor = 0.06;
      controls.enableZoom = false;
      controls.enablePan = false;
      controls.minAzimuthAngle = -0.32;
      controls.maxAzimuthAngle = 0.32;
      controls.minPolarAngle = Math.PI * 0.38;
      controls.maxPolarAngle = Math.PI * 0.56;
      controls.addEventListener("start", () => { isPointerDragging = true; });
      controls.addEventListener("end", () => { isPointerDragging = false; });

      window.addEventListener("mousemove", onMouseMove, { passive: true });

      if (typeof ResizeObserver === "function") {
        resizeObserver = new ResizeObserver(updateCanvasSize);
        resizeObserver.observe(stageEl);
      } else {
        window.addEventListener("resize", updateCanvasSize);
      }

      const playWalkIn = Logic.shouldPlayArrivalIntro({
        currentNumber,
        isFollowup,
        reducedMotion,
        skipIntroParam,
      });

      const loader = new GLTFLoader();
      loader.load(
        modelUrl,
        (gltf) => {
          try {
            gltf.scene.traverse((obj) => {
              if (!obj.isMesh) return;
              const name = (obj.name || "").toLowerCase();
              const isRoomShell = /floor|ground|wall|ceiling/.test(name);
              const isDesk = /desk|table/.test(name);
              const isInterviewer = /interviewer|head|torso|arm|hand|eye|hair|shirt|body/.test(name);

              if (isInterviewer || isDesk) {
                obj.castShadow = true;
              }
              if (isRoomShell || isDesk) {
                obj.receiveShadow = true;
              }
            });
            scene.add(gltf.scene);

            // Locate embedded CamTarget node or use verified fallback coordinates
            let targetPos = new THREE.Vector3(0, 1.28, -2.45);
            const camTargetNode = gltf.scene.getObjectByName("CamTarget");
            if (camTargetNode) {
              camTargetNode.updateWorldMatrix(true, false);
              targetPos = new THREE.Vector3();
              camTargetNode.getWorldPosition(targetPos);
            }
            camTargetPos.copy(targetPos);

            setupCurves(targetPos);
            setupAnimations(gltf);

            if (loadingEl) loadingEl.style.display = "none";

            if (playWalkIn) {
              introActive = true;
              introStartTimeMs = performance.now();
              applyCameraAtProgress(0);
              if (skipBtn) skipBtn.style.display = "inline-flex";
            } else {
              applyCameraAtProgress(1);
              resolveIntroWaiters();
            }

            clock.start();
            renderFrame();
          } catch (err) {
            console.error("Error setting up 3D scene:", err);
            triggerFallback();
          }
        },
        (progress) => {
          if (loadingTextEl && progress && progress.total > 0) {
            const pct = Math.min(100, Math.round((progress.loaded / progress.total) * 100));
            loadingTextEl.textContent = `Loading 3D interview room (${pct}%)...`;
          }
        },
        (err) => {
          console.error("Failed to load 3D room GLB:", err);
          triggerFallback("Could not load 3D interview room — continuing in standard interview view.");
        }
      );

      if (skipBtn) {
        skipBtn.addEventListener("click", () => skipIntro());
      }

      document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
          pause();
        } else {
          resume();
        }
      });

      window.addEventListener("pagehide", dispose);
    } catch (err) {
      console.error("WebGL initialization failed safely:", err);
      triggerFallback();
    }
  }

  function skipIntro() {
    if (!introActive && introCompleted) return;
    applyCameraAtProgress(1);
    resolveIntroWaiters();
  }

  function waitForIntro(maxWaitMs) {
    if (introCompleted) return Promise.resolve();
    const limit = Math.max(500, maxWaitMs || Logic.ROOM3D_CONFIG.MAX_INTRO_WAIT_MS);
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        resolve();
      };
      introResolvers.push(finish);
      window.setTimeout(() => {
        if (!introCompleted) {
          skipIntro();
        }
        finish();
      }, limit);
    });
  }

  function setFlowState(flowState) {
    targetWeights = Logic.computeSpeechClipWeights(flowState, reducedMotion);
  }

  function pause() {
    isPaused = true;
    if (rafId !== null) {
      window.cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  function resume() {
    if (!renderer || !scene || !camera || document.hidden) return;
    if (!isPaused) return;
    isPaused = false;
    clock.getDelta();
    renderFrame();
  }

  function dispose() {
    pause();
    window.removeEventListener("mousemove", onMouseMove);
    if (controls) {
      try {
        controls.dispose();
      } catch (e) {}
      controls = null;
    }
    if (resizeObserver) {
      try {
        resizeObserver.disconnect();
      } catch (e) {}
      resizeObserver = null;
    }
    if (renderer) {
      try {
        renderer.dispose();
      } catch (e) {}
      renderer = null;
    }
  }

  init();

  return {
    waitForIntro,
    skipIntro,
    setFlowState,
    pause,
    resume,
    dispose,
  };
}

const controller = createController();
if (controller) {
  window.InterviewRoom3D = controller;
}
