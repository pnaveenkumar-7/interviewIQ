# Third-Party Notices

InterviewIQ is released under the MIT License (see `LICENSE`). It uses the
following third-party software and assets. Versions are the ones used for the
`v1.0-study` test run; see `requirements.txt` for the supported ranges.

This file is a summary, not a replacement for the upstream license texts. Always
review the upstream project before redistribution.

## Python dependencies

| Package | Version used | License | Project |
|---|---|---|---|
| Flask | 3.1.3 | BSD-3-Clause | https://flask.palletsprojects.com/ |
| Werkzeug | 3.1.9 | BSD-3-Clause | https://werkzeug.palletsprojects.com/ |
| Jinja2 | 3.1.6 | BSD-3-Clause | https://jinja.palletsprojects.com/ |
| click | 8.5.0 | BSD-3-Clause | https://click.palletsprojects.com/ |
| itsdangerous | 2.2.0 | BSD-3-Clause | https://itsdangerous.palletsprojects.com/ |
| MarkupSafe | 3.0.4 | BSD-3-Clause | https://markupsafe.palletsprojects.com/ |
| python-dotenv | 1.2.4 | BSD-3-Clause | https://github.com/theskumar/python-dotenv |
| SQLAlchemy | 2.1.6 | MIT | https://www.sqlalchemy.org/ |
| Flask-SQLAlchemy | 3.1.1 | BSD-3-Clause | https://github.com/pallets-eco/flask-sqlalchemy |
| greenlet | 3.5.6 | MIT | https://github.com/python-greenlet/greenlet |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| google-genai | 2.34.0 | Apache-2.0 | https://github.com/googleapis/python-genai |
| tzdata | 2026.6 | Apache-2.0 | https://github.com/python/tzdata |
| pypdf | 6.21.4 | BSD-3-Clause | https://github.com/py-pdf/pypdf |
| python-docx | 1.2.0 | MIT | https://github.com/python-openxml/python-docx |
| cryptography | 50.0.2 | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography |
| numpy | 2.5.5 | BSD-3-Clause | https://numpy.org/ |
| opencv-contrib-python-headless | 4.14.0.94 | Apache-2.0 | https://github.com/opencv/opencv-python |
| Pillow | 13.0.0 | HPND | https://python-pillow.org/ |
| pytest | 9.2.0 | MIT | https://pytest.org/ |
| Playwright (test-only, optional) | 1.65.2 | Apache-2.0 | https://playwright.dev/python/ |

## Bundled JavaScript and web assets

| Component | Version | License | Location |
|---|---|---|---|
| Chart.js | 4.6.1 | MIT | `app/static/js/vendor/chart.umd.min.js` |
| three.js | 0.170.0 | MIT | `app/static/vendor/three/` |
| three.js OrbitControls | part of three.js 0.170.0 | MIT | `app/static/vendor/three/addons/controls/OrbitControls.js` |
| three.js GLTFLoader | part of three.js 0.170.0 | MIT | `app/static/vendor/three/addons/loaders/GLTFLoader.js` |
| three.js BufferGeometryUtils | part of three.js 0.170.0 | MIT | `app/static/vendor/three/addons/utils/BufferGeometryUtils.js` |
| MediaPipe Tasks Vision | vendored build; exact version is not recorded in the bundle | Apache-2.0 | `app/static/vendor/mediapipe/` |
| MediaPipe Face Landmarker model | bundled task file; see MediaPipe model card | Apache-2.0 | `app/static/vendor/mediapipe/face_landmarker.task` |
| YuNet face detection model (2023mar) | 2023mar | MIT | `app/static/models/face_detection_yunet_2023mar.onnx` |
| SFace face recognition model (2021dec) | 2021dec | Apache-2.0 | `app/static/models/face_recognition_sface_2021dec.onnx` |
| Interview room 3D model | original work | MIT (this repository) | `app/static/models/interview_room.glb` |

The license texts for the media, three.js, YuNet, and SFace components are
included next to the files (`LICENSE.txt`, `LICENSE.YuNet.txt`,
`LICENSE.SFace.txt`).

### 3D interview room model

`app/static/models/interview_room.glb` is original work by **Naveen Kumar P**
and is released under this repository's MIT License (see `LICENSE`).

The Blender source file is not included in this repository. If the author
provides it later, it can be added under the same MIT License. Three.js itself
is bundled under the MIT License (see above).

## Optional local model (not bundled)

The optional follow-up and resume-analysis features can call a local Ollama
model. The default model name is configurable through `LOCAL_LLM_MODEL`.

- Default suggestion: `qwen2.5:3b`
- License: **Qwen Research License (non-commercial use only)**
- Model weights are **not** included in this repository. Users download the
  model themselves with Ollama and must comply with its license.
- Users who need commercial terms should switch to a permissively licensed
  model (for example, an Apache-2.0 or MIT-licensed model available through
  Ollama) by setting `LOCAL_LLM_MODEL` to that model.

## Hosted services

- **Google Gemini API** is used only when the deployer supplies their own
  `GEMINI_API_KEY`. Use is subject to Google's API terms and data-handling
  policies. No API key is included in this repository.
- **SMTP/email** is provided by the deployer's own mail provider.
