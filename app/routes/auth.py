from datetime import timedelta
import hashlib
import hmac
import re
import secrets
import smtplib
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, current_app
from app.extensions import db
from app.models import User, Batch, ConsentRecord, VerificationChallenge, CURRENT_POLICY_VERSION, utc_now
from app.auth_utils import validate_csrf, get_current_user
from app.services.mail_service import send_email

# Create Blueprint for authentication
auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

# Email validation regex pattern
EMAIL_REGEX = re.compile(r"^[\w\.-]+@[\w\.-]+\.\w+$")


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    """
    Legacy self-registration endpoint, disabled unless explicitly enabled for development.
    Production student accounts are created through administrator-issued invitations.
    """
    # If user is already logged in, redirect them
    logged_in_user = get_current_user()
    if logged_in_user:
        if logged_in_user.role == "admin":
            return redirect(url_for("admin.admin_index"))
        return redirect(url_for("dashboard.dashboard_index"))

    if not current_app.config.get("ALLOW_SELF_REGISTRATION", False):
        flash("Student accounts are created by administrator invitations.", "info")
        return redirect(url_for("auth.login"))

    batches = Batch.query.order_by(Batch.name.asc()).all()

    if request.method == "POST":
        validate_csrf()

        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        batch_id_raw = request.form.get("batch_id", "").strip()
        agree_privacy = request.form.get("agree_privacy")
        research_opt_in = bool(request.form.get("research_opt_in"))

        # Validation checks
        if not name or not email or not password or not confirm_password:
            flash("All fields are required.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw, research_opt_in=research_opt_in)

        if not agree_privacy:
            flash("You must agree to the privacy notice to create an account.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw, research_opt_in=research_opt_in)

        if not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)

        if len(password) < 8:
            flash("Password must be at least 8 characters long.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)

        # Validate optional batch_id if provided
        assigned_batch_id = None
        if batch_id_raw:
            try:
                parsed_batch_id = int(batch_id_raw)
                batch_obj = db.session.get(Batch, parsed_batch_id)
                if not batch_obj:
                    flash("Selected batch does not exist.", "danger")
                    return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)
                assigned_batch_id = parsed_batch_id
            except ValueError:
                flash("Invalid batch selection.", "danger")
                return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)

        # Check if email is already registered
        existing_user = User.query.filter_by(email=email).first()
        if existing_user:
            flash("An account with this email already exists.", "danger")
            return render_template("auth/register.html", name=name, email=email, batches=batches, selected_batch_id=batch_id_raw)

        # Create new student user and initial consent record in the SAME transaction
        new_student = User(
            name=name,
            email=email,
            role="student",
            batch_id=assigned_batch_id,
        )
        new_student.set_password(password)

        db.session.add(new_student)
        db.session.flush()

        policy_version = current_app.config.get("CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION)
        now = utc_now()
        consent_record = ConsentRecord(
            user_id=new_student.id,
            policy_version=policy_version,
            accepted_at=now,
            research_opt_in=research_opt_in,
            research_opt_in_at=now if research_opt_in else None,
            research_withdrawn_at=None,
            research_policy_version=policy_version if research_opt_in else None,
        )
        db.session.add(consent_record)
        db.session.commit()

        flash("Registration successful! Please log in to begin.", "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/register.html", batches=batches)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """
    Login endpoint for both students and placement officers/admins.
    Uses generic error messages to prevent email enumeration.
    """
    # If user is already logged in, route to appropriate landing page
    current = get_current_user()
    if current:
        if current.role == "admin":
            return redirect(url_for("admin.admin_index"))
        return redirect(url_for("dashboard.dashboard_index"))

    if request.method == "POST":
        validate_csrf()

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not email or not password:
            flash("Invalid email or password.", "danger")
            return render_template("auth/login.html", email=email)

        user = User.query.filter_by(email=email).first()

        # Check user existence and verify hashed password
        if not user or not user.check_password(password):
            # Deliberately generic message: does not reveal if email or password was wrong
            flash("Invalid email or password.", "danger")
            return render_template("auth/login.html", email=email)

        # Security practice: clear any existing session data before storing new user session
        session.clear()
        session["user_id"] = user.id

        flash(f"Welcome back, {user.name}!", "success")

        # Route by role
        if user.role == "admin":
            return redirect(url_for("admin.admin_index"))
        return redirect(url_for("dashboard.dashboard_index"))

    return render_template("auth/login.html")


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """
    Logout endpoint.
    Restricted to POST requests with CSRF validation to protect against forced logout CSRF.
    """
    validate_csrf()
    session.clear()
    flash("You have been logged out successfully.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/delete-account", methods=["POST"])
def delete_account():
    """
    Convenience alias for student account deletion via /auth/delete-account.
    """
    from app.routes.privacy import delete_account as privacy_delete_account
    return privacy_delete_account()


def _reset_otp_digest(user_id, code):
    """Computes an HMAC-SHA256 digest for password-reset OTPs."""
    key = str(current_app.config.get("SECRET_KEY") or "").encode("utf-8")
    msg = f"pwreset:{int(user_id)}:{code}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    """Sends a 6-digit password reset OTP via email."""
    if get_current_user():
        return redirect(url_for("dashboard.dashboard_index"))

    if request.method == "POST":
        validate_csrf()
        email = request.form.get("email", "").strip().lower()
        if not email or not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return render_template("auth/forgot_password.html", email=email)

        user = User.query.filter_by(email=email).first()
        if user:
            latest = (
                VerificationChallenge.query.filter_by(user_id=user.id)
                .order_by(VerificationChallenge.created_at.desc(), VerificationChallenge.id.desc())
                .first()
            )
            if latest:
                created_at = latest.created_at
                if created_at.tzinfo is None:
                    from datetime import timezone
                    created_at = created_at.replace(tzinfo=timezone.utc)
                if (utc_now() - created_at).total_seconds() < 60:
                    flash("An OTP was sent recently. Please wait 60 seconds before requesting another.", "warning")
                    return redirect(url_for("auth.reset_password", email=email))

            code = f"{secrets.randbelow(1_000_000):06d}"
            now = utc_now()
            challenge = VerificationChallenge(
                user_id=user.id,
                code_hash=_reset_otp_digest(user.id, code),
                expires_at=now + timedelta(minutes=10),
            )
            try:
                send_email(
                    user.email,
                    "Password Reset OTP - InterviewIQ",
                    (
                        f"Your InterviewIQ password reset OTP is: {code}\n\n"
                        "This code expires in 10 minutes. If you did not request a password reset, ignore this email."
                    ),
                )
            except (OSError, RuntimeError, smtplib.SMTPException) as exc:
                current_app.logger.warning("Password reset OTP email failed for user %s: %s", user.id, exc)
                flash("Could not send the OTP email. Check SMTP settings or try again later.", "danger")
                return render_template("auth/forgot_password.html", email=email)

            VerificationChallenge.query.filter_by(user_id=user.id).delete(synchronize_session=False)
            db.session.add(challenge)
            db.session.commit()

        flash("If an account exists for that email, a 6-digit OTP has been sent (valid for 10 minutes).", "info")
        return redirect(url_for("auth.reset_password", email=email))

    return render_template("auth/forgot_password.html")


@auth_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    """Verifies the 6-digit email OTP and updates the user's password."""
    if get_current_user():
        return redirect(url_for("dashboard.dashboard_index"))

    email = (request.values.get("email") or "").strip().lower()

    if request.method == "POST":
        validate_csrf()
        otp = request.form.get("otp", "").strip()
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not email or not EMAIL_REGEX.match(email):
            flash("Please enter a valid email address.", "danger")
            return render_template("auth/reset_password.html", email=email)
        if len(new_password) < 8:
            flash("Password must be at least 8 characters long.", "danger")
            return render_template("auth/reset_password.html", email=email)
        if new_password != confirm_password:
            flash("Passwords do not match.", "danger")
            return render_template("auth/reset_password.html", email=email)

        user = User.query.filter_by(email=email).first()
        challenge = (
            VerificationChallenge.query.filter_by(user_id=user.id, used_at=None)
            .order_by(VerificationChallenge.created_at.desc(), VerificationChallenge.id.desc())
            .first()
            if user
            else None
        )
        now = utc_now()
        if not challenge or challenge.failed_attempts >= 5:
            flash("Invalid or expired OTP. Please request a new code.", "danger")
            return render_template("auth/reset_password.html", email=email)

        expires_at = challenge.expires_at
        if expires_at.tzinfo is None:
            from datetime import timezone
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        if (
            expires_at <= now
            or not re.fullmatch(r"\d{6}", otp)
            or not hmac.compare_digest(challenge.code_hash, _reset_otp_digest(user.id, otp))
        ):
            challenge.failed_attempts += 1
            if challenge.failed_attempts >= 5:
                challenge.used_at = now
            db.session.commit()
            flash("Invalid or expired OTP.", "danger")
            return render_template("auth/reset_password.html", email=email)

        challenge.used_at = now
        user.set_password(new_password)
        db.session.commit()
        flash("Password reset successful! You can now log in.", "success")
        return redirect(url_for("auth.login", email=email))

    return render_template("auth/reset_password.html", email=email)
