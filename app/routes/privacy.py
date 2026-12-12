from datetime import datetime, timezone
import os
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, current_app, abort
from app.extensions import db
from app.models import (
    User, InterviewSession, Answer, AnswerMetrics, FollowUp, Score, ImprovementPlanItem,
    QuestionSelectionLog, SkillProfile, SessionComparison, ConsentRecord, StudentResume, Question,
    VerificationChallenge, CURRENT_POLICY_VERSION
)
from app.auth_utils import validate_csrf, get_current_user
from config import Config

privacy_bp = Blueprint("privacy", __name__)


def is_user_research_opted_in(user_id):
    """Returns True if the student currently has active optional research opt-in consent."""
    return (
        ConsentRecord.query.filter_by(user_id=user_id, research_opt_in=True).first()
        is not None
    )


def set_research_consent(user_id, opted_in, policy_version=None):
    """
    Updates optional research study participation consent for a student.
    Withdrawal clears research_opt_in across all ConsentRecord rows for the user
    so they are immediately excluded from all future research exports.
    """
    now = datetime.now(timezone.utc)
    active_version = policy_version or CURRENT_POLICY_VERSION
    records = (
        ConsentRecord.query.filter_by(user_id=user_id)
        .order_by(ConsentRecord.accepted_at.desc(), ConsentRecord.id.desc())
        .all()
    )

    if opted_in:
        target = next((r for r in records if r.policy_version == active_version), None)
        if not target:
            target = ConsentRecord(
                user_id=user_id,
                policy_version=active_version,
                accepted_at=now,
            )
            db.session.add(target)
        target.research_opt_in = True
        target.research_opt_in_at = now
        target.research_withdrawn_at = None
        target.research_policy_version = active_version
    else:
        for rec in records:
            if rec.research_opt_in:
                rec.research_withdrawn_at = now
            rec.research_opt_in = False
        if records:
            records[0].research_policy_version = records[0].research_policy_version or active_version
            if records[0].research_withdrawn_at is None:
                records[0].research_withdrawn_at = now

    db.session.commit()


@privacy_bp.route("/privacy", methods=["GET"])
def privacy():
    """
    Public Privacy Notice page in plain, simple English.
    Accessible without logging in.
    """
    retention_period = current_app.config.get("DATA_RETENTION_PERIOD", Config.DATA_RETENTION_PERIOD)
    contact_email = current_app.config.get("PRIVACY_CONTACT_EMAIL", Config.PRIVACY_CONTACT_EMAIL)
    policy_version = current_app.config.get("CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION)

    return render_template(
        "privacy.html",
        policy_version=policy_version,
        retention_period=retention_period,
        contact_email=contact_email
    )


@privacy_bp.route("/consent", methods=["GET", "POST"])
def consent():
    """
    Mandatory consent collection page.
    Redirects students here if they haven't accepted the CURRENT_POLICY_VERSION.
    """
    user = get_current_user()
    if not user:
        return redirect(url_for("auth.login"))

    # Admins are exempt from student consent requirement
    if user.role == "admin":
        return redirect(url_for("admin.admin_index"))

    policy_version = current_app.config.get("CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION)

    # Check if student already gave consent
    existing_record = ConsentRecord.query.filter_by(
        user_id=user.id,
        policy_version=policy_version
    ).first()

    if existing_record and request.method == "GET":
        return redirect(url_for("dashboard.dashboard_index"))

    retention_period = current_app.config.get("DATA_RETENTION_PERIOD", Config.DATA_RETENTION_PERIOD)
    contact_email = current_app.config.get("PRIVACY_CONTACT_EMAIL", Config.PRIVACY_CONTACT_EMAIL)

    if request.method == "POST":
        validate_csrf()

        agree = request.form.get("agree_privacy")
        research_opt_in = bool(request.form.get("research_opt_in"))
        if not agree:
            flash("You must review and agree to the privacy notice before using the application.", "danger")
            return render_template(
                "auth/consent.html",
                policy_version=policy_version,
                retention_period=retention_period,
                contact_email=contact_email,
                research_opt_in=research_opt_in,
            ), 400

        now = datetime.now(timezone.utc)
        # Save mandatory consent record + optional research opt-in choice
        if not existing_record:
            new_record = ConsentRecord(
                user_id=user.id,
                policy_version=policy_version,
                accepted_at=now,
                research_opt_in=research_opt_in,
                research_opt_in_at=now if research_opt_in else None,
                research_withdrawn_at=None,
                research_policy_version=policy_version if research_opt_in else None,
            )
            db.session.add(new_record)
            db.session.commit()
            if not research_opt_in:
                # Ensure any earlier version opt-in does not remain active if declined on new version
                set_research_consent(user.id, opted_in=False, policy_version=policy_version)
        else:
            set_research_consent(user.id, opted_in=research_opt_in, policy_version=policy_version)

        flash("Thank you for reviewing and accepting our privacy terms.", "success")
        return redirect(url_for("dashboard.dashboard_index"))

    return render_template(
        "auth/consent.html",
        policy_version=policy_version,
        retention_period=retention_period,
        contact_email=contact_email,
    )


@privacy_bp.route("/privacy/research-consent", methods=["POST"])
def update_research_consent():
    """
    Allows a logged-in student to opt in to or withdraw from the optional
    anonymized faculty evaluation study at any time from their account area.
    """
    user = get_current_user()
    if not user:
        return redirect(url_for("auth.login"))
    if user.role != "student":
        abort(403)

    validate_csrf()
    action = request.form.get("research_action", "").strip().lower()
    policy_version = current_app.config.get("CURRENT_POLICY_VERSION", CURRENT_POLICY_VERSION)

    if action == "opt_in":
        set_research_consent(user.id, opted_in=True, policy_version=policy_version)
        flash(
            "You have opted in to anonymized faculty review for the evaluation study. You can withdraw at any time.",
            "success",
        )
    elif action == "withdraw":
        set_research_consent(user.id, opted_in=False, policy_version=policy_version)
        flash(
            "You have withdrawn from the evaluation study. Future exports will not include your answers.",
            "info",
        )
    else:
        flash("Invalid research consent option.", "danger")

    return redirect(url_for("dashboard.dashboard_index"))


@privacy_bp.route("/delete-account", methods=["POST"])
@privacy_bp.route("/auth/delete-account", methods=["POST"])
def delete_account():
    """
    Self-service student account & data deletion endpoint.
    Deletes all related records and User row in ONE single database transaction.
    Admins cannot delete their accounts through this endpoint (returns 403).
    """
    user = get_current_user()
    if not user:
        flash("You must be logged in to perform this action.", "danger")
        return redirect(url_for("auth.login"))

    # Placement officers / Admins cannot be deleted this way
    if user.role != "student":
        abort(403)

    validate_csrf()

    confirmation = request.form.get("confirmation", "").strip()
    if confirmation != "DELETE":
        flash("Please type DELETE exactly to confirm account deletion.", "danger")
        return redirect(url_for("dashboard.dashboard_index"))

    reference_file_path = (
        user.student_profile.reference_file_path if user.student_profile else None
    )

    # Perform atomic deletion across all student-related tables in ONE transaction
    try:
        session_ids = [s.id for s in InterviewSession.query.filter_by(user_id=user.id).all()]
        if session_ids:
            answer_ids = [a.id for a in Answer.query.filter(Answer.session_id.in_(session_ids)).all()]
            if answer_ids:
                Score.query.filter(Score.answer_id.in_(answer_ids)).delete(synchronize_session=False)
                AnswerMetrics.query.filter(AnswerMetrics.answer_id.in_(answer_ids)).delete(synchronize_session=False)
            FollowUp.query.filter(FollowUp.session_id.in_(session_ids)).delete(synchronize_session=False)
            Answer.query.filter(Answer.session_id.in_(session_ids)).delete(synchronize_session=False)
            ImprovementPlanItem.query.filter(ImprovementPlanItem.session_id.in_(session_ids)).delete(synchronize_session=False)
            QuestionSelectionLog.query.filter(QuestionSelectionLog.session_id.in_(session_ids)).delete(synchronize_session=False)
            SessionComparison.query.filter(SessionComparison.previous_session_id.in_(session_ids)).update(
                {SessionComparison.previous_session_id: None},
                synchronize_session=False,
            )
            SessionComparison.query.filter(SessionComparison.session_id.in_(session_ids)).delete(synchronize_session=False)
            InterviewSession.query.filter(InterviewSession.id.in_(session_ids)).delete(synchronize_session=False)

        SkillProfile.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        ConsentRecord.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        StudentResume.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        VerificationChallenge.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        Question.query.filter_by(owner_user_id=user.id).delete(synchronize_session=False)
        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    if reference_file_path:
        reference_root = os.path.abspath(
            os.path.join(current_app.instance_path, "student_references")
        )
        reference_path = os.path.abspath(reference_file_path)
        if os.path.commonpath([reference_root, reference_path]) == reference_root:
            try:
                if os.path.isfile(reference_path):
                    os.remove(reference_path)
            except OSError:
                current_app.logger.exception(
                    "Could not remove a deleted student's private reference document."
                )

    # Clear session and render confirmation page
    session.clear()
    return render_template("auth/account_deleted.html")
