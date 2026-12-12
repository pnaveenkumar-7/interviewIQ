# InterviewIQ

**An adaptive AI mock-interview platform for students, faculty, and placement
teams.** InterviewIQ combines role-specific question banks, rubric-based answer
evaluation, voice/text answering, and feedback-only delivery telemetry in a
single Flask application.

> **Status:** `v1.0-study` — the frozen version cited in the accompanying IEEE
> paper. **Paper:** An IEEE-format system paper describing this release is under preparation. A link will be added here once it is available.
> Some in-app strings still use the original working title “Adaptive AI Mock
> Interview Coach”.

---

## Contents

- [What it does](#what-it-does)
- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [First-run administrator setup](#first-run-administrator-setup)
- [Running the app](#running-the-app)
- [Tests](#tests)
- [Screenshots](#screenshots)
- [Privacy notice](#privacy-notice)
- [Limitations](#limitations)
- [License](#license)
- [Citation](#citation)
- [Contributing and security](#contributing-and-security)
- [Acknowledgements](#acknowledgements)

---

## What it does

Students practise job interviews with an adaptive interviewer. The system selects
questions from a role-specific bank, adapts difficulty to previous answers,
collects typed or spoken responses, and evaluates them with a five-dimension
rubric. Faculty and placement officers get batch-level analytics, progress
tracking, placement-drive management, and CSV exports.

Camera and audio analysis is **feedback-only**: it never changes a score. In
the default configuration, raw audio and video never leave the browser; only
text transcripts and derived metrics are sent to the server. The one exception
is the opt-in study recorder (`STUDY_RECORDING_ENABLED`, off by default), which
uploads a WebM screen-plus-microphone recording to the server for faculty
review. See [Privacy notice](#privacy-notice).

## Features

- **Adaptive interviews** — difficulty and topic coverage adjust after each
  answer; the engine records why each question was selected.
- **Role-specific question banks** — 11 roles and hundreds of questions,
  including HR, technical, behavioural, coding, and resume-derived questions.
- **Gemini-backed rubric scoring** — Relevance, Clarity, Completeness, Technical
  Accuracy, and Communication, with transcript evidence quotes.
- **Voice and text answers** — browser speech recognition (Chrome/Edge) with
  English/Indian-English and Tamil options; typed answers always work.
- **Delivery feedback** — words per minute, filler words, long pauses, eye
  contact, head steadiness, face visibility, volume variation, and speaking
  ratio. These metrics are displayed as coaching feedback only.
- **Improvement plans and progress views** — per-session feedback, session
  comparisons, and inline SVG progress charts.
- **Resume analyser** — optional local Ollama model for role-fit feedback, with
  a local checklist fallback.
- **Optional follow-up questions** — local Ollama model proposes follow-ups when
  the feature is enabled.
- **Student onboarding and consent** — versioned privacy consent, account
  deletion, and an optional face-verification identity check (prototype).
- **Admin and placement tools** — student invitations, batches, placement
  drives, question management, audit logs, analytics, and exports.
- **Optional 3D interview room** — a locally vendored three.js scene with the
  original `interview_room.glb` room model, disabled by default.
- **Tested** — 260 automated Python tests pass locally; an optional Playwright
  browser test exercises a real camera/microphone setup.

## Architecture

```text
Browser
  ├─ HTML/Jinja templates + CSS
  ├─ Web Speech API (speech-to-text)
  ├─ MediaPipe Tasks Vision (face/pose landmarks, on-device)
  └─ three.js (optional 3D room)
       │  transcript text, numeric metrics, form data
       ▼
Flask application factory (app/__init__.py)
  ├─ Blueprints: auth, onboarding, dashboard, interview, admin, privacy
  ├─ Services: adaptive selection, evaluation, follow-up, resume, speech,
  │            face identity, mail, admin analytics
  ├─ SQLAlchemy models (20 tables)
  └─ SQLite database in instance/ (configurable)
       │
       ├─ Google Gemini API (answer evaluation; optional, user-supplied key)
       └─ Ollama at 127.0.0.1:11434 (optional local LLM for follow-ups/resume)
```

Key directories:

```text
app/
  __init__.py        Application factory, auth guards, hooks
  models.py          SQLAlchemy models
  routes/            Flask blueprints
  services/          Business logic and external integrations
  static/            CSS, JS, vendored libraries and face models
  templates/         Jinja2 templates
data/                Question banks and role definitions
docs/                Design notes, benchmarks, study material
scripts/             Development and paper-generation utilities
tests/               pytest suite and front-end node:test files
config.py            Environment-driven configuration
run.py               Development entry point
seed_admin.py        First-run administrator creation
seed_questions.py    Idempotent question-bank seeding
```

## Requirements

- Python 3.11 or newer (tested with Python 3.12)
- pip
- Chrome or Edge for browser speech recognition
- A Google Gemini API key for AI evaluation (free tier is sufficient for light
  use, subject to Google's rate limits and terms)
- Optional: [Ollama](https://ollama.com/) for local follow-up questions and
  resume analysis
- Optional: Node.js 20+ only if you want to run the front-end `node:test` files

The optional face models and MediaPipe/three.js builds are vendored, so no
download or CDN access is required for those features.

## Installation

### Windows (PowerShell)

```powershell
git clone https://github.com/pnaveenkumar-7/interviewiq.git
cd interviewiq
python -m venv venv
.\venv\Scripts\Activate.ps1
# If activation is blocked:
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and fill in SECRET_KEY, GEMINI_API_KEY, ADMIN_EMAIL, etc.
python seed_admin.py
python run.py
```

### Linux / macOS

```bash
git clone https://github.com/pnaveenkumar-7/interviewiq.git
cd interviewiq
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and fill in SECRET_KEY, GEMINI_API_KEY, ADMIN_EMAIL, etc.
python seed_admin.py
python run.py
```

Open <http://127.0.0.1:5000/>. The health endpoint is
<http://127.0.0.1:5000/health>.

> **Do not commit `.env`.** It is ignored by Git. The repository never ships a
> default administrator password.

## Configuration

All settings are read from environment variables, optionally loaded from `.env`
by `python-dotenv`. Copy `.env.example` and fill in only what you need.

| Variable | Required | Purpose |
|---|---|---|
| `SECRET_KEY` | Yes (production) | Signs session cookies. Generate with `python -c "import secrets; print(secrets.token_hex(32))"`. If unset, a random key is generated at startup, invalidating sessions on restart. |
| `GEMINI_API_KEY` | For AI scoring | Your own Google Gemini API key. Without it, AI evaluation is unavailable. |
| `GEMINI_MODEL` | No | Defaults to `gemini-2.5-flash`. |
| `FLASK_INSTANCE_PATH` | No | Moves the SQLite database and uploads outside the repository. Recommended for real deployments. |
| `DATABASE_URL` | No | Defaults to `sqlite:///app.db` inside `instance/`. |
| `ADMIN_NAME`, `ADMIN_EMAIL`, `ADMIN_PASSWORD` | For seeding | Used by `seed_admin.py`. Leave `ADMIN_PASSWORD` blank to generate a one-time random password. |
| `MAIL_*` | For invitations | SMTP server, port, username, password, sender, TLS/SSL. Use an app password. |
| `FACE_ENCRYPTION_KEY` | For face check | Fernet key for encrypted face templates. Back it up; losing it makes templates unreadable. |
| `LOCAL_LLM_URL`, `LOCAL_LLM_MODEL` | No | Ollama endpoint and model name. Default model suggestion: `qwen2.5:3b` (see license note below). |
| `FOLLOWUP_ENABLED` | No | Enables optional LLM follow-up questions. |
| `THREED_ROOM_ENABLED` | No | Enables the optional three.js interview room. |

See `.env.example` for the full list, including privacy, retention, adaptive
difficulty, export, and speech settings.

## First-run administrator setup

1. Set `ADMIN_NAME` and `ADMIN_EMAIL` in `.env`.
2. Run `python seed_admin.py`.
3. If `ADMIN_PASSWORD` is blank, the script generates a strong password and
   prints it **once**. Save it in a password manager.
4. Sign in at `/auth/login`.

There is no built-in default admin account or default password. Student
self-registration is disabled by default; administrators invite students from
the admin dashboard or enable `ALLOW_SELF_REGISTRATION=true` for a demo.

## Running the app

```bash
python run.py
```

For a production-style run, put the Flask app behind a WSGI server and HTTPS
reverse proxy, set a real `SECRET_KEY`, move `instance/` outside the repository
(`FLASK_INSTANCE_PATH`), restrict access to the admin routes, and configure
backups for the SQLite database. The development server in `run.py` is not
intended for public exposure.

## Tests

```bash
python -m pytest
```

The default suite runs 260 tests and skips the one browser end-to-end test that
needs a real camera and microphone. To run that test explicitly (Chrome and
Playwright required):

```powershell
# PowerShell
$env:RUN_BROWSER_E2E = "1"
python -m pytest tests/test_browser_voice_e2e.py
```

```bash
# Linux/macOS
RUN_BROWSER_E2E=1 python -m pytest tests/test_browser_voice_e2e.py
```

No real Gemini key is needed for the tests: they use an in-memory SQLite
database and mocked services.

Front-end unit tests (optional, Node.js 20+):

```bash
node --test tests/*.test.js
```

## Screenshots

Anonymized screenshot placeholders (add your own before publishing):

| View | Placeholder |
|---|---|
| Login | `docs/screenshots/login.png` — _to be added_ |
| Student dashboard | `docs/screenshots/dashboard.png` — _to be added_ |
| Interview session | `docs/screenshots/interview.png` — _to be added_ |
| Rubric report | `docs/screenshots/report.png` — _to be added_ |
| Admin overview | `docs/screenshots/admin.png` — _to be added_ |

Use only simulated names and `@example.com` addresses, and blur or disable the
camera preview. See `docs/screenshots/README.md`.

## Privacy notice

- **Raw audio and video stay in the browser by default.** Speech recognition
  uses the Web Speech API and MediaPipe face/pose analysis runs on-device, so
  no camera frames or microphone audio are uploaded in the default
  configuration. The single exception is the optional study recorder: with
  `STUDY_RECORDING_ENABLED=true`, the browser asks the student to share the
  entire screen plus audio, and one WebM recording per interview is uploaded
  and stored under `<instance>/recordings/` for faculty review. It is off by
  default and starts only after an explicit "Allow Screen + Audio Recording &
  Start" click, but it has no stored consent record, no automatic retention
  limit, and is not removed by in-app account deletion — deployers must add
  consent, retention, and deletion controls before enabling it.
- **Transcripts leave the machine when Gemini is configured.** Answer text,
  question text, and rubric context are sent to the Google Gemini API for
  evaluation, subject to Google's terms and data-handling policies. Deployers
  must tell students this and obtain consent.
- **Optional local processing.** Follow-up questions and resume analysis can use
  a local Ollama endpoint instead of a cloud API.
- **Stored data.** The SQLite database stores accounts, transcripts, scores,
  consent records, and derived metrics. Face templates, when enabled, are
  encrypted with `FACE_ENCRYPTION_KEY`. Resume text is processed for feedback.
  Interview recordings are written to disk only when the optional study
  recorder is enabled.
- **Deployer responsibility.** Institutions deploying InterviewIQ are responsible
  for student consent, age/guardian requirements, retention periods, access
  control, secure backups, and compliance with local data-protection law
  (for example, India's DPDP Act or GDPR where applicable). Set
  `PRIVACY_CONTACT_EMAIL`, `DATA_RETENTION_PERIOD`, and a real institutional
  privacy notice before collecting real student data.
- **Optional biometric face check.** Face identity verification is optional and
  only runs when the deployer configures it. When enabled, it stores an
  encrypted face template and a consent record. Biometric data is sensitive
  personal data: deployers must obtain explicit informed consent, offer a
  non-biometric alternative, define retention and deletion rules, and comply
  with applicable law (for example India's Digital Personal Data Protection
  Act, 2023, or GDPR where applicable).
- **Minimise sensitive content.** Ask students not to speak or type names, phone
  numbers, roll numbers, or other identifying information into answers.

## Limitations

- **Browser speech recognition** requires Chrome or Edge and an internet
  connection for the browser's speech service; Firefox and some managed
  environments are unsupported. Typed answers remain available.
- **Gemini free-tier limits.** The default free tier has per-minute and per-day
  quotas and can be rate-limited. Evaluation quality and latency depend on the
  configured model.
- **Feedback-only telemetry.** Camera and audio metrics are coaching signals,
  not proctoring. They can be wrong when lighting, glasses, camera placement, or
  background noise interfere, and they never affect the rubric score.
- **Face verification is a prototype.** It is an identity-check aid, not proof
  of identity, and can fail or be spoofed.
- **SQLite and single-node deployment.** SQLite is appropriate for a course
  project or small pilot. It is not a multi-tenant, high-concurrency database.
- **Optional 3D room.** The bundled `interview_room.glb` adds load time on the
  first question and only runs when WebGL is available; the standard 2D view
  remains the fallback.
- **Guidance, not hiring decisions.** Scores and resumes feedback are
  educational guidance, not an ATS result or a hiring recommendation.
- **Windows-first testing.** The project is developed on Windows; Linux CI runs
  the Python test suite, but manual browser/camera testing is still recommended.

## License

InterviewIQ is released under the **MIT License**. See [`LICENSE`](LICENSE).

Copyright (c) 2026 Naveen Kumar P.

Third-party dependencies and assets are listed in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). In particular:

- The optional default Ollama model, `qwen2.5:3b`, is distributed under the
  **Qwen Research License (non-commercial use only)**. Model weights are **not**
  bundled with this repository. Download the model yourself with Ollama and
  follow its license, or set `LOCAL_LLM_MODEL` to a permissively licensed model.
- Gemini API use requires **your own API key** and is subject to **Google's
  terms**.
- Vendored JavaScript (Chart.js, three.js, MediaPipe) and face models retain
  their own licenses.

## Citation

If you use InterviewIQ in academic work, see [`CITATION.cff`](CITATION.cff).
The paper DOI/URL is a placeholder until the paper is published.

## Contributing and security

- Read [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a pull request.
- Report vulnerabilities privately as described in [`SECURITY.md`](SECURITY.md).
- This project follows the [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).

## Acknowledgements

- Flask, SQLAlchemy, Chart.js, three.js, MediaPipe, OpenCV Zoo (YuNet/SFace),
  and the Ollama project.
- Google Gemini for optional rubric-based evaluation.
- The faculty guide, department, and study participants who supported the
  project.
