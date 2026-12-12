"""
Admin & Placement Officer Blueprint
===================================
Provides administrative functionality for Placement Officers:
  - Cohort analytics overview (rubric averages, weak skills, participation, top/bottom performers)
  - Adaptive vs. Fixed mode comparison
  - Batch management (create, rename, student reassignment)
  - Student directory with search, wildcard escaping, and pagination
  - Student detail page (sessions, skill averages, score trend; no passwords or answer texts)
  - Secure CSV exports (anonymized results export & blind faculty scoring sheet with anti-injection)

Security:
  - All endpoints require @login_required + @role_required("admin").
  - All state-modifying actions require CSRF validation.
  - Student answers and scores cannot be edited or deleted by admins.
"""

import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import smtplib
from datetime import timedelta
from flask import Blueprint, render_template, request, redirect, url_for, flash, Response, abort, current_app, send_file, g
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from sqlalchemy import or_, func
from config import Config
from app.extensions import db
from app.models import (
    User, Batch, InterviewSession, Answer, ConsentRecord, Score, SkillProfile,
    StudentInvitation, PlacementDrive, PlacementApplication, utc_now,
)
from app.services.role_service import load_roles
from app.auth_utils import get_current_user, login_required, role_required, validate_csrf
from app.services.admin_service import (
    get_cohort_summary_metrics,
    get_class_dimension_averages,
    get_common_weak_skills,
    get_participation_distribution,
    get_top_and_bottom_performers,
    get_placement_readiness_metrics,
    get_adaptive_vs_fixed_comparison,
    get_interview_type_breakdown,
    get_cohort_score_trend,
    generate_results_export_rows,
    generate_faculty_export_rows,
    generate_followup_export_rows,
    escape_like_wildcards,
    to_local_time,
    ALL_DIMENSIONS,
)
from app.services.mail_service import send_email
from app.services.student_reference_service import ReferenceDocumentError, save_reference_document

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")
logger = logging.getLogger(__name__)
EMAIL_REGEX = re.compile(r"^[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}$")


@admin_bp.route("/")
@login_required
@role_required("admin")
def admin_index():
    """
    Placement Officer / Admin home dashboard.
    Shows cohort summary metrics, class analytics, weak skills, and mode comparison.
    """
    batch_id_raw = request.args.get("batch_id", "").strip()
    selected_batch_id = None
    if batch_id_raw and batch_id_raw.isdigit():
        selected_batch_id = int(batch_id_raw)

    batches = Batch.query.order_by(Batch.name.asc()).all()

    # 1. Summary Cards
    summary = get_cohort_summary_metrics(selected_batch_id)

    # 2. Class Dimension Averages (Technical accuracy uses technical sessions only)
    dim_averages = get_class_dimension_averages(selected_batch_id)
    bar_labels = [dim.replace("_", " ").title() for dim in ALL_DIMENSIONS]
    bar_values = [dim_averages[dim] for dim in ALL_DIMENSIONS]
    dim_table = [{"dimension": bar_labels[i], "score": bar_values[i]} for i in range(len(ALL_DIMENSIONS))]

    # 3. Common Weak Skills
    weak_skills = get_common_weak_skills(selected_batch_id)
    weak_skills_table = [
        {"dimension": dim.replace("_", " ").title(), "count": weak_skills[dim]}
        for dim in ALL_DIMENSIONS
    ]

    # 4. Participation Distribution (0, 1, 2, 3+)
    participation = get_participation_distribution(selected_batch_id)

    # 5. Top 5 & Bottom 5 Performers
    performers = get_top_and_bottom_performers(selected_batch_id, limit=5)

    # 6. Placement Readiness Index (PRI) & Placement Tiers
    pri_metrics = get_placement_readiness_metrics(selected_batch_id)

    # 7. Adaptive vs Fixed Mode Comparison
    comparison = get_adaptive_vs_fixed_comparison(selected_batch_id)

    # 8. Additional Dashboard Visualizations (Interview Type Breakdown & Score Trend)
    type_breakdown = get_interview_type_breakdown(selected_batch_id)
    score_trend = get_cohort_score_trend(selected_batch_id)

    return render_template(
        "admin/index.html",
        batches=batches,
        selected_batch_id=selected_batch_id,
        summary=summary,
        bar_labels=bar_labels,
        bar_values=bar_values,
        dim_table=dim_table,
        weak_skills_table=weak_skills_table,
        participation=participation,
        top_performers=performers["top"],
        bottom_performers=performers["bottom"],
        pri_metrics=pri_metrics,
        comparison=comparison["modes"],
        allow_mode_choice=comparison["allow_mode_choice"],
        type_breakdown=type_breakdown,
        score_trend=score_trend,
    )


@admin_bp.route("/batches")
@login_required
@role_required("admin")
def batches_list():
    """Lists all batches with student enrollment counts."""
    batches = Batch.query.order_by(Batch.name.asc()).all()
    batch_data = []
    for b in batches:
        student_count = User.query.filter_by(batch_id=b.id, role="student").count()
        created_local = to_local_time(b.created_at)
        batch_data.append({
            "id": b.id,
            "name": b.name,
            "student_count": student_count,
            "created_at": created_local.strftime("%d %b %Y") if created_local else "—",
        })

    # Count unassigned students
    unassigned_count = User.query.filter_by(batch_id=None, role="student").count()

    return render_template(
        "admin/batches.html",
        batches=batch_data,
        unassigned_count=unassigned_count,
    )


@admin_bp.route("/batches/create", methods=["POST"])
@login_required
@role_required("admin")
def batch_create():
    """Creates a new batch with server-side validation."""
    validate_csrf()
    name = request.form.get("name", "").strip()

    if not name:
        flash("Batch name cannot be empty.", "danger")
        return redirect(url_for("admin.batches_list"))

    if len(name) > 100:
        flash("Batch name must be 100 characters or fewer.", "danger")
        return redirect(url_for("admin.batches_list"))

    existing = Batch.query.filter(func.lower(Batch.name) == func.lower(name)).first()
    if existing:
        flash(f"A batch named '{name}' already exists.", "danger")
        return redirect(url_for("admin.batches_list"))

    batch = Batch(name=name)
    db.session.add(batch)
    db.session.commit()

    flash(f"Batch '{name}' created successfully.", "success")
    return redirect(url_for("admin.batches_list"))


@admin_bp.route("/batches/<int:batch_id>/rename", methods=["POST"])
@login_required
@role_required("admin")
def batch_rename(batch_id):
    """Renames an existing batch with server-side validation."""
    validate_csrf()
    batch = db.session.get(Batch, batch_id)
    if not batch:
        flash("Batch not found.", "danger")
        return redirect(url_for("admin.batches_list"))

    new_name = request.form.get("name", "").strip()
    if not new_name:
        flash("New batch name cannot be empty.", "danger")
        return redirect(url_for("admin.batches_list"))

    if len(new_name) > 100:
        flash("Batch name must be 100 characters or fewer.", "danger")
        return redirect(url_for("admin.batches_list"))

    existing = Batch.query.filter(func.lower(Batch.name) == func.lower(new_name), Batch.id != batch_id).first()
    if existing:
        flash(f"Another batch named '{new_name}' already exists.", "danger")
        return redirect(url_for("admin.batches_list"))

    old_name = batch.name
    batch.name = new_name
    db.session.commit()

    flash(f"Batch '{old_name}' renamed to '{new_name}'.", "success")
    return redirect(url_for("admin.batches_list"))


@admin_bp.route("/students/<int:student_id>/batch", methods=["POST"])
@login_required
@role_required("admin")
def student_reassign_batch(student_id):
    """Moves a student to another batch or removes them from a batch."""
    validate_csrf()
    student = db.session.get(User, student_id)
    if not student or student.role != "student":
        flash("Student not found.", "danger")
        return redirect(request.referrer or url_for("admin.students_list"))

    batch_id_raw = request.form.get("batch_id", "").strip()
    if not batch_id_raw or batch_id_raw.lower() in ("none", "unassigned", ""):
        student.batch_id = None
        db.session.commit()
        flash(f"Removed {student.name} from their batch.", "success")
    else:
        try:
            target_batch_id = int(batch_id_raw)
            target_batch = db.session.get(Batch, target_batch_id)
            if not target_batch:
                flash("Selected batch does not exist.", "danger")
                return redirect(request.referrer or url_for("admin.students_list"))
            student.batch_id = target_batch.id
            db.session.commit()
            flash(f"Moved {student.name} to batch '{target_batch.name}'.", "success")
        except ValueError:
            flash("Invalid batch selection.", "danger")

    return redirect(request.referrer or url_for("admin.students_list"))


@admin_bp.route("/students")
@login_required
@role_required("admin")
def students_list():
    """
    Searchable and paginated directory of students.
    Search escapes wildcards ('%' and '_') to prevent arbitrary SQL pattern matches.
    Pagination: 20 students per page.
    """
    search_query = request.args.get("q", "").strip()
    batch_id_raw = request.args.get("batch_id", "").strip()
    page = request.args.get("page", 1, type=int)
    if page < 1:
        page = 1
    per_page = 20

    query = User.query.filter_by(role="student").options(selectinload(User.batch))

    if batch_id_raw and batch_id_raw.isdigit():
        query = query.filter_by(batch_id=int(batch_id_raw))

    if search_query:
        escaped_search = escape_like_wildcards(search_query)
        search_pattern = f"%{escaped_search}%"
        query = query.filter(
            or_(
                User.name.ilike(search_pattern, escape="\\"),
                User.email.ilike(search_pattern, escape="\\"),
            )
        )

    total_students = query.count()
    total_pages = max(1, (total_students + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages

    students = (
        query.order_by(User.name.asc(), User.id.asc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    # Batch-load session counts and averages to prevent N+1 queries
    student_ids = [u.id for u in students]
    sessions_by_user = {}
    if student_ids:
        all_sessions = (
            InterviewSession.query
            .filter(InterviewSession.user_id.in_(student_ids), InterviewSession.ended_at.isnot(None))
            .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
            .all()
        )
        for s in all_sessions:
            sessions_by_user.setdefault(s.user_id, []).append(s)

    student_rows = []
    for u in students:
        u_sessions = sessions_by_user.get(u.id, [])
        finished_count = len(u_sessions)
        scored_sessions = [s for s in u_sessions if s.overall_score is not None]

        if scored_sessions:
            avg_score = round(sum(s.overall_score for s in scored_sessions) / len(scored_sessions), 1)
        else:
            avg_score = None

        last_date = None
        if u_sessions:
            last_dt_local = to_local_time(u_sessions[0].ended_at or u_sessions[0].started_at)
            if last_dt_local:
                last_date = last_dt_local.strftime("%d %b %Y")

        student_rows.append({
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "batch_id": u.batch_id,
            "batch_name": u.batch.name if u.batch else "Unassigned",
            "finished_count": finished_count,
            "avg_score": avg_score,
            "last_interview_date": last_date or "—",
        })

    batches = Batch.query.order_by(Batch.name.asc()).all()

    return render_template(
        "admin/students.html",
        students=student_rows,
        batches=batches,
        search_query=search_query,
        selected_batch_id=int(batch_id_raw) if (batch_id_raw and batch_id_raw.isdigit()) else None,
        page=page,
        total_pages=total_pages,
        total_students=total_students,
    )


@admin_bp.route("/students/invite", methods=["POST"])
@login_required
@role_required("admin")
def invite_student():
    """Create a one-time invitation and deliver it to the student's email."""
    validate_csrf()
    email = request.form.get("email", "").strip().lower()
    batch_id_raw = request.form.get("batch_id", "").strip()

    if not EMAIL_REGEX.fullmatch(email):
        flash("Enter a valid student email address.", "danger")
        return redirect(url_for("admin.students_list"))
    if User.query.filter_by(email=email).first():
        flash("An account with this email already exists.", "danger")
        return redirect(url_for("admin.students_list"))

    batch_id = None
    if batch_id_raw:
        if not batch_id_raw.isdigit() or not db.session.get(Batch, int(batch_id_raw)):
            flash("Select a valid batch.", "danger")
            return redirect(url_for("admin.students_list"))
        batch_id = int(batch_id_raw)

    reference_path = None
    reference_name = None
    try:
        reference_path, reference_name = save_reference_document(
            request.files.get("reference_document")
        )
    except ReferenceDocumentError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("admin.students_list"))

    token = secrets.token_urlsafe(32)
    now = utc_now()
    invitation = StudentInvitation(
        email=email,
        batch_id=batch_id,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        expires_at=now + timedelta(
            hours=int(current_app.config.get("STUDENT_INVITATION_HOURS", 48))
        ),
        created_by_id=get_current_user().id,
        reference_file_path=reference_path,
        reference_file_name=reference_name,
    )

    # Reissuing an invitation invalidates any earlier unused link for this email.
    StudentInvitation.query.filter_by(email=email, used_at=None).update(
        {StudentInvitation.used_at: now},
        synchronize_session=False,
    )
    db.session.add(invitation)

    base_url = current_app.config.get("PUBLIC_BASE_URL") or request.url_root.rstrip("/")
    invite_link = f"{base_url}{url_for('onboarding.complete_invitation', token=token)}"
    try:
        send_email(
            email,
            "Complete your student account registration",
            (
                "Your administrator invited you to create an account for the AI Mock Interview Coach.\n\n"
                f"Complete your registration using this one-time link (expires in "
                f"{int(current_app.config.get('STUDENT_INVITATION_HOURS', 48))} hours):\n"
                f"{invite_link}\n\nIf you did not expect this invitation, you can ignore this email."
            ),
        )
    except (OSError, RuntimeError, smtplib.SMTPException) as exc:
        db.session.rollback()
        if reference_path and os.path.exists(reference_path):
            try:
                os.remove(reference_path)
            except OSError:
                logger.exception("Could not remove reference file after failed invitation delivery.")
        logger.warning("Student invitation email delivery failed: %s", exc)
        flash("The invitation email could not be sent. Check SMTP settings and try again.", "danger")
        return redirect(url_for("admin.students_list"))

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        if reference_path and os.path.exists(reference_path):
            try:
                os.remove(reference_path)
            except OSError:
                logger.exception("Could not remove reference file after failed invitation creation.")
        logger.exception("Could not save an emailed student invitation.")
        flash("The email was sent, but the invitation could not be saved. Create a new invitation.", "danger")
        return redirect(url_for("admin.students_list"))
    flash(f"Invitation sent to {email}.", "success")
    return redirect(url_for("admin.students_list"))


@admin_bp.route("/students/bulk-invite", methods=["POST"])
@login_required
@role_required("admin")
def bulk_invite_students():
    """Bulk invite multiple students via pasted email list or CSV file."""
    validate_csrf()
    batch_id_raw = request.form.get("batch_id", "").strip()
    batch_id = int(batch_id_raw) if batch_id_raw and batch_id_raw.isdigit() else None
    if batch_id and not db.session.get(Batch, batch_id):
        flash("Invalid batch selected.", "danger")
        return redirect(url_for("admin.students_list"))

    raw_content = ""
    csv_file = request.files.get("csv_file")
    if csv_file and getattr(csv_file, "filename", ""):
        try:
            raw_content = csv_file.read().decode("utf-8", errors="ignore")
        except Exception:
            raw_content = ""
    if not raw_content:
        raw_content = request.form.get("emails_text", "") or ""

    general_re = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
    found_emails = list(dict.fromkeys(general_re.findall(raw_content.lower())))

    if not found_emails:
        flash("No valid email addresses found in the uploaded file or text.", "danger")
        return redirect(url_for("admin.students_list"))

    existing_users = {
        u.email.lower()
        for u in User.query.filter(User.email.in_(found_emails)).all()
    }
    to_invite = [e for e in found_emails if e not in existing_users]

    if not to_invite:
        flash(f"All {len(found_emails)} student(s) are already registered in the system.", "info")
        return redirect(url_for("admin.students_list"))

    success_count = 0
    now = utc_now()
    expiry_days = int(current_app.config.get("INVITATION_EXPIRY_DAYS", 7))
    batch_obj = db.session.get(Batch, batch_id) if batch_id else None

    for email in to_invite:
        token = secrets.token_urlsafe(32)
        invitation = StudentInvitation(
            email=email,
            batch_id=batch_id,
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=now + timedelta(hours=int(current_app.config.get("STUDENT_INVITATION_HOURS", 48))),
            created_by_id=get_current_user().id,
        )
        db.session.add(invitation)
        invite_url = url_for("auth.register", token=token, _external=True)
        try:
            send_email(
                to=email,
                subject="Your AI Mock Interview Coach Invitation",
                template="email/invitation.html",
                invite_url=invite_url,
                batch=batch_obj,
                has_reference=False,
            )
            success_count += 1
        except Exception as exc:
            logger.warning("Bulk email invite failed for %s: %s", email, exc)

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        flash("A database error occurred while saving bulk invitations.", "danger")
        return redirect(url_for("admin.students_list"))

    skipped = len(found_emails) - success_count
    flash(
        f"Bulk invitation complete: {success_count} student invitation(s) sent successfully"
        + (f" ({skipped} skipped / already registered)." if skipped > 0 else "."),
        "success" if success_count > 0 else "warning",
    )
    return redirect(url_for("admin.students_list"))


@admin_bp.route("/students/<int:student_id>")
@login_required
@role_required("admin")
def student_detail(student_id):
    """
    Student detail view for Placement Officers.
    Shows interview session history, rubric averages, and score trend.
    Privacy rule: Never exposes password hash or student answer text.
    """
    student = db.session.get(User, student_id)
    if not student or student.role != "student":
        flash("Student not found.", "danger")
        return redirect(url_for("admin.students_list"))

    batches = Batch.query.order_by(Batch.name.asc()).all()

    # Load sessions
    sessions = (
        InterviewSession.query.filter_by(user_id=student.id)
        .order_by(InterviewSession.started_at.desc(), InterviewSession.id.desc())
        .all()
    )

    scored_sessions = [s for s in sessions if s.ended_at is not None and s.overall_score is not None]

    session_rows = []
    for s in sessions:
        local_dt = to_local_time(s.ended_at or s.started_at)
        formatted_date = local_dt.strftime("%d %b %Y, %I:%M %p") if local_dt else "N/A"

        if s.ended_at is not None and s.overall_score is not None:
            status = "Finished"
            score_text = f"{s.overall_score} / 10"
        elif s.ended_at is not None and s.overall_score is None:
            status = "Pending Evaluation"
            score_text = "Not Scored"
        else:
            status = "In Progress"
            score_text = "—"

        session_rows.append({
            "id": s.id,
            "date": formatted_date,
            "type": s.interview_type.capitalize(),
            "mode": s.mode.capitalize(),
            "status": status,
            "score_text": score_text,
        })

    # Skill profile averages
    profiles = SkillProfile.query.filter_by(user_id=student.id).all()
    profile_map = {p.dimension.lower(): p.running_avg for p in profiles if p.count > 0}

    # Fallback to computing from Score if profiles not populated
    if not profile_map and scored_sessions:
        s_ids = [s.id for s in scored_sessions]
        scores = Score.query.join(Answer).filter(Answer.session_id.in_(s_ids)).all()
        for dim in ALL_DIMENSIONS:
            vals = [getattr(sc, dim) for sc in scores if getattr(sc, dim, None) is not None]
            if vals:
                profile_map[dim] = round(sum(vals) / len(vals), 1)

    skill_rows = [
        {"dimension": dim.replace("_", " ").title(), "score": profile_map.get(dim, 0.0)}
        for dim in ALL_DIMENSIONS
    ]

    # Chronological score trend (latest 50)
    chronological_scored = list(reversed(scored_sessions))[-50:]
    score_trend = []
    for s in chronological_scored:
        dt_local = to_local_time(s.ended_at or s.started_at)
        score_trend.append({
            "session_id": s.id,
            "date": dt_local.strftime("%d %b") if dt_local else "N/A",
            "score": s.overall_score,
            "mode": s.mode.capitalize(),
            "type": s.interview_type.capitalize(),
        })

    return render_template(
        "admin/student_detail.html",
        student=student,
        batches=batches,
        sessions=session_rows,
        skills=skill_rows,
        score_trend=score_trend,
        has_score_trend=(len(score_trend) >= 2),
    )


@admin_bp.route("/students/<int:student_id>/reference")
@login_required
@role_required("admin")
def student_reference(student_id):
    """Serve a student's private reference document to administrators only."""
    student = db.session.get(User, student_id)
    profile = student.student_profile if student and student.role == "student" else None
    if not profile or not profile.reference_file_path or not os.path.isfile(profile.reference_file_path):
        abort(404)

    reference_root = os.path.abspath(os.path.join(current_app.instance_path, "student_references"))
    reference_path = os.path.abspath(profile.reference_file_path)
    if os.path.commonpath([reference_root, reference_path]) != reference_root:
        abort(404)
    as_attachment = request.args.get("view") != "1"
    return send_file(
        reference_path,
        as_attachment=as_attachment,
        download_name=profile.reference_file_name or "student-reference",
    )


def _build_csv_response(header, rows, filename):
    """Serializes header + rows to UTF-8 BOM CSV attachment."""
    output = io.StringIO()
    output.write("\ufeff")  # UTF-8 BOM for Excel
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(header)
    for r in rows:
        writer.writerow(r)
    response = Response(output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _parse_blind_export_params():
    """Parses batch_id, capped sample_size, seed, and balanced flag from request args."""
    default_size = int(current_app.config.get("FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE", Config.FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE))
    max_size = int(current_app.config.get("FACULTY_EXPORT_MAX_SAMPLE_SIZE", Config.FACULTY_EXPORT_MAX_SAMPLE_SIZE))
    default_seed = int(current_app.config.get("FACULTY_EXPORT_DEFAULT_SEED", Config.FACULTY_EXPORT_DEFAULT_SEED))

    batch_id_raw = request.args.get("batch_id", "").strip()
    batch_id = int(batch_id_raw) if (batch_id_raw and batch_id_raw.isdigit()) else None

    sample_size_raw = request.args.get("sample_size", str(default_size)).strip()
    try:
        sample_size = int(sample_size_raw)
    except ValueError:
        sample_size = default_size
    sample_size = min(max(sample_size, 1), max_size)

    seed_raw = request.args.get("seed", str(default_seed)).strip()
    try:
        seed = int(seed_raw)
    except ValueError:
        seed = default_seed

    balanced = request.args.get("balanced", "1").strip().lower() not in ("0", "false", "no")
    return batch_id, sample_size, seed, balanced


@admin_bp.route("/export")
@login_required
@role_required("admin")
def export_landing():
    """CSV exports landing page with privacy and consent notices."""
    batches = Batch.query.order_by(Batch.name.asc()).all()
    opted_in_count = (
        db.session.query(func.count(func.distinct(ConsentRecord.user_id)))
        .join(User, User.id == ConsentRecord.user_id)
        .filter(User.role == "student", ConsentRecord.research_opt_in.is_(True))
        .scalar()
        or 0
    )
    total_students = User.query.filter_by(role="student").count()
    default_sample_size = int(current_app.config.get("FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE", Config.FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE))
    max_sample_size = int(current_app.config.get("FACULTY_EXPORT_MAX_SAMPLE_SIZE", Config.FACULTY_EXPORT_MAX_SAMPLE_SIZE))
    default_seed = int(current_app.config.get("FACULTY_EXPORT_DEFAULT_SEED", Config.FACULTY_EXPORT_DEFAULT_SEED))
    return render_template(
        "admin/export.html",
        batches=batches,
        opted_in_count=opted_in_count,
        total_students=total_students,
        default_sample_size=default_sample_size,
        max_sample_size=max_sample_size,
        default_seed=default_seed,
    )


@admin_bp.route("/export/results")
@login_required
@role_required("admin")
def export_results():
    """
    Downloads anonymized results CSV (UTF-8 with BOM).
    Never includes student names or emails.
    Protected against formula injection.
    """
    batch_id_raw = request.args.get("batch_id", "").strip()
    batch_id = int(batch_id_raw) if (batch_id_raw and batch_id_raw.isdigit()) else None

    header, rows = generate_results_export_rows(batch_id=batch_id)
    filename = "results_batch.csv" if batch_id else "results_all.csv"
    return _build_csv_response(header, rows, filename)


@admin_bp.route("/export/faculty")
@login_required
@role_required("admin")
def export_faculty():
    """
    Downloads blind faculty scoring sheet CSV (UTF-8 with BOM) for opted-in students only.
    Zero AI scores, delivery/camera metrics, student names, emails, or DB user IDs.
    """
    batch_id, sample_size, seed, balanced = _parse_blind_export_params()
    header, rows = generate_faculty_export_rows(
        batch_id=batch_id,
        sample_size=sample_size,
        seed=seed,
        balanced=balanced,
    )
    return _build_csv_response(header, rows, f"faculty_scoring_sheet_n{len(rows)}.csv")


@admin_bp.route("/export/followups")
@login_required
@role_required("admin")
def export_followups():
    """
    Downloads blind follow-up relevance scoring sheet CSV (UTF-8 with BOM)
    for opted-in students only (1-5 relevance rating column).
    """
    batch_id, sample_size, seed, balanced = _parse_blind_export_params()
    header, rows = generate_followup_export_rows(
        batch_id=batch_id,
        sample_size=sample_size,
        seed=seed,
        balanced=balanced,
    )
    return _build_csv_response(header, rows, f"faculty_followup_relevance_n{len(rows)}.csv")


# ============================================================================
# Placement Drive Management
# ============================================================================

VALID_DRIVE_STATUSES = {"upcoming", "open", "closed", "completed"}
VALID_APPLICATION_STATUSES = {"applied", "shortlisted", "interview_round", "selected", "rejected"}


def _parse_optional_datetime(raw_str):
    val = (raw_str or "").strip()
    if not val:
        return None
    from datetime import datetime
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(val, fmt)
        except ValueError:
            continue
    return None


@admin_bp.route("/drives", methods=["GET"])
@login_required
@role_required("admin")
def placement_drives_list():
    """Admin Placement Drives management page."""
    drives = (
        PlacementDrive.query
        .options(selectinload(PlacementDrive.allowed_batch), selectinload(PlacementDrive.applications))
        .order_by(PlacementDrive.created_at.desc())
        .all()
    )
    batches = Batch.query.order_by(Batch.name.asc()).all()
    roles = load_roles()
    return render_template("admin/drives.html", drives=drives, batches=batches, roles=roles)


@admin_bp.route("/drives/create", methods=["POST"])
@login_required
@role_required("admin")
def placement_drive_create():
    """Creates a new campus placement drive."""
    validate_csrf()
    company_name = (request.form.get("company_name") or "").strip()
    job_role = (request.form.get("job_role") or "").strip()
    package_ctc = (request.form.get("package_ctc") or "").strip() or None
    location = (request.form.get("location") or "").strip() or None
    description = (request.form.get("description") or "").strip() or None
    target_role_slug = (request.form.get("target_role_slug") or "").strip() or None
    status = (request.form.get("status") or "open").strip().lower()
    if status not in VALID_DRIVE_STATUSES:
        status = "open"

    try:
        min_pri = float(request.form.get("min_pri_score") or 0.0)
        min_pri = max(0.0, min(10.0, min_pri))
    except ValueError:
        min_pri = 0.0

    try:
        total_rounds = int(request.form.get("total_rounds") or 1)
        total_rounds = max(1, min(10, total_rounds))
    except ValueError:
        total_rounds = 1

    round_names = [r.strip() for r in request.form.getlist("round_names[]") if r.strip()]
    if round_names:
        rounds_detail = ", ".join(f"Round {idx + 1}: {name}" for idx, name in enumerate(round_names))
    else:
        rounds_detail = (request.form.get("rounds_detail") or "").strip() or None

    raw_payload = (request.form.get("custom_questions_payload") or "").strip()
    custom_questions = []
    if raw_payload:
        import json as _json
        try:
            parsed_q = _json.loads(raw_payload)
            if isinstance(parsed_q, list):
                custom_questions = parsed_q
        except (ValueError, TypeError):
            custom_questions = []
    else:
        raw_custom_q = request.form.get("custom_questions") or ""
        custom_questions = [line.strip() for line in raw_custom_q.splitlines() if line.strip()]

    batch_id_raw = (request.form.get("allowed_batch_id") or "").strip()
    allowed_batch_id = int(batch_id_raw) if batch_id_raw.isdigit() else None

    drive_date = _parse_optional_datetime(request.form.get("drive_date"))
    deadline = _parse_optional_datetime(request.form.get("application_deadline"))

    if not company_name or not job_role:
        flash("Company name and job role are required.", "danger")
        return redirect(url_for("admin.placement_drives_list"))

    drive = PlacementDrive(
        company_name=company_name[:120],
        job_role=job_role[:120],
        package_ctc=package_ctc[:64] if package_ctc else None,
        location=location[:120] if location else None,
        description=description,
        target_role_slug=target_role_slug,
        min_pri_score=min_pri,
        total_rounds=total_rounds,
        rounds_detail=rounds_detail,
        allowed_batch_id=allowed_batch_id,
        drive_date=drive_date,
        application_deadline=deadline,
        status=status,
        created_by_id=g.current_user.id,
    )
    drive.set_custom_questions(custom_questions)
    db.session.add(drive)
    db.session.commit()
    flash(f"Placement drive '{company_name} — {job_role}' created.", "success")
    return redirect(url_for("admin.placement_drives_list"))


@admin_bp.route("/drives/<int:drive_id>", methods=["GET"])
@login_required
@role_required("admin")
def placement_drive_detail(drive_id):
    """View applicants and manage shortlisting for a specific placement drive."""
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    applications = (
        PlacementApplication.query
        .filter_by(drive_id=drive_id)
        .options(selectinload(PlacementApplication.student).selectinload(User.batch))
        .order_by(PlacementApplication.pri_snapshot.desc().nullslast(), PlacementApplication.applied_at.asc())
        .all()
    )
    return render_template(
        "admin/drive_detail.html",
        drive=drive,
        applications=applications,
        valid_statuses=["applied", "shortlisted", "interview_round", "selected", "rejected"],
        valid_drive_statuses=["upcoming", "open", "closed", "completed"],
    )


@admin_bp.route("/drives/<int:drive_id>/status", methods=["POST"])
@login_required
@role_required("admin")
def placement_drive_update_status(drive_id):
    """Updates a placement drive's status."""
    validate_csrf()
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    new_status = (request.form.get("status") or "").strip().lower()
    if new_status not in VALID_DRIVE_STATUSES:
        flash("Invalid drive status.", "danger")
    else:
        drive.status = new_status
        db.session.commit()
        flash(f"Drive status updated to {new_status.title()}.", "success")

    next_url = request.form.get("next") or url_for("admin.placement_drive_detail", drive_id=drive_id)
    return redirect(next_url)


@admin_bp.route("/drives/<int:drive_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def placement_drive_delete(drive_id):
    """Deletes a placement drive and all associated applications/uploads."""
    validate_csrf()
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    title = f"{drive.company_name} — {drive.job_role}"
    db.session.delete(drive)
    db.session.commit()

    upload_dir = os.path.join(current_app.instance_path, "drive_uploads", f"drive_{drive_id}")
    if os.path.isdir(upload_dir):
        import shutil
        shutil.rmtree(upload_dir, ignore_errors=True)

    flash(f"Placement drive '{title}' deleted.", "success")
    return redirect(url_for("admin.placement_drives_list"))


@admin_bp.route("/drives/<int:drive_id>/applications/<int:app_id>/status", methods=["POST"])
@login_required
@role_required("admin")
def placement_application_update_status(drive_id, app_id):
    """Updates an applicant's shortlisting/selection status."""
    validate_csrf()
    application = PlacementApplication.query.filter_by(id=app_id, drive_id=drive_id).first()
    if not application:
        abort(404, description="Application not found.")

    new_status = (request.form.get("status") or "").strip().lower()
    current_round = (request.form.get("current_round") or "").strip()[:64] or None
    if new_status not in VALID_APPLICATION_STATUSES:
        flash("Invalid application status.", "danger")
    else:
        application.status = new_status
        if "current_round" in request.form:
            application.current_round = current_round
        db.session.commit()
        flash(f"Updated applicant status to {new_status.replace('_', ' ').title()}.", "success")

    return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))


def _parse_xlsx_rows(file_bytes):
    """Lightweight pure-Python .xlsx sheet1 parser using zipfile + ElementTree."""
    import zipfile
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        shared_strings = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"s": root.tag.split("}")[0].strip("{")} if "}" in root.tag else {}
            si_tag = f"{{{ns['s']}}}si" if ns else "si"
            t_tag = f"{{{ns['s']}}}t" if ns else "t"
            for si in root.findall(si_tag):
                parts = [t.text or "" for t in si.iter(t_tag)]
                shared_strings.append("".join(parts))

        sheet_name = next((n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")), None)
        if not sheet_name:
            return []

        sroot = ET.fromstring(zf.read(sheet_name))
        sns = sroot.tag.split("}")[0].strip("{") if "}" in sroot.tag else ""
        row_tag = f"{{{sns}}}row" if sns else "row"
        c_tag = f"{{{sns}}}c" if sns else "c"
        v_tag = f"{{{sns}}}v" if sns else "v"
        is_tag = f"{{{sns}}}is" if sns else "is"
        t_tag = f"{{{sns}}}t" if sns else "t"

        def _col_idx(ref):
            letters = "".join(ch for ch in (ref or "") if ch.isalpha()).upper()
            idx = 0
            for ch in letters:
                idx = idx * 26 + (ord(ch) - ord("A") + 1)
            return max(0, idx - 1)

        rows = []
        for row_el in sroot.findall(f".//{row_tag}"):
            row_vals = {}
            max_c = -1
            for c_el in row_el.findall(c_tag):
                c_idx = _col_idx(c_el.get("r"))
                max_c = max(max_c, c_idx)
                c_type = c_el.get("t")
                val = ""
                if c_type == "inlineStr":
                    is_el = c_el.find(is_tag)
                    if is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(t_tag))
                else:
                    v_el = c_el.find(v_tag)
                    if v_el is not None and v_el.text is not None:
                        if c_type == "s":
                            s_i = int(v_el.text)
                            val = shared_strings[s_i] if 0 <= s_i < len(shared_strings) else ""
                        else:
                            val = v_el.text
                row_vals[c_idx] = val.strip()
            if max_c >= 0:
                rows.append([row_vals.get(i, "") for i in range(max_c + 1)])
        return rows


def _normalize_bulk_app_status(raw_status):
    s = (raw_status or "").strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "applied": "applied",
        "shortlist": "shortlisted",
        "shortlisted": "shortlisted",
        "next_round": "interview_round",
        "next": "interview_round",
        "interview": "interview_round",
        "interview_round": "interview_round",
        "round_2": "interview_round",
        "round_3": "interview_round",
        "selected": "selected",
        "select": "selected",
        "hired": "selected",
        "offer": "selected",
        "offered": "selected",
        "rejected": "rejected",
        "reject": "rejected",
        "not_selected": "rejected",
    }
    return mapping.get(s)


@admin_bp.route("/drives/<int:drive_id>/bulk-status", methods=["POST"])
@login_required
@role_required("admin")
def placement_drive_bulk_status(drive_id):
    """Uploads an Excel (.xlsx) or CSV sheet to bulk-update applicant statuses."""
    validate_csrf()
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    upload = request.files.get("status_file")
    if not upload or not upload.filename:
        flash("Please choose an .xlsx or .csv file to upload.", "danger")
        return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))

    fname = upload.filename.lower()
    raw_bytes = upload.read()
    try:
        if fname.endswith(".xlsx"):
            rows = _parse_xlsx_rows(raw_bytes)
        elif fname.endswith(".csv"):
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            rows = [list(r) for r in csv.reader(io.StringIO(text))]
        else:
            flash("Unsupported file type. Please upload an .xlsx or .csv file.", "danger")
            return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))
    except Exception as exc:
        logger.warning("Failed parsing bulk status sheet for drive %s: %s", drive_id, exc)
        flash("Could not read the uploaded spreadsheet. Please check its format.", "danger")
        return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))

    if len(rows) < 2:
        flash("Spreadsheet must include a header row and at least one student row.", "warning")
        return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))

    headers = [str(h).strip().lower() for h in rows[0]]
    email_idx = next((i for i, h in enumerate(headers) if "email" in h), None)
    status_idx = next((i for i, h in enumerate(headers) if h in ("status", "stage", "result", "state") or "status" in h), None)
    round_idx = next((i for i, h in enumerate(headers) if "round" in h), None)

    if email_idx is None or status_idx is None:
        flash("Spreadsheet must contain 'Email' and 'Status' columns.", "danger")
        return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))

    apps = (
        PlacementApplication.query
        .filter_by(drive_id=drive_id)
        .options(selectinload(PlacementApplication.student))
        .all()
    )
    by_email = {(a.student.email or "").strip().lower(): a for a in apps if a.student}

    updated = 0
    skipped = 0
    for row in rows[1:]:
        if not row or email_idx >= len(row) or status_idx >= len(row):
            continue
        email = str(row[email_idx]).strip().lower()
        norm_status = _normalize_bulk_app_status(row[status_idx])
        if not email or not norm_status or email not in by_email:
            skipped += 1
            continue
        app_row = by_email[email]
        app_row.status = norm_status
        if round_idx is not None and round_idx < len(row) and str(row[round_idx]).strip():
            app_row.current_round = str(row[round_idx]).strip()[:64]
        updated += 1

    db.session.commit()
    flash(f"Bulk update complete: {updated} applicant(s) updated, {skipped} row(s) skipped/unmatched.", "success" if updated else "warning")
    return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))


@admin_bp.route("/drives/<int:drive_id>/notify", methods=["POST"])
@login_required
@role_required("admin")
def placement_drive_notify(drive_id):
    """Sends email notification to all students eligible for this placement drive."""
    validate_csrf()
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    pri_data = get_placement_readiness_metrics(drive.allowed_batch_id)
    pri_by_uid = {s["student_id"]: float(s.get("pri") or 0.0) for s in pri_data.get("students", [])}

    q = User.query.filter_by(role="student")
    if drive.allowed_batch_id:
        q = q.filter_by(batch_id=drive.allowed_batch_id)
    students = q.all()

    min_pri = float(drive.min_pri_score or 0.0)
    eligible = [u for u in students if pri_by_uid.get(u.id, 0.0) >= min_pri]

    if not eligible:
        flash("No eligible students found matching this drive's batch and PRI cutoff.", "warning")
        return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))

    drives_url = url_for("dashboard.placement_drives", _external=True)
    rounds_line = f"{drive.total_rounds} round(s)" + (f" ({drive.rounds_detail})" if drive.rounds_detail else "")
    sent = 0
    failed = 0
    for st in eligible:
        body = (
            f"Hi {st.name},\n\n"
            f"You are eligible for an upcoming Campus Placement Drive:\n"
            f"- Company: {drive.company_name}\n"
            f"- Role: {drive.job_role}\n"
            f"- Package / CTC: {drive.package_ctc or 'As per company norms'}\n"
            f"- Location: {drive.location or 'TBD'}\n"
            f"- Rounds: {rounds_line}\n"
            f"- Minimum PRI Cutoff: {min_pri:.1f} / 10 (Your PRI: {pri_by_uid.get(st.id, 0.0):.1f} / 10)\n\n"
            f"Log in to view details and apply: {drives_url}\n"
        )
        try:
            send_email(
                recipient=st.email,
                subject=f"Placement Drive Eligible: {drive.company_name} — {drive.job_role}",
                body=body,
            )
            sent += 1
        except Exception as mail_exc:
            logger.warning("Failed sending drive notification to %s: %s", st.email, mail_exc)
            failed += 1

    if sent > 0:
        flash(f"Sent email notifications to {sent} eligible student(s)" + (f" ({failed} failed)." if failed else "."), "success")
    else:
        flash(f"Could not send emails ({failed} failed). Check MAIL_SERVER settings in .env.", "danger")
    return redirect(url_for("admin.placement_drive_detail", drive_id=drive_id))


@admin_bp.route("/drives/<int:drive_id>/export", methods=["GET"])
@login_required
@role_required("admin")
def placement_drive_export(drive_id):
    """Exports drive applicants & PRI snapshots as a CSV."""
    from app.services.admin_service import sanitize_csv_cell
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    applications = (
        PlacementApplication.query
        .filter_by(drive_id=drive_id)
        .options(selectinload(PlacementApplication.student).selectinload(User.batch))
        .order_by(PlacementApplication.pri_snapshot.desc().nullslast())
        .all()
    )
    custom_qs = drive.get_custom_questions()
    custom_labels = [q["label"] for q in custom_qs]
    header = ["Student Name", "Email", "Batch", "PRI Snapshot", "Status", "Current Round", "Applied At"] + custom_labels
    rows = []
    for app_row in applications:
        st = app_row.student
        ans_map = app_row.get_custom_answers()
        custom_cells = []
        for lbl in custom_labels:
            raw_a = str(ans_map.get(lbl, "") or "")
            if raw_a.startswith("FILE:") and "|" in raw_a:
                raw_a = raw_a.split("|", 1)[1]
            custom_cells.append(sanitize_csv_cell(raw_a))
        rows.append([
            sanitize_csv_cell(st.name if st else ""),
            sanitize_csv_cell(st.email if st else ""),
            sanitize_csv_cell(st.batch.name if st and st.batch else "Unassigned"),
            sanitize_csv_cell(app_row.pri_snapshot if app_row.pri_snapshot is not None else "N/A"),
            sanitize_csv_cell(app_row.status),
            sanitize_csv_cell(app_row.current_round or ""),
            sanitize_csv_cell(app_row.applied_at.strftime("%Y-%m-%d %H:%M") if app_row.applied_at else ""),
        ] + custom_cells)
    safe_company = re.sub(r"[^A-Za-z0-9_-]+", "_", drive.company_name).strip("_") or "drive"
    return _build_csv_response(header, rows, f"{safe_company}_applicants.csv")


def _build_drive_export_table(drive):
    """Builds (header, rows, applications) for drive applicant exports."""
    from app.services.admin_service import sanitize_csv_cell
    applications = (
        PlacementApplication.query
        .filter_by(drive_id=drive.id)
        .options(selectinload(PlacementApplication.student).selectinload(User.batch))
        .order_by(PlacementApplication.pri_snapshot.desc().nullslast())
        .all()
    )
    custom_qs = drive.get_custom_questions()
    custom_labels = [q["label"] for q in custom_qs]
    header = ["Student Name", "Email", "Batch", "PRI Snapshot", "Status", "Current Round", "Applied At"] + custom_labels
    rows = []
    for app_row in applications:
        st = app_row.student
        ans_map = app_row.get_custom_answers()
        custom_cells = []
        for lbl in custom_labels:
            raw_a = str(ans_map.get(lbl, "") or "")
            if raw_a.startswith("FILE:") and "|" in raw_a:
                raw_a = raw_a.split("|", 1)[1]
            custom_cells.append(sanitize_csv_cell(raw_a))
        rows.append([
            sanitize_csv_cell(st.name if st else ""),
            sanitize_csv_cell(st.email if st else ""),
            sanitize_csv_cell(st.batch.name if st and st.batch else "Unassigned"),
            sanitize_csv_cell(app_row.pri_snapshot if app_row.pri_snapshot is not None else "N/A"),
            sanitize_csv_cell(app_row.status),
            sanitize_csv_cell(app_row.current_round or ""),
            sanitize_csv_cell(app_row.applied_at.strftime("%Y-%m-%d %H:%M") if app_row.applied_at else ""),
        ] + custom_cells)
    return header, rows, applications


@admin_bp.route("/drives/<int:drive_id>/export-xlsx", methods=["GET"])
@login_required
@role_required("admin")
def placement_drive_export_xlsx(drive_id):
    """Exports drive applicants and all custom question answers as a native .xlsx Excel file."""
    import zipfile
    from xml.sax.saxutils import escape as xml_escape

    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    header, rows, _ = _build_drive_export_table(drive)
    all_rows = [header] + rows

    def _col_letter(idx):
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    sheet_rows_xml = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells_xml = []
        for c_idx, val in enumerate(row):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                txt = xml_escape(str(val if val is not None else ""))
                cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{txt}</t></is></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        '</worksheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Applicants" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    buf.seek(0)

    safe_company = re.sub(r"[^A-Za-z0-9_-]+", "_", drive.company_name).strip("_") or "drive"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_company}_applicants.xlsx"'},
    )


@admin_bp.route("/drives/<int:drive_id>/export-zip", methods=["GET"])
@login_required
@role_required("admin")
def placement_drive_export_zip(drive_id):
    """Downloads a ZIP bundle containing applicants_summary.csv and all uploaded student resumes/files."""
    import zipfile

    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        abort(404, description="Placement drive not found.")

    header, rows, applications = _build_drive_export_table(drive)
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(header)
    writer.writerows(rows)

    base_dir = os.path.abspath(os.path.join(current_app.instance_path, "drive_uploads"))
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("applicants_summary.csv", "\ufeff" + csv_buf.getvalue())
        for app_row in applications:
            st = app_row.student
            st_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", (st.name if st else f"student_{app_row.student_id}")).strip("_")
            for q_lbl, ans_val in app_row.get_custom_answers().items():
                ans_str = str(ans_val or "")
                if ans_str.startswith("FILE:") and "|" in ans_str:
                    rel_path, orig_name = ans_str[5:].split("|", 1)
                    full_path = os.path.abspath(os.path.join(base_dir, rel_path))
                    if full_path.startswith(base_dir + os.sep) and os.path.isfile(full_path):
                        arc_name = f"resumes/{st_slug}_{app_row.student_id}_{orig_name}"
                        zf.write(full_path, arcname=arc_name)
    zip_buf.seek(0)

    safe_company = re.sub(r"[^A-Za-z0-9_-]+", "_", drive.company_name).strip("_") or "drive"
    return Response(
        zip_buf.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_company}_resumes_and_data.zip"'},
    )


@admin_bp.route("/drives/<int:drive_id>/applications/<int:app_id>/file", methods=["GET"])
@login_required
@role_required("admin")
def placement_application_download_file(drive_id, app_id):
    """Downloads an uploaded file from a student's custom placement application answer."""
    application = PlacementApplication.query.filter_by(id=app_id, drive_id=drive_id).first()
    if not application:
        abort(404, description="Application not found.")

    q_label = request.args.get("q", "")
    ans_val = str(application.get_custom_answers().get(q_label) or "")
    if not ans_val.startswith("FILE:") or "|" not in ans_val:
        abort(404, description="File not found.")

    rel_path, orig_name = ans_val[5:].split("|", 1)
    base_dir = os.path.abspath(os.path.join(current_app.instance_path, "drive_uploads"))
    full_path = os.path.abspath(os.path.join(base_dir, rel_path))
    if not full_path.startswith(base_dir + os.sep) or not os.path.isfile(full_path):
        abort(404, description="Uploaded file missing on disk.")

    inline_view = request.args.get("inline") == "1"
    return send_file(
        full_path,
        as_attachment=not inline_view,
        download_name=orig_name or "attachment",
    )


# =========================================================================
# Admin Question Bank Management (Phase 4)
# =========================================================================

_VALID_Q_TYPES = ("HR", "technical", "behavioral", "coding")
_VALID_Q_DIFFICULTIES = ("easy", "medium", "hard")
_VALID_Q_DIMENSIONS = ("relevance", "clarity", "completeness", "technical_accuracy", "communication")


def _validate_question_form(form_data, roles):
    text = (form_data.get("text") or "").strip()
    q_type = (form_data.get("type") or "").strip()
    difficulty = (form_data.get("difficulty") or "").strip().lower()
    dimension_tag = (form_data.get("dimension_tag") or "").strip()
    role_slug = (form_data.get("role_slug") or "").strip() or None
    ideal_points = (form_data.get("ideal_points") or "").strip() or None
    ideal_points_reviewed = form_data.get("ideal_points_reviewed") == "1"

    if not text or len(text) < 5:
        return None, "Question text must be at least 5 characters."
    if q_type not in _VALID_Q_TYPES:
        return None, f"Invalid question type '{q_type}'."
    if difficulty not in _VALID_Q_DIFFICULTIES:
        return None, f"Invalid difficulty '{difficulty}'."
    if dimension_tag not in _VALID_Q_DIMENSIONS:
        return None, f"Invalid dimension tag '{dimension_tag}'."
    valid_role_slugs = {r["slug"] for r in roles}
    if role_slug is not None and role_slug not in valid_role_slugs:
        return None, f"Unknown role slug '{role_slug}'."

    return {
        "text": text,
        "type": q_type,
        "difficulty": difficulty,
        "dimension_tag": dimension_tag,
        "role_slug": role_slug,
        "ideal_points": ideal_points,
        "ideal_points_reviewed": ideal_points_reviewed,
    }, None


@admin_bp.route("/questions", methods=["GET"])
@login_required
@role_required("admin")
def questions_list():
    if not current_app.config.get("ADMIN_QUESTION_MANAGEMENT_ENABLED", True):
        abort(404)
    from app.models import Question, QuestionAuditLog

    search_q = (request.args.get("q") or "").strip()
    filter_role = (request.args.get("role_slug") or "").strip()
    filter_type = (request.args.get("type") or "").strip()
    filter_difficulty = (request.args.get("difficulty") or "").strip()
    filter_status = (request.args.get("status") or "all").strip().lower()
    page = max(1, request.args.get("page", 1, type=int) or 1)

    query = Question.query.filter(Question.owner_user_id.is_(None))
    if search_q:
        escaped = search_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(Question.text.ilike(f"%{escaped}%", escape="\\"))
    if filter_role == "__generic__":
        query = query.filter(Question.role_slug.is_(None))
    elif filter_role:
        query = query.filter(Question.role_slug == filter_role)
    if filter_type in _VALID_Q_TYPES:
        query = query.filter(Question.type == filter_type)
    if filter_difficulty in _VALID_Q_DIFFICULTIES:
        query = query.filter(Question.difficulty == filter_difficulty)
    if filter_status == "enabled":
        query = query.filter(Question.is_enabled.is_(True))
    elif filter_status == "disabled":
        query = query.filter(Question.is_enabled.is_(False))

    pagination = query.order_by(Question.id.desc()).paginate(page=page, per_page=25, error_out=False)
    recent_logs = QuestionAuditLog.query.order_by(QuestionAuditLog.created_at.desc()).limit(15).all()
    roles = load_roles()
    return render_template(
        "admin/questions.html",
        pagination=pagination,
        roles=roles,
        valid_types=_VALID_Q_TYPES,
        valid_difficulties=_VALID_Q_DIFFICULTIES,
        search_q=search_q,
        filter_role=filter_role,
        filter_type=filter_type,
        filter_difficulty=filter_difficulty,
        filter_status=filter_status,
        recent_logs=recent_logs,
    )


@admin_bp.route("/questions/new", methods=["GET", "POST"])
@login_required
@role_required("admin")
def question_create():
    if not current_app.config.get("ADMIN_QUESTION_MANAGEMENT_ENABLED", True):
        abort(404)
    from app.models import Question, QuestionAuditLog, utc_now

    roles = load_roles()
    if request.method == "POST":
        validate_csrf()
        cleaned, err = _validate_question_form(request.form, roles)
        if err:
            flash(err, "danger")
            return render_template(
                "admin/question_form.html",
                question=None,
                roles=roles,
                valid_types=_VALID_Q_TYPES,
                valid_difficulties=_VALID_Q_DIFFICULTIES,
                valid_dimensions=_VALID_Q_DIMENSIONS,
                form_data=request.form,
            ), 400

        q = Question(
            text=cleaned["text"],
            type=cleaned["type"],
            difficulty=cleaned["difficulty"],
            dimension_tag=cleaned["dimension_tag"],
            role_slug=cleaned["role_slug"],
            ideal_points=cleaned["ideal_points"],
            ideal_points_reviewed=cleaned["ideal_points_reviewed"],
            source="bank",
            is_enabled=True,
            updated_by_id=g.current_user.id,
            updated_at=utc_now(),
        )
        db.session.add(q)
        db.session.flush()
        db.session.add(QuestionAuditLog(
            question_id=q.id,
            admin_user_id=g.current_user.id,
            action="create",
            changes_json=json.dumps({"type": q.type, "difficulty": q.difficulty, "role_slug": q.role_slug}),
        ))
        db.session.commit()
        flash(f"Question #{q.id} created.", "success")
        return redirect(url_for("admin.questions_list"))

    return render_template(
        "admin/question_form.html",
        question=None,
        roles=roles,
        valid_types=_VALID_Q_TYPES,
        valid_difficulties=_VALID_Q_DIFFICULTIES,
        valid_dimensions=_VALID_Q_DIMENSIONS,
        form_data={},
    )


@admin_bp.route("/questions/<int:question_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def question_edit(question_id):
    if not current_app.config.get("ADMIN_QUESTION_MANAGEMENT_ENABLED", True):
        abort(404)
    from app.models import Question, QuestionAuditLog, utc_now

    q = db.session.get(Question, question_id)
    if not q or q.owner_user_id is not None:
        abort(404)

    roles = load_roles()
    if request.method == "POST":
        validate_csrf()
        cleaned, err = _validate_question_form(request.form, roles)
        if err:
            flash(err, "danger")
            return render_template(
                "admin/question_form.html",
                question=q,
                roles=roles,
                valid_types=_VALID_Q_TYPES,
                valid_difficulties=_VALID_Q_DIFFICULTIES,
                valid_dimensions=_VALID_Q_DIMENSIONS,
                form_data=request.form,
            ), 400

        diffs = {}
        for field in ("text", "type", "difficulty", "dimension_tag", "role_slug", "ideal_points", "ideal_points_reviewed"):
            old_val = getattr(q, field)
            new_val = cleaned[field]
            if old_val != new_val:
                diffs[field] = {"old": old_val, "new": new_val}
                setattr(q, field, new_val)

        q.updated_by_id = g.current_user.id
        q.updated_at = utc_now()
        db.session.add(QuestionAuditLog(
            question_id=q.id,
            admin_user_id=g.current_user.id,
            action="edit",
            changes_json=json.dumps(diffs, default=str)[:1000],
        ))
        db.session.commit()
        flash(f"Question #{q.id} updated.", "success")
        return redirect(url_for("admin.questions_list"))

    return render_template(
        "admin/question_form.html",
        question=q,
        roles=roles,
        valid_types=_VALID_Q_TYPES,
        valid_difficulties=_VALID_Q_DIFFICULTIES,
        valid_dimensions=_VALID_Q_DIMENSIONS,
        form_data={},
    )


@admin_bp.route("/questions/<int:question_id>/toggle", methods=["POST"])
@login_required
@role_required("admin")
def question_toggle(question_id):
    if not current_app.config.get("ADMIN_QUESTION_MANAGEMENT_ENABLED", True):
        abort(404)
    from app.models import Question, QuestionAuditLog, utc_now

    validate_csrf()
    q = db.session.get(Question, question_id)
    if not q or q.owner_user_id is not None:
        abort(404)

    q.is_enabled = not bool(q.is_enabled)
    q.updated_by_id = g.current_user.id
    q.updated_at = utc_now()
    action = "enable" if q.is_enabled else "disable"
    db.session.add(QuestionAuditLog(
        question_id=q.id,
        admin_user_id=g.current_user.id,
        action=action,
        changes_json=json.dumps({"is_enabled": q.is_enabled}),
    ))
    db.session.commit()
    flash(f"Question #{q.id} {'enabled' if q.is_enabled else 'disabled'}.", "success")
    return redirect(url_for("admin.questions_list"))


@admin_bp.route("/batches/progress", methods=["GET"])
@login_required
@role_required("admin")
def batch_progress_view():
    """Admin batch progress charts: average scores over time, weakest dimensions, and weakest roles."""
    if not current_app.config.get("PROGRESS_CHARTS_ENABLED", True):
        abort(404)
    from app.models import InterviewSession, Score, User

    batches = Batch.query.order_by(Batch.name.asc()).all()
    selected_batch_id = request.args.get("batch_id", type=int)

    sess_q = (
        InterviewSession.query
        .join(User, InterviewSession.user_id == User.id)
        .filter(
            User.role == "student",
            InterviewSession.ended_at.isnot(None),
            InterviewSession.overall_score.isnot(None),
        )
    )
    if selected_batch_id:
        sess_q = sess_q.filter(User.batch_id == selected_batch_id)

    sessions = sess_q.order_by(InterviewSession.ended_at.asc()).all()

    by_date = {}
    role_scores = {}
    for s in sessions:
        d_key = s.ended_at.strftime("%Y-%m-%d") if s.ended_at else "Unknown"
        by_date.setdefault(d_key, []).append(float(s.overall_score))
        if s.target_role:
            role_scores.setdefault(s.target_role, []).append(float(s.overall_score))

    sorted_dates = sorted(by_date.keys())
    trend_points = []
    n = len(sorted_dates)
    for idx, d_key in enumerate(sorted_dates):
        avg_val = round(sum(by_date[d_key]) / len(by_date[d_key]), 1)
        x = 40 if n == 1 else round(40 + (idx / float(n - 1)) * 520, 1)
        y = round(160 - (max(0.0, min(10.0, avg_val)) / 10.0) * 130, 1)
        trend_points.append({"date": d_key, "avg": avg_val, "count": len(by_date[d_key]), "svg_x": x, "svg_y": y})
    polyline_points = " ".join(f"{p['svg_x']},{p['svg_y']}" for p in trend_points)

    dim_totals = {d: [] for d in _VALID_Q_DIMENSIONS}
    for s in sessions:
        for ans in s.answers:
            if ans.score:
                for d in _VALID_Q_DIMENSIONS:
                    v = getattr(ans.score, d, None)
                    if v is not None:
                        dim_totals[d].append(float(v))

    weakest_dimensions = sorted(
        [{"dimension": d, "avg": round(sum(vals) / len(vals), 1)} for d, vals in dim_totals.items() if vals],
        key=lambda x: x["avg"],
    )
    weakest_roles = sorted(
        [{"role": r, "avg": round(sum(vals) / len(vals), 1), "count": len(vals)} for r, vals in role_scores.items()],
        key=lambda x: x["avg"],
    )

    return render_template(
        "admin/batch_progress.html",
        batches=batches,
        selected_batch_id=selected_batch_id,
        trend_points=trend_points,
        polyline_points=polyline_points,
        weakest_dimensions=weakest_dimensions,
        weakest_roles=weakest_roles,
        is_empty=(len(sessions) == 0),
    )

