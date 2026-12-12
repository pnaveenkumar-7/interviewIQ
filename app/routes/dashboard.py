"""
Student Performance Dashboard
=============================
Provides analytics, score history, skill radar, speech delivery trends,
recent sessions, and current improvement action items for students.

Principles:
  - Multi-tenant security: Students view strictly their own data.
  - Role-based routing: Admins accessing /dashboard/ are redirected to /admin/.
  - Timezone integrity: All UTC timestamps converted to Asia/Kolkata for display.
  - Efficiency: Single compact queries for sessions, answers, and profiles (no N+1 loops).
  - Accessibility: Charts accompanied by structured table/text alternatives.
"""

from datetime import timezone
import zoneinfo
from flask import Blueprint, render_template, redirect, url_for, g, request, flash, current_app, session as flask_session
from sqlalchemy.orm import selectinload
from app.auth_utils import login_required, validate_csrf
from app.extensions import db
from app.models import (
    InterviewSession, SkillProfile, Answer, ImprovementPlanItem, Score, StudentResume,
    PlacementDrive, PlacementApplication, utc_now,
)
from app.services.admin_service import get_placement_readiness_metrics
from app.routes.privacy import is_user_research_opted_in
from app.services.resume_analyzer import (
    ResumeExtractionError,
    save_temp_resume_and_extract,
    strip_resume_pii,
)
from app.services.resume_llm_service import analyze_resume_with_ollama
from app.services.resume_storage_service import (
    delete_student_resume,
    get_active_resume_questions,
    get_resume_upload_dir,
    retry_pending_resume_analysis,
    save_or_replace_student_resume,
)

# Create Blueprint for student performance dashboard
dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/dashboard")

# Named constants
LOCAL_TIMEZONE = "Asia/Kolkata"
MAX_HISTORY_CHART_SESSIONS = 50

ALL_DIMENSIONS = [
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
]


def to_local_time(utc_dt):
    """
    Converts a UTC datetime object to Asia/Kolkata timezone.
    Handles naive datetimes stored in SQLite by assuming UTC.
    """
    if not utc_dt:
        return None
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    tz = zoneinfo.ZoneInfo(LOCAL_TIMEZONE)
    return utc_dt.astimezone(tz)


@dashboard_bp.route("/resume", methods=["GET", "POST"])
@dashboard_bp.route("/resume-analyzer", methods=["GET", "POST"])
@login_required
def resume_analyzer():
    """Resume upload, local Ollama analysis, and saved resume management for students."""
    if g.current_user.role == "admin":
        return redirect(url_for("admin.admin_index"))

    user_id = g.current_user.id
    if request.method == "GET" and request.args.get("from_interview") != "1":
        flask_session.pop("pending_role_interview", None)

    from_interview = (
        request.args.get("from_interview") == "1"
        or request.form.get("from_interview") == "1"
    )
    pending_interview = flask_session.get("pending_role_interview") if from_interview else None

    stored_resume = StudentResume.query.filter_by(user_id=user_id).first()
    analysis = stored_resume.get_analysis() if (stored_resume and not from_interview) else None

    if request.method == "POST":
        validate_csrf()

        if from_interview and request.form.get("use_existing_resume") == "1" and stored_resume:
            pending = flask_session.pop("pending_role_interview", None)
            if pending and pending.get("role_slug"):
                from app.services.adaptive_service import select_role_session_questions
                interview_session = InterviewSession(
                    user_id=user_id,
                    interview_type="technical",
                    target_role=pending["role_slug"],
                    mode=pending.get("mode", "adaptive"),
                    persona=pending.get("persona", "mentor"),
                    started_at=utc_now(),
                )
                db.session.add(interview_session)
                db.session.flush()
                picked = select_role_session_questions(
                    user=g.current_user,
                    role_slug=pending["role_slug"],
                    mode=interview_session.mode,
                    session=interview_session,
                    app_config=current_app.config,
                )
                if picked:
                    interview_session.set_question_ids([q.id for q in picked])
                    db.session.commit()
                    return redirect(url_for("interview.session_view", session_id=interview_session.id))
                db.session.rollback()
            return redirect(url_for("interview.start_interview"))

        raw_pasted = request.form.get("resume_text", "") or ""
        target_role = request.form.get("target_role", "").strip()
        if not target_role and pending_interview:
            target_role = pending_interview.get("role_slug", "")
        uploaded_file = request.files.get("resume")

        try:
            original_ext = "pasted"
            if uploaded_file and getattr(uploaded_file, "filename", ""):
                max_bytes = int(current_app.config.get("RESUME_MAX_FILE_SIZE_BYTES", 2 * 1024 * 1024))
                resume_text, original_ext = save_temp_resume_and_extract(
                    uploaded_file,
                    upload_dir=get_resume_upload_dir(),
                    max_bytes=max_bytes,
                )
            else:
                resume_text = raw_pasted.strip()

            if resume_text:
                cleaned_text = strip_resume_pii(resume_text)
                analysis = analyze_resume_with_ollama(cleaned_text, target_role)
                stored_resume = save_or_replace_student_resume(
                    user_id=user_id,
                    raw_or_cleaned_text=cleaned_text,
                    analysis_dict=analysis,
                    target_role=target_role,
                    original_ext=original_ext,
                )

                if from_interview:
                    pending = flask_session.pop("pending_role_interview", None)
                    if pending and pending.get("role_slug"):
                        from app.services.adaptive_service import select_role_session_questions
                        interview_session = InterviewSession(
                            user_id=user_id,
                            interview_type="technical",
                            target_role=pending["role_slug"],
                            mode=pending.get("mode", "adaptive"),
                            persona=pending.get("persona", "mentor"),
                            started_at=utc_now(),
                        )
                        db.session.add(interview_session)
                        db.session.flush()
                        picked = select_role_session_questions(
                            user=g.current_user,
                            role_slug=pending["role_slug"],
                            mode=interview_session.mode,
                            session=interview_session,
                            app_config=current_app.config,
                        )
                        if picked:
                            interview_session.set_question_ids([q.id for q in picked])
                            db.session.commit()
                            return redirect(url_for("interview.session_view", session_id=interview_session.id))
                        db.session.rollback()
                    return redirect(url_for("interview.start_interview"))

                if stored_resume.analysis_status == "pending_analysis":
                    flash(
                        "Your resume text was saved, but local AI analysis is currently pending because Ollama was unavailable. You can retry analysis below.",
                        "warning",
                    )
                else:
                    flash("Resume uploaded and analyzed successfully.", "success")
            else:
                flash("Please upload a resume file or paste the text to analyse.", "warning")
        except ResumeExtractionError as error:
            flash(str(error), "warning")

    resume_questions = [] if from_interview else get_active_resume_questions(user_id)
    return render_template(
        "dashboard/resume_analyzer.html",
        analysis=analysis,
        stored_resume=stored_resume,
        resume_questions=resume_questions,
        from_interview=from_interview,
    )


@dashboard_bp.route("/resume/retry", methods=["POST"])
@login_required
def retry_resume_analysis():
    """Retries Ollama analysis for a saved resume with pending_analysis status."""
    if g.current_user.role == "admin":
        return redirect(url_for("admin.admin_index"))
    validate_csrf()
    record, _ = retry_pending_resume_analysis(
        g.current_user.id,
        analyze_fn=analyze_resume_with_ollama,
    )
    if not record:
        flash("No saved resume found to analyze.", "warning")
    elif record.analysis_status == "analyzed":
        flash("Resume analysis completed!", "success")
    else:
        flash("Ollama is still unavailable. Your resume remains saved as pending analysis.", "warning")
    return redirect(url_for("dashboard.resume_analyzer"))


@dashboard_bp.route("/resume/delete", methods=["POST"])
@login_required
def delete_resume():
    """Deletes the student's stored resume, analysis, and generated resume questions."""
    if g.current_user.role == "admin":
        return redirect(url_for("admin.admin_index"))
    validate_csrf()
    deleted = delete_student_resume(g.current_user.id)
    if deleted:
        flash("Your resume, analysis, and resume-based questions have been permanently deleted.", "info")
    else:
        flash("No saved resume was found.", "info")
    return redirect(url_for("dashboard.resume_analyzer"))


@dashboard_bp.route("/")
@login_required
def dashboard_index():
    """
    Main student dashboard endpoint.
    Restricted to students only. Admins are redirected to /admin/.
    """
    if g.current_user.role == "admin":
        return redirect(url_for("admin.admin_index"))

    user_id = g.current_user.id

    # 1. Fetch all interview sessions for the current student efficiently
    sessions = (
        InterviewSession.query.filter_by(user_id=user_id)
        .options(selectinload(InterviewSession.plan_items))
        .order_by(InterviewSession.started_at.desc(), InterviewSession.id.desc())
        .all()
    )

    # Filter completed & scored sessions
    finished_sessions = [s for s in sessions if s.ended_at is not None]
    scored_sessions = [s for s in finished_sessions if s.overall_score is not None]

    # 2. Summary Statistics
    interviews_completed = len(finished_sessions)
    if scored_sessions:
        overall_scores = [s.overall_score for s in scored_sessions]
        avg_overall_score = round(sum(overall_scores) / len(overall_scores), 1)
        best_overall_score = round(max(overall_scores), 1)
    else:
        avg_overall_score = None
        best_overall_score = None

    # Total answers submitted
    total_answers_given = Answer.query.join(InterviewSession).filter(InterviewSession.user_id == user_id).count()

    # 3. Score History Line Chart Data (Chronological, max 50 sessions)
    # Only generated if student has at least 2 scored sessions
    chronological_scored = list(reversed(scored_sessions))[-MAX_HISTORY_CHART_SESSIONS:]
    has_score_history_chart = len(chronological_scored) >= 2

    score_history_data = []
    for s in chronological_scored:
        local_dt = to_local_time(s.ended_at or s.started_at)
        formatted_date = local_dt.strftime("%d %b, %I:%M %p") if local_dt else "N/A"
        formatted_short_date = local_dt.strftime("%d %b") if local_dt else "N/A"
        score_history_data.append({
            "session_id": s.id,
            "score": s.overall_score,
            "type": s.interview_type.capitalize(),
            "type_raw": s.interview_type.lower(),
            "mode": s.mode.capitalize(),
            "date": formatted_date,
            "short_date": formatted_short_date,
        })

    # 4. Skill Radar Chart & Domain Filtering
    # Check if student's scored sessions are exclusively HR or Behavioral
    scored_types = set(s.interview_type.lower() for s in scored_sessions)
    is_non_technical_only = len(scored_types) > 0 and scored_types.issubset({"hr", "behavioral"})

    active_dimensions = list(ALL_DIMENSIONS)
    if is_non_technical_only and "technical_accuracy" in active_dimensions:
        active_dimensions.remove("technical_accuracy")

    # Load student's SkillProfile records
    profiles = SkillProfile.query.filter_by(user_id=user_id).all()
    profile_map = {p.dimension.lower(): p.running_avg for p in profiles if p.count > 0}

    # Graceful fallback: If SkillProfile table has no records for this student,
    # calculate running averages directly from their scored answers
    if not profile_map and scored_sessions:
        scored_session_ids = [s.id for s in scored_sessions]
        scores = (
            Score.query.join(Answer)
            .filter(Answer.session_id.in_(scored_session_ids))
            .options(selectinload(Score.answer).selectinload(Answer.question))
            .all()
        )
        if scores:
            for dim in active_dimensions:
                vals = []
                for sc in scores:
                    if dim == "technical_accuracy":
                        q = sc.answer.question if sc.answer else None
                        if q and (q.type or "").strip().lower() in ("hr", "behavioral"):
                            continue
                    val = getattr(sc, dim, None)
                    if val is not None:
                        vals.append(val)
                if vals:
                    profile_map[dim] = round(sum(vals) / len(vals), 1)

    radar_labels = [dim.replace("_", " ").title() for dim in active_dimensions]
    radar_values = [profile_map.get(dim, 0.0) for dim in active_dimensions]
    has_radar_data = any(v > 0 for v in radar_values)
    radar_table = [
        {"dimension": label, "score": val}
        for label, val in zip(radar_labels, radar_values)
    ]

    # Top strengths & focus areas
    ranked_skills = [
        {"dimension": dim, "label": dim.replace("_", " ").title(), "score": profile_map.get(dim, 0.0)}
        for dim in active_dimensions
        if dim in profile_map
    ]
    ranked_skills.sort(key=lambda x: x["score"], reverse=True)

    strongest_skills = ranked_skills[:2] if len(ranked_skills) >= 2 else ranked_skills
    needs_work_skills = list(reversed(ranked_skills))[:2] if len(ranked_skills) >= 2 else []

    # 5. Voice Speaking Delivery Analytics
    # Query voice answers with valid WPM metrics
    voice_answers = (
        Answer.query.join(InterviewSession)
        .filter(
            InterviewSession.user_id == user_id,
            Answer.input_method == "voice",
            Answer.words_per_minute.isnot(None),
        )
        .all()
    )

    if voice_answers:
        avg_wpm = round(sum(a.words_per_minute for a in voice_answers) / len(voice_answers), 1)
        avg_fillers = round(
            sum(a.filler_count for a in voice_answers if a.filler_count is not None) / float(len(voice_answers)),
            1,
        )
        has_voice_metrics = True
    else:
        avg_wpm = None
        avg_fillers = None
        has_voice_metrics = False

    # 6. Recent Sessions Table (Last 10 sessions)
    recent_sessions_table = []
    for s in sessions[:10]:
        local_dt = to_local_time(s.ended_at or s.started_at)
        formatted_date = local_dt.strftime("%d %b %Y, %I:%M %p") if local_dt else "N/A"

        # Determine status and action link
        if s.ended_at is not None and s.overall_score is not None:
            status_badge = "Finished"
            score_text = f"{s.overall_score} / 10"
            action_text = "View Report"
            action_url = url_for("interview.report_view", session_id=s.id)
            action_class = "btn btn-outline"
        elif s.ended_at is not None and s.overall_score is None:
            status_badge = "Pending Evaluation"
            score_text = "Not Scored"
            action_text = "Evaluate Now"
            action_url = url_for("interview.report_view", session_id=s.id)
            action_class = "btn btn-primary"
        else:
            status_badge = "In Progress"
            score_text = "—"
            action_text = "Continue"
            action_url = url_for("interview.session_view", session_id=s.id)
            action_class = "btn btn-outline"

        recent_sessions_table.append({
            "id": s.id,
            "date": formatted_date,
            "type": s.interview_type.capitalize(),
            "mode": s.mode.capitalize(),
            "status": status_badge,
            "score_text": score_text,
            "action_text": action_text,
            "action_url": action_url,
            "action_class": action_class,
        })

    # 7. Latest Improvement Plan
    latest_plan_items = []
    latest_plan_session_id = None
    for s in sessions:
        if s.plan_items:
            latest_plan_items = s.plan_items
            latest_plan_session_id = s.id
            break

    research_opt_in = is_user_research_opted_in(user_id)

    return render_template(
        "dashboard/index.html",
        interviews_completed=interviews_completed,
        avg_overall_score=avg_overall_score,
        best_overall_score=best_overall_score,
        total_answers_given=total_answers_given,
        has_score_history_chart=has_score_history_chart,
        score_history_data=score_history_data,
        has_radar_data=has_radar_data,
        is_non_technical_only=is_non_technical_only,
        radar_labels=radar_labels,
        radar_values=radar_values,
        radar_table=radar_table,
        strongest_skills=strongest_skills,
        needs_work_skills=needs_work_skills,
        has_voice_metrics=has_voice_metrics,
        avg_wpm=avg_wpm,
        avg_fillers=avg_fillers,
        recent_sessions=recent_sessions_table,
        latest_plan_items=latest_plan_items,
        latest_plan_session_id=latest_plan_session_id,
        is_empty_state=(interviews_completed == 0),
        research_opt_in=research_opt_in,
    )


def _get_student_pri_score(user_id):
    """Returns the current student's Placement Readiness Index (PRI) score, or 0.0 if not assessed yet."""
    pri_data = get_placement_readiness_metrics(None)
    for item in pri_data.get("students", []):
        if item.get("student_id") == user_id:
            return float(item.get("pri") or 0.0)
    return 0.0


@dashboard_bp.route("/drives", methods=["GET"])
@login_required
def placement_drives():
    """Student Placement Drives portal showing eligible drives and application statuses."""
    if g.current_user.role == "admin":
        return redirect(url_for("admin.placement_drives_list"))

    user = g.current_user
    student_pri = _get_student_pri_score(user.id)

    drives_query = (
        PlacementDrive.query
        .options(selectinload(PlacementDrive.allowed_batch))
        .filter(
            (PlacementDrive.allowed_batch_id.is_(None))
            | (PlacementDrive.allowed_batch_id == user.batch_id)
        )
        .order_by(PlacementDrive.created_at.desc())
        .all()
    )

    my_apps = {
        a.drive_id: a
        for a in PlacementApplication.query.filter_by(student_id=user.id).all()
    }

    return render_template(
        "dashboard/drives.html",
        drives=drives_query,
        my_apps=my_apps,
        student_pri=student_pri,
    )


@dashboard_bp.route("/drives/<int:drive_id>/apply", methods=["POST"])
@login_required
def apply_placement_drive(drive_id):
    """Submits a student application for an eligible open placement drive."""
    if g.current_user.role == "admin":
        return redirect(url_for("admin.placement_drives_list"))

    validate_csrf()
    user = g.current_user
    drive = db.session.get(PlacementDrive, drive_id)
    if not drive:
        flash("Placement drive not found.", "danger")
        return redirect(url_for("dashboard.placement_drives"))

    if drive.status != "open":
        flash("Applications are not currently open for this drive.", "warning")
        return redirect(url_for("dashboard.placement_drives"))

    if drive.allowed_batch_id is not None and drive.allowed_batch_id != user.batch_id:
        flash("This placement drive is restricted to another batch.", "danger")
        return redirect(url_for("dashboard.placement_drives"))

    existing = PlacementApplication.query.filter_by(drive_id=drive_id, student_id=user.id).first()
    if existing:
        flash("You have already applied to this placement drive.", "info")
        return redirect(url_for("dashboard.placement_drives"))

    student_pri = _get_student_pri_score(user.id)
    if student_pri < float(drive.min_pri_score or 0.0):
        flash(
            f"Your current PRI ({student_pri:.1f}/10) is below the required {drive.min_pri_score:.1f}/10 cutoff. Practice more mock interviews to qualify!",
            "warning",
        )
        return redirect(url_for("dashboard.placement_drives"))

    custom_qs = drive.get_custom_questions()
    custom_answers = {}
    for idx, q_item in enumerate(custom_qs):
        q_label = q_item["label"]
        q_type = q_item.get("type", "short_text")
        is_req = bool(q_item.get("required", True))

        if q_type == "file":
            f_obj = request.files.get(f"custom_q_{idx}")
            has_file = bool(f_obj and f_obj.filename and f_obj.filename.strip())
            if is_req and not has_file:
                flash(f"Please upload the required file for '{q_label}'.", "danger")
                return redirect(url_for("dashboard.placement_drives"))
            if has_file:
                import os, uuid
                from werkzeug.utils import secure_filename
                orig_name = secure_filename(f_obj.filename.strip()) or "upload.pdf"
                ext = os.path.splitext(orig_name)[1].lower()
                if ext not in {".pdf", ".doc", ".docx", ".txt", ".png", ".jpg", ".jpeg"}:
                    flash(f"Unsupported file type '{ext}' for '{q_label}'. Allowed: PDF, DOC, DOCX, TXT, PNG, JPG.", "danger")
                    return redirect(url_for("dashboard.placement_drives"))
                rel_dir = f"drive_{drive_id}"
                upload_dir = os.path.join(current_app.instance_path, "drive_uploads", rel_dir)
                os.makedirs(upload_dir, exist_ok=True)
                stored_name = f"{user.id}_{uuid.uuid4().hex[:10]}_{orig_name}"
                f_obj.save(os.path.join(upload_dir, stored_name))
                custom_answers[q_label] = f"FILE:{rel_dir}/{stored_name}|{orig_name}"
        else:
            ans_val = (request.form.get(f"custom_q_{idx}") or "").strip()
            if is_req and not ans_val:
                flash(f"Please answer all required application questions (missing: '{q_label}').", "danger")
                return redirect(url_for("dashboard.placement_drives"))
            if ans_val:
                custom_answers[q_label] = ans_val[:1000]

    application = PlacementApplication(
        drive_id=drive_id,
        student_id=user.id,
        status="applied",
        pri_snapshot=round(student_pri, 2),
    )
    application.set_custom_answers(custom_answers)
    db.session.add(application)
    db.session.commit()
    flash(f"Successfully applied to {drive.company_name} — {drive.job_role}!", "success")
    return redirect(url_for("dashboard.placement_drives"))


@dashboard_bp.route("/progress", methods=["GET"])
@login_required
def progress_charts():
    """Student progress charts: scores over time, per-dimension trends, weakest topics, and highest difficulty."""
    if not current_app.config.get("PROGRESS_CHARTS_ENABLED", True):
        abort(404)
    if g.current_user.role == "admin":
        return redirect(url_for("admin.batch_progress_view"))

    user = g.current_user
    sessions = (
        InterviewSession.query
        .filter(
            InterviewSession.user_id == user.id,
            InterviewSession.ended_at.isnot(None),
            InterviewSession.overall_score.isnot(None),
        )
        .order_by(InterviewSession.ended_at.asc())
        .all()
    )

    session_points = []
    n = len(sessions)
    for idx, s in enumerate(sessions):
        x = 40 if n == 1 else round(40 + (idx / float(n - 1)) * 520, 1)
        score_val = float(s.overall_score or 0.0)
        y = round(160 - (max(0.0, min(10.0, score_val)) / 10.0) * 130, 1)
        session_points.append({
            "id": s.id,
            "label": f"#{idx + 1} ({s.target_role or s.interview_type})",
            "date": s.ended_at.strftime("%b %d") if s.ended_at else "",
            "score": round(score_val, 1),
            "svg_x": x,
            "svg_y": y,
        })
    polyline_points = " ".join(f"{p['svg_x']},{p['svg_y']}" for p in session_points)

    profiles = SkillProfile.query.filter_by(user_id=user.id).filter(SkillProfile.count > 0).all()
    dim_averages = sorted(
        [{"dimension": p.dimension, "avg": round(float(p.running_avg), 1), "count": p.count} for p in profiles],
        key=lambda d: d["avg"],
    )
    weakest_topics = dim_averages[:3]

    diff_rank = {"easy": 1, "medium": 2, "hard": 3}
    highest_rank = 0
    highest_difficulty = "None yet"
    for s in sessions:
        for a in s.answers:
            if a.question and a.question.difficulty:
                r = diff_rank.get(a.question.difficulty.lower(), 0)
                if r > highest_rank:
                    highest_rank = r
                    highest_difficulty = a.question.difficulty.capitalize()

    return render_template(
        "dashboard/progress.html",
        session_points=session_points,
        polyline_points=polyline_points,
        dim_averages=dim_averages,
        weakest_topics=weakest_topics,
        highest_difficulty=highest_difficulty,
        is_empty=(len(session_points) == 0),
    )

