import os
import time
from flask import Flask, jsonify, render_template, g, request, redirect, url_for, session
from config import Config
from app.extensions import db


def _ensure_sqlite_schema_upgrades():
    """Safely adds additive columns to existing SQLite databases."""
    table_additions = {
        "consent_records": [
            ("research_opt_in", "BOOLEAN NOT NULL DEFAULT 0"),
            ("research_opt_in_at", "DATETIME"),
            ("research_withdrawn_at", "DATETIME"),
            ("research_policy_version", "VARCHAR(20)"),
        ],
        "questions": [
            ("role_slug", "VARCHAR(64)"),
            ("skill_tags", "TEXT"),
            ("owner_user_id", "INTEGER"),
            ("is_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
            ("ideal_points_reviewed", "BOOLEAN NOT NULL DEFAULT 1"),
            ("updated_by_id", "INTEGER"),
            ("updated_at", "DATETIME"),
        ],
        "interview_sessions": [
            ("target_role", "VARCHAR(64)"),
            ("persona", "VARCHAR(32) NOT NULL DEFAULT 'mentor'"),
            ("speech_lang", "VARCHAR(16) NOT NULL DEFAULT 'en-IN'"),
            ("tab_switch_count", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "placement_drives": [
            ("total_rounds", "INTEGER NOT NULL DEFAULT 1"),
            ("rounds_detail", "TEXT"),
            ("custom_questions_json", "TEXT"),
        ],
        "placement_applications": [
            ("current_round", "VARCHAR(64)"),
            ("custom_answers_json", "TEXT"),
        ],
    }
    changed = False
    for table_name, additions in table_additions.items():
        rows = db.session.execute(db.text(f"PRAGMA table_info({table_name})")).fetchall()
        existing_cols = {row[1] for row in rows}
        for col_name, col_def in additions:
            if col_name not in existing_cols:
                db.session.execute(
                    db.text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
                )
                changed = True
    if changed:
        db.session.commit()


def create_app(config_class=Config, test_config=None):
    """
    Application factory pattern.
    Creates, configures, and returns an instance of the Flask application.
    Supports test_config for in-memory testing.
    """
    custom_instance_path = os.environ.get("FLASK_INSTANCE_PATH", "").strip()
    if custom_instance_path:
        app = Flask(__name__, instance_path=os.path.abspath(custom_instance_path))
    else:
        app = Flask(__name__)
    app.config.from_object(config_class)

    # Apply test configuration overrides if provided (e.g., in-memory SQLite)
    if test_config:
        app.config.update(test_config)

    # Ensure the instance folder exists if using file-based SQLite
    if not app.config.get("TESTING"):
        os.makedirs(app.instance_path, exist_ok=True)

    # Initialize SQLAlchemy database with the application
    db.init_app(app)

    # Import models so SQLAlchemy metadata registers all tables
    from app import models  # noqa: F401

    # Automatically create database tables if they do not exist, then apply safe additive upgrades
    with app.app_context():
        db.create_all()
        _ensure_sqlite_schema_upgrades()

    # Load and validate practice exercises bank at app start (fails clearly if invalid)
    from app.services.improvement_service import load_exercises
    load_exercises()

    # Context processor to inject CSRF generator and current_user into all templates
    @app.context_processor
    def inject_template_globals():
        from app.auth_utils import generate_csrf_token, get_current_user
        return {
            "csrf_token": generate_csrf_token,
            "current_user": get_current_user()
        }

    # Before request hook to load current_user into Flask's 'g' object
    @app.before_request
    def load_user():
        from app.auth_utils import get_current_user
        g.current_user = get_current_user()

    # Teardown appcontext hook to remove scoped database session
    @app.teardown_appcontext
    def shutdown_session(exception=None):
        db.session.remove()

    # Before request hook to enforce mandatory privacy consent
    @app.before_request
    def enforce_student_consent():
        """
        Enforce privacy policy consent app-wide.
        A logged-in student without a consent record for CURRENT_POLICY_VERSION
        is redirected to /consent for every route, including POST and evaluation routes,
        except: /consent, /privacy, login, logout, register, and static files.
        Admins are exempt.
        """
        from app.auth_utils import get_current_user
        user = get_current_user()
        if not user or user.role != "student":
            return None

        path = request.path
        endpoint = request.endpoint or ""

        # Exempt static assets
        if path.startswith("/static/") or endpoint == "static":
            return None

        # Exempt paths
        exempt_paths = {
            "/consent",
            "/privacy",
            "/auth/login",
            "/auth/logout",
            "/auth/register",
        }
        if path in exempt_paths:
            return None

        # Exempt endpoints
        exempt_endpoints = {
            "privacy.consent",
            "privacy.privacy",
            "auth.login",
            "auth.logout",
            "auth.register",
        }
        if endpoint in exempt_endpoints:
            return None

        # Check for consent record matching CURRENT_POLICY_VERSION
        from app.models import ConsentRecord, CURRENT_POLICY_VERSION
        policy_version = app.config.get("CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION)
        has_consent = ConsentRecord.query.filter_by(
            user_id=user.id,
            policy_version=policy_version
        ).first() is not None

        if not has_consent:
            return redirect(url_for("privacy.consent"))

    @app.before_request
    def enforce_interview_identity():
        """Require a fresh identity check to begin and authorize only that session."""
        if not app.config.get("FACE_VERIFICATION_ENFORCED", True):
            return None

        endpoint = request.endpoint or ""
        if not endpoint.startswith("interview.") or endpoint == "interview.room3d_preview":
            return None

        from app.auth_utils import get_current_user
        user = get_current_user()
        if not user or user.role != "student":
            return None

        if endpoint == "interview.start_interview":
            verified_until = session.get("face_start_verified_until", 0)
            if isinstance(verified_until, int) and verified_until >= int(time.time()):
                return None
            return redirect(url_for("onboarding.verify_identity", next=url_for("interview.start_interview")))

        route_session_id = (request.view_args or {}).get("session_id")
        if route_session_id is not None and session.get("authorized_interview_id") == route_session_id:
            return None
        return redirect(url_for("onboarding.verify_identity", next=url_for("interview.start_interview")))

    # Error handlers
    @app.errorhandler(404)
    def page_not_found(e):
        return render_template("404.html"), 404

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("403.html"), 403

    # Health check route
    @app.route("/health")
    def health_check():
        """
        Health check endpoint to verify that the server is up and running.
        """
        return jsonify({"status": "ok"})

    # Home route: redirects to appropriate landing page or login
    @app.route("/")
    def index():
        from app.auth_utils import get_current_user
        from flask import redirect, url_for
        user = get_current_user()
        if not user:
            return redirect(url_for("auth.login"))
        if user.role == "admin":
            return redirect(url_for("admin.admin_index"))
        return redirect(url_for("dashboard.dashboard_index"))

    # Register blueprints for modular structure
    from app.routes.auth import auth_bp
    from app.routes.interview import interview_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.admin import admin_bp
    from app.routes.privacy import privacy_bp
    from app.routes.onboarding import onboarding_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(onboarding_bp)
    app.register_blueprint(interview_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(privacy_bp)

    @app.cli.command("cleanup-resumes")
    def cleanup_resumes_command():
        """Delete stored resumes and resume-based questions older than RESUME_RETENTION_DAYS."""
        from app.services.resume_storage_service import cleanup_expired_resumes
        deleted_count = cleanup_expired_resumes()
        print(f"Cleaned up {deleted_count} expired resume(s).")

    @app.cli.command("cleanup-student-invitations")
    def cleanup_student_invitations_command():
        """Delete expired student invitations, their reference documents, and verification codes."""
        from app.services.student_reference_service import cleanup_expired_student_invitations
        invitation_count, code_count = cleanup_expired_student_invitations()
        print(
            f"Cleaned up {invitation_count} expired invitation(s) and "
            f"{code_count} expired verification code(s)."
        )

    return app
