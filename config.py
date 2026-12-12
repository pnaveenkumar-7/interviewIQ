import os
import secrets
from dotenv import load_dotenv

# Load environment variables from .env file in the project root
load_dotenv()

# A generated key keeps local development working without committing a shared
# secret, but sessions are invalidated on every restart. Set SECRET_KEY in .env
# (or the deployment environment) for any persistent installation.
_GENERATED_SECRET_KEY = secrets.token_hex(32)


class Config:
    """
    Application configuration class.
    Reads sensitive settings and configuration options from environment variables.
    """
    # Secret key used for signing session cookies and security tokens
    SECRET_KEY = os.environ.get("SECRET_KEY", "").strip() or _GENERATED_SECRET_KEY

    # Database URI for SQLAlchemy; defaults to SQLite inside the instance folder
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL", "sqlite:///app.db")

    # Disable SQLAlchemy event tracking overhead
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Security settings for session cookies
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # Google Gemini API configuration
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

    # Practice mode selection configuration (allows choosing between adaptive and fixed)
    ALLOW_MODE_CHOICE = os.environ.get("ALLOW_MODE_CHOICE", "True").lower() in ("true", "1", "yes")

    # Privacy and Data Retention Settings
    PRIVACY_CONTACT_EMAIL = os.environ.get("PRIVACY_CONTACT_EMAIL", "privacy@example.com").strip()
    DATA_RETENTION_PERIOD = os.environ.get("DATA_RETENTION_PERIOD", "until the end of the project evaluation period").strip()
    CURRENT_POLICY_VERSION = "1.4"

    # Admin-issued student invitations and email delivery
    ALLOW_SELF_REGISTRATION = os.environ.get("ALLOW_SELF_REGISTRATION", "false").strip().lower() in ("true", "1", "yes")
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "").strip()
    MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").strip().lower() in ("true", "1", "yes")
    MAIL_USE_SSL = os.environ.get("MAIL_USE_SSL", "false").strip().lower() in ("true", "1", "yes")
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "").strip()
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", "").strip()
    MAIL_TIMEOUT_SECONDS = int(os.environ.get("MAIL_TIMEOUT_SECONDS", "15"))
    STUDENT_INVITATION_HOURS = int(os.environ.get("STUDENT_INVITATION_HOURS", "48"))
    STUDENT_REFERENCE_MAX_BYTES = int(os.environ.get("STUDENT_REFERENCE_MAX_BYTES", str(5 * 1024 * 1024)))
    FACE_CAPTURE_MAX_BYTES = int(os.environ.get("FACE_CAPTURE_MAX_BYTES", str(3 * 1024 * 1024)))
    FACE_CAPTURE_MAX_PIXELS = int(os.environ.get("FACE_CAPTURE_MAX_PIXELS", "4000000"))
    FACE_ENCRYPTION_KEY = os.environ.get("FACE_ENCRYPTION_KEY", "").strip()
    FACE_MATCH_THRESHOLD = float(os.environ.get("FACE_MATCH_THRESHOLD", "0.363"))
    FACE_VERIFICATION_ENFORCED = os.environ.get("FACE_VERIFICATION_ENFORCED", "true").strip().lower() in ("true", "1", "yes")
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_CONTENT_LENGTH", str(50 * 1024 * 1024)))

    # Voice & Camera Delivery Metrics Settings (Stage 13, Steps 3-5; feedback only)
    CAMERA_SAMPLE_FPS = int(os.environ.get("CAMERA_SAMPLE_FPS", "6"))
    CAMERA_DELEGATE = os.environ.get("CAMERA_DELEGATE", "GPU").strip().upper()
    CAMERA_DEBUG = os.environ.get("CAMERA_DEBUG", "false").strip().lower() in ("true", "1", "yes")
    METRICS_LOW_EYE_CONTACT_PCT = float(os.environ.get("METRICS_LOW_EYE_CONTACT_PCT", "50.0"))
    METRICS_LOW_FACE_VISIBLE_PCT = float(os.environ.get("METRICS_LOW_FACE_VISIBLE_PCT", "70.0"))
    METRICS_LOW_HEAD_STEADINESS = float(os.environ.get("METRICS_LOW_HEAD_STEADINESS", "65.0"))
    METRICS_FLAT_VOLUME_VARIATION = float(os.environ.get("METRICS_FLAT_VOLUME_VARIATION", "0.015"))
    METRICS_LONG_PAUSE_SEC_THRESHOLD = float(os.environ.get("METRICS_LONG_PAUSE_SEC_THRESHOLD", "4.0"))
    METRICS_LOW_SPEAKING_RATIO = float(os.environ.get("METRICS_LOW_SPEAKING_RATIO", "0.45"))

    # Local LLM (Ollama) & Follow-Up Question Engine Configuration (Stage 14)
    LOCAL_LLM_URL = os.environ.get("LOCAL_LLM_URL", "http://127.0.0.1:11434").strip().rstrip("/")
    LOCAL_LLM_MODEL = os.environ.get("LOCAL_LLM_MODEL", "qwen2.5:3b").strip()
    RESUME_ANALYSIS_TIMEOUT_SECONDS = float(os.environ.get("RESUME_ANALYSIS_TIMEOUT_SECONDS", "60"))
    RESUME_ANALYSIS_MAX_TOKENS = int(os.environ.get("RESUME_ANALYSIS_MAX_TOKENS", "700"))
    RESUME_ANALYSIS_TEMPERATURE = float(os.environ.get("RESUME_ANALYSIS_TEMPERATURE", "0.2"))
    RESUME_ANALYSIS_MAX_CHARS = int(os.environ.get("RESUME_ANALYSIS_MAX_CHARS", "12000"))
    FOLLOWUP_ENABLED = os.environ.get("FOLLOWUP_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    FOLLOWUP_TIMEOUT_SECONDS = float(os.environ.get("FOLLOWUP_TIMEOUT_SECONDS", "3.5"))
    FOLLOWUP_WAIT_BUDGET_SECONDS = float(os.environ.get("FOLLOWUP_WAIT_BUDGET_SECONDS", "2.5"))
    FOLLOWUP_MAX_PER_SESSION = int(os.environ.get("FOLLOWUP_MAX_PER_SESSION", "3"))
    FOLLOWUP_MAX_PER_QUESTION = int(os.environ.get("FOLLOWUP_MAX_PER_QUESTION", "1"))
    FOLLOWUP_MIN_ANSWER_WORDS = int(os.environ.get("FOLLOWUP_MIN_ANSWER_WORDS", "8"))
    FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS = int(os.environ.get("FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS", "1200"))
    FOLLOWUP_MIN_WORDS = int(os.environ.get("FOLLOWUP_MIN_WORDS", "5"))
    FOLLOWUP_MAX_WORDS = int(os.environ.get("FOLLOWUP_MAX_WORDS", "30"))
    FOLLOWUP_MAX_TOKENS = int(os.environ.get("FOLLOWUP_MAX_TOKENS", "72"))
    FOLLOWUP_TEMPERATURE = float(os.environ.get("FOLLOWUP_TEMPERATURE", "0.2"))
    FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS = float(os.environ.get("FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS", "1.5"))
    OLLAMA_HEALTH_CACHE_TTL_SECONDS = float(os.environ.get("OLLAMA_HEALTH_CACHE_TTL_SECONDS", "45.0"))
    OLLAMA_KEEP_ALIVE = os.environ.get("OLLAMA_KEEP_ALIVE", "30m").strip() or "30m"
    FOLLOWUP_DUPLICATE_SIMILARITY_THRESHOLD = float(os.environ.get("FOLLOWUP_DUPLICATE_SIMILARITY_THRESHOLD", "0.7"))

    # Comparison Narration Settings (Stage 14, Step 9)
    COMPARISON_NARRATION_ENABLED = os.environ.get("COMPARISON_NARRATION_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    COMPARISON_TIMEOUT_SECONDS = float(os.environ.get("COMPARISON_TIMEOUT_SECONDS", "6"))
    COMPARISON_MAX_WORDS = int(os.environ.get("COMPARISON_MAX_WORDS", "110"))
    COMPARISON_MAX_TOKENS = int(os.environ.get("COMPARISON_MAX_TOKENS", "220"))
    COMPARISON_TEMPERATURE = float(os.environ.get("COMPARISON_TEMPERATURE", "0.2"))
    COMPARISON_WPM_NOISE_THRESHOLD = float(os.environ.get("COMPARISON_WPM_NOISE_THRESHOLD", "10.0"))
    COMPARISON_PCT_NOISE_THRESHOLD = float(os.environ.get("COMPARISON_PCT_NOISE_THRESHOLD", "5.0"))
    COMPARISON_PAUSE_NOISE_SEC = float(os.environ.get("COMPARISON_PAUSE_NOISE_SEC", "0.5"))
    COMPARISON_FILLER_NOISE_THRESHOLD = float(os.environ.get("COMPARISON_FILLER_NOISE_THRESHOLD", "1.0"))

    # Evaluation Study & Blind Faculty Exports Settings
    FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE = int(os.environ.get("FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE", "40"))
    FACULTY_EXPORT_MAX_SAMPLE_SIZE = int(os.environ.get("FACULTY_EXPORT_MAX_SAMPLE_SIZE", "200"))
    FACULTY_EXPORT_DEFAULT_SEED = int(os.environ.get("FACULTY_EXPORT_DEFAULT_SEED", "42"))
    FACULTY_FOLLOWUP_EXCERPT_MAX_CHARS = int(os.environ.get("FACULTY_FOLLOWUP_EXCERPT_MAX_CHARS", "400"))
    STUDY_MIN_CORRELATION_PAIRS = int(os.environ.get("STUDY_MIN_CORRELATION_PAIRS", "5"))

    # Animated 3D Interview Room Settings (Stage 16, default off until manual checks pass)
    THREED_ROOM_ENABLED = os.environ.get("THREED_ROOM_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    THREED_INTRO_DURATION_MS = int(os.environ.get("THREED_INTRO_DURATION_MS", "2400"))
    THREED_MAX_PIXEL_RATIO = float(os.environ.get("THREED_MAX_PIXEL_RATIO", "1.5"))

    # Speech Recognition Language (Web Speech API)
    SPEECH_RECOGNITION_LANG = os.environ.get("SPEECH_RECOGNITION_LANG", "en-IN").strip() or "en-IN"

    # Job Roles, Mandatory Resume Upload & Resume-Based Questions (Stage 15 / Roles & Resume)
    RESUME_REQUIRED = os.environ.get("RESUME_REQUIRED", "true").strip().lower() in ("true", "1", "yes")
    RESUME_MAX_FILE_SIZE_BYTES = int(os.environ.get("RESUME_MAX_FILE_SIZE_BYTES", str(2 * 1024 * 1024)))
    RESUME_RETENTION_DAYS = int(os.environ.get("RESUME_RETENTION_DAYS", "90"))
    RESUME_STORED_TEXT_MAX_CHARS = int(os.environ.get("RESUME_STORED_TEXT_MAX_CHARS", "20000"))
    RESUME_UPLOAD_DIR = os.environ.get("RESUME_UPLOAD_DIR", "").strip()

    RESUME_QUESTION_POOL_SIZE = int(os.environ.get("RESUME_QUESTION_POOL_SIZE", "6"))
    RESUME_QUESTION_MIN_WORDS = int(os.environ.get("RESUME_QUESTION_MIN_WORDS", "6"))
    RESUME_QUESTION_MAX_WORDS = int(os.environ.get("RESUME_QUESTION_MAX_WORDS", "35"))
    RESUME_QUESTION_MAX_TOKENS = int(os.environ.get("RESUME_QUESTION_MAX_TOKENS", "500"))
    RESUME_QUESTION_TEMPERATURE = float(os.environ.get("RESUME_QUESTION_TEMPERATURE", "0.2"))
    RESUME_QUESTION_TIMEOUT_SECONDS = float(os.environ.get("RESUME_QUESTION_TIMEOUT_SECONDS", "45"))
    RESUME_QUESTION_AVOID_RECENT_SESSIONS = int(os.environ.get("RESUME_QUESTION_AVOID_RECENT_SESSIONS", "3"))
    RESUME_QUESTION_DUPLICATE_THRESHOLD = float(os.environ.get("RESUME_QUESTION_DUPLICATE_THRESHOLD", "0.7"))

    ROLE_SESSION_COMPULSORY_WARMUP_TEXTS = (
        "Tell me about yourself and your academic background in computer applications.",
        "What hobbies or extracurricular activities do you pursue outside of academics?",
    )
    ROLE_SESSION_HR_COUNT = int(os.environ.get("ROLE_SESSION_HR_COUNT", "1"))
    ROLE_SESSION_TECH_COUNT = int(os.environ.get("ROLE_SESSION_TECH_COUNT", "3"))
    ROLE_SESSION_CODING_COUNT = int(os.environ.get("ROLE_SESSION_CODING_COUNT", "1"))
    ROLE_SESSION_RESUME_MAX_COUNT = int(os.environ.get("ROLE_SESSION_RESUME_MAX_COUNT", "2"))
    ROLE_SESSION_BEHAVIORAL_COUNT = int(os.environ.get("ROLE_SESSION_BEHAVIORAL_COUNT", "1"))
    ROLE_QUESTION_MIN_WORDS = int(os.environ.get("ROLE_QUESTION_MIN_WORDS", "3"))
    ROLE_QUESTION_MAX_WORDS = int(os.environ.get("ROLE_QUESTION_MAX_WORDS", "45"))
    CODING_QUESTION_MIN_WORDS = int(os.environ.get("CODING_QUESTION_MIN_WORDS", "8"))
    CODING_QUESTION_MAX_WORDS = int(os.environ.get("CODING_QUESTION_MAX_WORDS", "70"))

    EXPORT_INCLUDE_RESUME_QUESTIONS = os.environ.get("EXPORT_INCLUDE_RESUME_QUESTIONS", "false").strip().lower() in ("true", "1", "yes")

    # Phase 1-8 Feature Flags (safe defaults; can be toggled off before demo)
    IDEAL_POINTS_ENABLED = os.environ.get("IDEAL_POINTS_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    EMBEDDING_COVERAGE_ENABLED = os.environ.get("EMBEDDING_COVERAGE_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    OLLAMA_EMBED_MODEL = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text").strip() or "nomic-embed-text"
    EMBEDDING_COVERAGE_THRESHOLD = float(os.environ.get("EMBEDDING_COVERAGE_THRESHOLD", "0.55"))
    EMBEDDING_TIMEOUT_SECONDS = float(os.environ.get("EMBEDDING_TIMEOUT_SECONDS", "1.2"))

    SCORE_EVIDENCE_ENABLED = os.environ.get("SCORE_EVIDENCE_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    ADMIN_QUESTION_MANAGEMENT_ENABLED = os.environ.get("ADMIN_QUESTION_MANAGEMENT_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    ADAPTIVE_DIFFICULTY_ENABLED = os.environ.get("ADAPTIVE_DIFFICULTY_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    ADAPTIVE_DIFFICULTY_UP_THRESHOLD = float(os.environ.get("ADAPTIVE_DIFFICULTY_UP_THRESHOLD", "7.5"))
    ADAPTIVE_DIFFICULTY_DOWN_THRESHOLD = float(os.environ.get("ADAPTIVE_DIFFICULTY_DOWN_THRESHOLD", "5.0"))
    ADAPTIVE_COVERAGE_UP_THRESHOLD = float(os.environ.get("ADAPTIVE_COVERAGE_UP_THRESHOLD", "0.70"))
    ADAPTIVE_COVERAGE_DOWN_THRESHOLD = float(os.environ.get("ADAPTIVE_COVERAGE_DOWN_THRESHOLD", "0.35"))

    PROGRESS_CHARTS_ENABLED = os.environ.get("PROGRESS_CHARTS_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    MULTILINGUAL_SPEECH_ENABLED = os.environ.get("MULTILINGUAL_SPEECH_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    # Communication blend weights (content vs transcript-based speech delivery)
    COMM_CONTENT_WEIGHT = float(os.environ.get("COMM_CONTENT_WEIGHT", "0.7"))
    COMM_DELIVERY_WEIGHT = float(os.environ.get("COMM_DELIVERY_WEIGHT", "0.3"))
    COMM_MIN_WORDS_FOR_VOICE_LIFT = int(os.environ.get("COMM_MIN_WORDS_FOR_VOICE_LIFT", "5"))

    # Optional local screen + microphone recording for faculty review (off by default)
    STUDY_RECORDING_ENABLED = os.environ.get("STUDY_RECORDING_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    # Per-recording upload cap (bytes); default 100 MB
    STUDY_RECORDING_MAX_BYTES = int(os.environ.get("STUDY_RECORDING_MAX_BYTES", str(100 * 1024 * 1024)))
