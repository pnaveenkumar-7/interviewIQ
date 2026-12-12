"""Student invitation completion and interview identity verification."""

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import smtplib
import time
from datetime import timedelta, timezone
from urllib.parse import urlsplit

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request,
    session, url_for,
)
from sqlalchemy.exc import SQLAlchemyError

from app.auth_utils import get_current_user, login_required, validate_csrf
from app.extensions import db
from app.models import (
    CURRENT_POLICY_VERSION, ConsentRecord, StudentInvitation, StudentProfile,
    User, VerificationChallenge, utc_now,
)
from app.services.face_identity_service import (
    FaceIdentityError, encrypt_face_embedding, extract_face_embedding, face_matches,
)
from app.services.mail_service import send_email

onboarding_bp = Blueprint("onboarding", __name__, url_prefix="/onboarding")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{30,100}$")


def _invitation_for_token(token):
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    invitation = StudentInvitation.query.filter_by(token_hash=token_hash).first()
    if not invitation or invitation.used_at is not None:
        return None
    expires_at = invitation.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= utc_now():
        return None
    return invitation


def _capture_from_form():
    encoded = request.form.get("face_image_data", "")
    if not encoded.startswith("data:image/jpeg;base64,"):
        raise FaceIdentityError("Capture a clear photo using the camera before continuing.")
    try:
        image_bytes = base64.b64decode(encoded.partition(",")[2], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise FaceIdentityError("The captured image is invalid. Please capture it again.") from exc
    max_bytes = int(current_app.config.get("FACE_CAPTURE_MAX_BYTES", 3 * 1024 * 1024))
    if not image_bytes or len(image_bytes) > max_bytes:
        raise FaceIdentityError("The captured image is empty or too large. Please capture it again.")
    return image_bytes


@onboarding_bp.route("/invite/<token>", methods=["GET", "POST"])
def complete_invitation(token):
    """Create a student account only from a valid, unused admin-issued invitation."""
    invitation = _invitation_for_token(token)
    if not invitation:
        return render_template("onboarding/invitation_invalid.html"), 410

    if request.method == "POST":
        validate_csrf()
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        registration_number = request.form.get("registration_number", "").strip()
        course_name = request.form.get("course_name", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        research_opt_in = bool(request.form.get("research_opt_in"))
        face_consent = bool(request.form.get("face_consent"))

        if not name or len(name) > 100:
            flash("Enter your full name (100 characters or fewer).", "danger")
        elif len(phone) > 32 or len(registration_number) > 64 or len(course_name) > 120:
            flash("One or more profile fields are too long.", "danger")
        elif not registration_number or not course_name:
            flash("Registration number and course are required.", "danger")
        elif len(password) < 8:
            flash("Password must be at least 8 characters long.", "danger")
        elif password != confirm_password:
            flash("Passwords do not match.", "danger")
        elif not request.form.get("agree_privacy"):
            flash("You must accept the privacy notice to create your account.", "danger")
        elif User.query.filter_by(email=invitation.email).first():
            flash("An account with this email already exists. Contact an administrator.", "danger")
        else:
            encrypted_template = None
            if face_consent:
                try:
                    encrypted_template = encrypt_face_embedding(
                        extract_face_embedding(_capture_from_form())
                    )
                except FaceIdentityError as exc:
                    flash(str(exc), "danger")

            if not face_consent or encrypted_template:
                now = utc_now()
                student = User(
                    name=name,
                    email=invitation.email,
                    role="student",
                    batch_id=invitation.batch_id,
                )
                student.set_password(password)
                db.session.add(student)
                db.session.flush()

                policy_version = current_app.config.get(
                    "CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION
                )
                db.session.add(
                    ConsentRecord(
                        user_id=student.id,
                        policy_version=policy_version,
                        accepted_at=now,
                        research_opt_in=research_opt_in,
                        research_opt_in_at=now if research_opt_in else None,
                        research_withdrawn_at=None,
                        research_policy_version=policy_version if research_opt_in else None,
                    )
                )
                db.session.add(
                    StudentProfile(
                        user_id=student.id,
                        phone=phone or None,
                        registration_number=registration_number,
                        course_name=course_name,
                        face_template=encrypted_template,
                        face_consent_at=now if encrypted_template else None,
                        face_policy_version=policy_version if encrypted_template else None,
                        reference_file_path=invitation.reference_file_path,
                        reference_file_name=invitation.reference_file_name,
                    )
                )
                invitation.used_at = now
                invitation.reference_file_path = None
                invitation.reference_file_name = None
                db.session.commit()
                flash("Your account is ready. Please log in to continue.", "success")
                return redirect(url_for("auth.login"))

    return render_template(
        "onboarding/complete_invitation.html",
        invitation=invitation,
        face_match_enabled=bool(current_app.config.get("FACE_ENCRYPTION_KEY")),
    )


def _identity_redirect_target():
    target = request.args.get("next", "")
    parsed = urlsplit(target)
    if not parsed.scheme and not parsed.netloc and parsed.path == url_for("interview.start_interview"):
        return parsed.path
    return url_for("interview.start_interview")


def _code_digest(user_id, code):
    secret = str(current_app.config.get("SECRET_KEY", "")).encode("utf-8")
    return hmac.new(secret, f"{user_id}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


@onboarding_bp.route("/identity", methods=["GET", "POST"])
@login_required
def verify_identity():
    """Verify a student with a local face match or a short-lived email code."""
    user = get_current_user()
    if user.role != "student":
        abort(403)
    profile = StudentProfile.query.filter_by(user_id=user.id).first()
    if not profile:
        # Existing student accounts predate the profile table; initialize them
        # without face data so they can use the emailed-code fallback.
        profile = StudentProfile(user_id=user.id)
        db.session.add(profile)
        db.session.commit()

    target = _identity_redirect_target()
    if request.method == "POST":
        validate_csrf()
        action = request.form.get("action", "")
        if action == "face_verify":
            if not profile.face_template:
                flash("Face registration is required. Please register your face below.", "warning")
            else:
                try:
                    if face_matches(profile.face_template, _capture_from_form()):
                        session["face_start_verified_until"] = int(time.time()) + 300
                        return redirect(target)
                    flash("Face scan did not match the registered profile. Interview access denied.", "danger")
                except FaceIdentityError as exc:
                    flash(str(exc), "danger")
        elif action == "enroll_face":
            try:
                raw_bytes = _capture_from_form()
                profile.face_template = encrypt_face_embedding(extract_face_embedding(raw_bytes))
                profile.face_consent_at = utc_now()
                profile.face_policy_version = current_app.config.get(
                    "CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION
                )
                db.session.commit()
                session["face_start_verified_until"] = int(time.time()) + 300
                flash("Face registered successfully. Identity verified for interview.", "success")
                return redirect(target)
            except FaceIdentityError as exc:
                flash(str(exc), "danger")
        elif action == "send_code":
            latest = (
                VerificationChallenge.query.filter_by(user_id=user.id)
                .order_by(VerificationChallenge.created_at.desc(), VerificationChallenge.id.desc())
                .first()
            )
            if latest:
                created_at = latest.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                if (utc_now() - created_at).total_seconds() < 60:
                    flash("A code was sent recently. Wait one minute before requesting another.", "warning")
                    return redirect(url_for("onboarding.verify_identity", next=target))

            code = f"{secrets.randbelow(1_000_000):06d}"
            now = utc_now()
            challenge = VerificationChallenge(
                user_id=user.id,
                code_hash=_code_digest(user.id, code),
                expires_at=now + timedelta(minutes=10),
            )
            try:
                send_email(
                    user.email,
                    "Your interview verification code",
                    f"Your code is {code}. It expires in 10 minutes. If you did not request it, ignore this email.",
                )
            except (OSError, RuntimeError, smtplib.SMTPException) as exc:
                logger_message = f"Email verification delivery failed for user {user.id}: {exc}"
                current_app.logger.warning(logger_message)
                flash("The verification email could not be sent. Check SMTP settings or try later.", "danger")
            else:
                VerificationChallenge.query.filter_by(user_id=user.id).delete(
                    synchronize_session=False
                )
                db.session.add(challenge)
                try:
                    db.session.commit()
                except SQLAlchemyError:
                    db.session.rollback()
                    current_app.logger.exception("Could not save an email verification challenge.")
                    flash("The verification request could not be saved. Please try again.", "danger")
                else:
                    flash("A verification code has been emailed to your account.", "success")
        elif action == "verify_code":
            challenge = (
                VerificationChallenge.query.filter_by(user_id=user.id, used_at=None)
                .order_by(VerificationChallenge.created_at.desc(), VerificationChallenge.id.desc())
                .first()
            )
            now = utc_now()
            if not challenge or challenge.failed_attempts >= 5:
                flash("Request a new verification code before trying again.", "danger")
            else:
                expires_at = challenge.expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                submitted = request.form.get("verification_code", "").strip()
                if (
                    expires_at <= now
                    or not re.fullmatch(r"\d{6}", submitted)
                    or not hmac.compare_digest(challenge.code_hash, _code_digest(user.id, submitted))
                ):
                    challenge.failed_attempts += 1
                    if challenge.failed_attempts >= 5:
                        challenge.used_at = now
                    db.session.commit()
                    flash("The code is incorrect or expired.", "danger")
                else:
                    challenge.used_at = now
                    db.session.commit()
                    session["face_start_verified_until"] = int(time.time()) + 300
                    return redirect(target)
        elif action == "remove_face":
            profile.face_template = None
            profile.face_consent_at = None
            profile.face_policy_version = None
            db.session.commit()
            session.pop("face_start_verified_until", None)
            flash("Your saved face template was removed. Use email verification for future interviews.", "success")
            return redirect(url_for("onboarding.verify_identity", next=target))
        else:
            abort(400)

    return render_template(
        "onboarding/identity_check.html",
        face_enrolled=bool(profile.face_template),
        next_url=target,
    )
