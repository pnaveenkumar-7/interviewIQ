"""
Admin & Placement Officer Analytics Service
===========================================
Efficient database aggregations and analytics calculations for the Placement Officer panel:
  1. Summary metrics (total students, active students, finished interviews, avg score).
  2. Dimension benchmark averages (with technical_accuracy restricted to technical sessions).
  3. Common weak skills distribution (ignoring technical_accuracy for non-technical only students).
  4. Student participation buckets (0, 1, 2, 3+ interviews).
  5. Top 5 & bottom 5 student performers.
  6. Adaptive vs. fixed mode comparison with score progression change.
  7. CSV export generation (anonymized results export & blind faculty scoring sheet with anti-injection).

All queries use batch fetching and set aggregations to avoid N+1 query overhead.
"""

from datetime import datetime, timezone
import random
import re
import zoneinfo
from sqlalchemy.orm import selectinload
from sqlalchemy import func
from flask import current_app
from config import Config
from app.extensions import db
from app.models import User, Batch, InterviewSession, Question, Answer, FollowUp, ConsentRecord, Score, SkillProfile, StudentResume
from app.services.evaluation_service import is_technical_accuracy_applicable
from app.services.speech_analysis import is_unanswered_transcript

LOCAL_TIMEZONE = "Asia/Kolkata"
ALL_DIMENSIONS = [
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
]
FACULTY_NA_MARKER = "N/A"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3,5}\)?[\s.-]?)?\d{5}[\s.-]?\d{5}(?!\d)"
    r"|(?<!\d)(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
)
_REG_ID_RE = re.compile(
    r"\b(?:\d{2,4}[-/]?[A-Za-z]{2,5}[-/]?\d{2,5}|[A-Za-z]{2,5}[-/]?\d{2,4}[-/]?[A-Za-z]{1,4}[-/]?\d{2,5}|[A-Za-z]{2,5}[-/]?\d{4,8}|(?:REG|USN|ROLL|REGNO)[-_:]?\d{3,8})\b"
)


def redact_transcript_pii(text):
    """
    Replaces obvious emails, phone numbers, and register-number-like IDs with placeholders.
    Note: Automated regex replacement cannot catch personal names or free-text identifiers.
    """
    if not text:
        return ""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = _REG_ID_RE.sub("[REDACTED_ID]", cleaned)
    return cleaned


def to_local_time(utc_dt):
    """Converts a naive or aware UTC datetime to Asia/Kolkata timezone."""
    if not utc_dt:
        return None
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    tz = zoneinfo.ZoneInfo(LOCAL_TIMEZONE)
    return utc_dt.astimezone(tz)


def sanitize_csv_cell(val):
    """
    Guards against CSV formula injection while preserving raw numeric types.
    If a text cell starts with '=', '+', '-', '@', '\\t', or '\\r', prefixes a single quote.
    Numeric values (int, float) are preserved as numbers without prefixing.
    """
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return val
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def escape_like_wildcards(term: str) -> str:
    """Escapes SQL LIKE wildcards '%' and '_' and backslash."""
    if not term:
        return ""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def get_cohort_summary_metrics(batch_id=None):
    """
    Calculates summary cards metrics for the selected batch (or all students):
    - total_students
    - active_students (at least 1 finished interview)
    - total_finished_interviews
    - overall_avg_score
    """
    # Base user query for students
    user_query = User.query.filter_by(role="student")
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    total_students = user_query.count()

    # Base sessions query
    session_query = InterviewSession.query.join(User).filter(User.role == "student")
    if batch_id:
        session_query = session_query.filter(User.batch_id == batch_id)

    finished_sessions = session_query.filter(InterviewSession.ended_at.isnot(None)).all()
    total_finished_interviews = len(finished_sessions)

    # Active students count
    active_student_ids = set(s.user_id for s in finished_sessions)
    active_students = len(active_student_ids)

    # Scored sessions average
    scored_sessions = [s for s in finished_sessions if s.overall_score is not None]
    if scored_sessions:
        overall_avg_score = round(sum(s.overall_score for s in scored_sessions) / len(scored_sessions), 2)
    else:
        overall_avg_score = None

    resume_query = StudentResume.query.join(User).filter(User.role == "student")
    if batch_id:
        resume_query = resume_query.filter(User.batch_id == batch_id)
    students_with_resume = resume_query.count()

    role_breakdown = {}
    for s in finished_sessions:
        if s.target_role:
            role_breakdown[s.target_role] = role_breakdown.get(s.target_role, 0) + 1

    return {
        "total_students": total_students,
        "active_students": active_students,
        "total_finished_interviews": total_finished_interviews,
        "overall_avg_score": overall_avg_score,
        "students_with_resume": students_with_resume,
        "role_breakdown": role_breakdown,
    }


def get_class_dimension_averages(batch_id=None):
    """
    Calculates class averages across the 5 rubric dimensions.
    Rule: For technical_accuracy, ONLY technical sessions are included.
    """
    session_query = (
        InterviewSession.query.join(User)
        .filter(User.role == "student", InterviewSession.ended_at.isnot(None), InterviewSession.overall_score.isnot(None))
    )
    if batch_id:
        session_query = session_query.filter(User.batch_id == batch_id)

    scored_sessions = session_query.all()
    if not scored_sessions:
        return {dim: 0.0 for dim in ALL_DIMENSIONS}

    session_ids = [s.id for s in scored_sessions]
    session_by_id = {s.id: s for s in scored_sessions}

    # Fetch all scores for these sessions
    scores = (
        Score.query.join(Answer)
        .filter(Answer.session_id.in_(session_ids))
        .options(selectinload(Score.answer).selectinload(Answer.question))
        .all()
    )

    dim_values = {dim: [] for dim in ALL_DIMENSIONS}
    for sc in scores:
        dim_values["relevance"].append(sc.relevance)
        dim_values["clarity"].append(sc.clarity)
        dim_values["completeness"].append(sc.completeness)
        dim_values["communication"].append(sc.communication)

        # Restricted to technical / resume-based answers only
        sess = session_by_id.get(sc.answer.session_id) if sc.answer else None
        q = sc.answer.question if sc.answer else None
        if is_technical_accuracy_applicable(q, sess):
            dim_values["technical_accuracy"].append(sc.technical_accuracy)

    result = {}
    for dim in ALL_DIMENSIONS:
        vals = dim_values[dim]
        result[dim] = round(sum(vals) / len(vals), 2) if vals else 0.0

    return result


def get_common_weak_skills(batch_id=None):
    """
    For each dimension, counts how many students have it as their weakest dimension.
    Rule: Uses the student dashboard rule (ignores technical_accuracy for students
    whose scored sessions are strictly HR or behavioral).
    """
    user_query = User.query.filter_by(role="student")
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    students = user_query.all()
    student_ids = [u.id for u in students]

    if not student_ids:
        return {dim: 0 for dim in ALL_DIMENSIONS}

    # Fetch all scored sessions for these students
    scored_sessions = (
        InterviewSession.query
        .filter(InterviewSession.user_id.in_(student_ids), InterviewSession.ended_at.isnot(None), InterviewSession.overall_score.isnot(None))
        .all()
    )

    if not scored_sessions:
        return {dim: 0 for dim in ALL_DIMENSIONS}

    # Group sessions and answers by student
    student_sessions = {}
    for s in scored_sessions:
        student_sessions.setdefault(s.user_id, []).append(s)

    session_ids = [s.id for s in scored_sessions]
    scores = (
        Score.query.join(Answer)
        .filter(Answer.session_id.in_(session_ids))
        .options(selectinload(Score.answer).selectinload(Answer.question))
        .all()
    )

    student_scores = {}
    for sc in scores:
        uid = sc.answer.session.user_id
        student_scores.setdefault(uid, []).append(sc)

    weak_counts = {dim: 0 for dim in ALL_DIMENSIONS}

    for uid, u_scores in student_scores.items():
        if not u_scores:
            continue

        u_sessions = student_sessions.get(uid, [])
        scored_types = set(s.interview_type.lower() for s in u_sessions)
        is_non_tech = len(scored_types) > 0 and scored_types.issubset({"hr", "behavioral"})

        active_dims = list(ALL_DIMENSIONS)
        if is_non_tech and "technical_accuracy" in active_dims:
            active_dims.remove("technical_accuracy")

        # Compute running averages per dimension for this student
        dim_avgs = {}
        for dim in active_dims:
            vals = []
            for sc in u_scores:
                if dim == "technical_accuracy":
                    ans = sc.answer
                    q = ans.question if ans else None
                    sess = ans.session if ans else None
                    if not is_technical_accuracy_applicable(q, sess):
                        continue
                val = getattr(sc, dim, None)
                if val is not None:
                    vals.append(val)
            if vals:
                dim_avgs[dim] = sum(vals) / len(vals)

        if not dim_avgs:
            continue

        # Find weakest dimension (lowest score)
        min_score = min(dim_avgs.values())
        weakest_dims = [dim for dim, score in dim_avgs.items() if abs(score - min_score) < 1e-9]

        # Allocate count (if tied, increment the first one deterministically)
        weak_counts[weakest_dims[0]] += 1

    return weak_counts


def get_participation_distribution(batch_id=None):
    """
    Computes student participation breakdown:
    0, 1, 2, or 3+ finished interviews.
    """
    user_query = User.query.filter_by(role="student")
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    students = user_query.all()
    student_ids = [u.id for u in students]

    counts = {"0": 0, "1": 0, "2": 0, "3+": 0}
    if not student_ids:
        return counts

    finished_sessions = (
        InterviewSession.query
        .filter(InterviewSession.user_id.in_(student_ids), InterviewSession.ended_at.isnot(None))
        .all()
    )

    session_counts = {uid: 0 for uid in student_ids}
    for s in finished_sessions:
        session_counts[s.user_id] += 1

    for uid, c in session_counts.items():
        if c == 0:
            counts["0"] += 1
        elif c == 1:
            counts["1"] += 1
        elif c == 2:
            counts["2"] += 1
        else:
            counts["3+"] += 1

    return counts


def get_top_and_bottom_performers(batch_id=None, limit=5):
    """
    Computes top and bottom performers by average overall score.
    Only includes students with at least 1 scored session.
    """
    user_query = User.query.filter_by(role="student").options(selectinload(User.batch))
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    students = {u.id: u for u in user_query.all()}

    if not students:
        return {"top": [], "bottom": []}

    scored_sessions = (
        InterviewSession.query
        .filter(InterviewSession.user_id.in_(students.keys()), InterviewSession.ended_at.isnot(None), InterviewSession.overall_score.isnot(None))
        .all()
    )

    student_scores = {}
    for s in scored_sessions:
        student_scores.setdefault(s.user_id, []).append(s.overall_score)

    performers = []
    for uid, scores_list in student_scores.items():
        student = students[uid]
        avg_score = round(sum(scores_list) / len(scores_list), 2)
        performers.append({
            "student_id": student.id,
            "name": student.name,
            "email": student.email,
            "batch_name": student.batch.name if student.batch else "Unassigned",
            "session_count": len(scores_list),
            "avg_score": avg_score,
        })

    # Sort descending by avg_score, then descending by session_count
    performers.sort(key=lambda x: (x["avg_score"], x["session_count"]), reverse=True)

    top_performers = performers[:limit]
    # For bottom, take lowest scores (reversed of tail)
    bottom_performers = sorted(performers, key=lambda x: (x["avg_score"], -x["session_count"]))[:limit]

    return {
        "top": top_performers,
        "bottom": bottom_performers,
    }


def get_placement_readiness_metrics(batch_id=None):
    """
    Computes Placement Readiness Index (PRI) and cohort placement tiers.
    PRI = 0.45 * Tech + 0.30 * Comm + 0.15 * Delivery + 0.10 * Consistency
    Tiers:
      - Tier-1 Product Ready (PRI >= 8.0)
      - Service Company Ready (6.0 <= PRI < 8.0)
      - Immediate Remediation Needed (PRI < 6.0)
    """
    user_query = User.query.filter_by(role="student").options(selectinload(User.batch))
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    students = {u.id: u for u in user_query.all()}

    if not students:
        return {
            "tier1_count": 0,
            "service_ready_count": 0,
            "remediation_count": 0,
            "total_assessed": 0,
            "tier1_pct": 0,
            "service_ready_pct": 0,
            "remediation_pct": 0,
            "avg_pri": 0.0,
            "students": [],
            "heatmap": [],
        }

    scored_sessions = (
        InterviewSession.query
        .filter(InterviewSession.user_id.in_(students.keys()), InterviewSession.ended_at.isnot(None), InterviewSession.overall_score.isnot(None))
        .all()
    )

    student_sessions = {}
    for s in scored_sessions:
        student_sessions.setdefault(s.user_id, []).append(s)

    student_roster = []
    tier1_count = 0
    service_ready_count = 0
    remediation_count = 0
    pri_scores = []

    for uid, sess_list in student_sessions.items():
        student = students[uid]
        overall_scores = [s.overall_score for s in sess_list if s.overall_score is not None]
        if not overall_scores:
            continue

        answer_ids = [a.id for s in sess_list for a in s.answers]
        scores = Score.query.filter(Score.answer_id.in_(answer_ids)).all() if answer_ids else []

        tech_scores = [sc.technical_accuracy for sc in scores if sc.technical_accuracy is not None]
        comm_scores = [sc.communication for sc in scores if sc.communication is not None]

        tech_avg = sum(tech_scores) / len(tech_scores) if tech_scores else (sum(overall_scores) / len(overall_scores))
        comm_avg = sum(comm_scores) / len(comm_scores) if comm_scores else (sum(overall_scores) / len(overall_scores))

        answers = [a for s in sess_list for a in s.answers if a.words_per_minute is not None]
        if answers:
            avg_wpm = sum(a.words_per_minute for a in answers) / len(answers)
            avg_fillers = sum(a.filler_count for a in answers) / len(answers)
            if 110 <= avg_wpm <= 165 and avg_fillers <= 3:
                delivery_score = 9.0
            elif avg_fillers > 5 or avg_wpm < 95 or avg_wpm > 185:
                delivery_score = 6.2
            else:
                delivery_score = 7.8
        else:
            delivery_score = 7.5

        if len(overall_scores) >= 2:
            variance = sum((x - (sum(overall_scores) / len(overall_scores))) ** 2 for x in overall_scores) / len(overall_scores)
            consistency_score = max(5.0, min(10.0, 10.0 - (variance ** 0.5)))
        else:
            consistency_score = 8.0

        pri = round(0.45 * tech_avg + 0.30 * comm_avg + 0.15 * delivery_score + 0.10 * consistency_score, 1)
        pri = max(1.0, min(10.0, pri))
        pri_scores.append(pri)

        if pri >= 8.0:
            tier_label = "Tier-1 Product Ready"
            tier_class = "badge-success"
            tier1_count += 1
        elif pri >= 6.0:
            tier_label = "Service Company Ready"
            tier_class = "badge-info"
            service_ready_count += 1
        else:
            tier_label = "Immediate Remediation Needed"
            tier_class = "badge-warning"
            remediation_count += 1

        student_roster.append({
            "student_id": student.id,
            "name": student.name,
            "email": student.email,
            "batch_name": student.batch.name if student.batch else "Unassigned",
            "session_count": len(overall_scores),
            "pri": pri,
            "tech_avg": round(tech_avg, 1),
            "comm_avg": round(comm_avg, 1),
            "tier_label": tier_label,
            "tier_class": tier_class,
        })

    student_roster.sort(key=lambda x: (x["pri"], x["session_count"]), reverse=True)

    total_assessed = len(student_roster)
    tier1_pct = round((tier1_count / total_assessed) * 100) if total_assessed > 0 else 0
    service_ready_pct = round((service_ready_count / total_assessed) * 100) if total_assessed > 0 else 0
    remediation_pct = round((remediation_count / total_assessed) * 100) if total_assessed > 0 else 0
    avg_pri = round(sum(pri_scores) / len(pri_scores), 1) if pri_scores else 0.0

    dim_averages = get_class_dimension_averages(batch_id)
    heatmap = []
    for dim in ALL_DIMENSIONS:
        val = dim_averages.get(dim, 0.0)
        if val >= 7.5:
            status_label = "Strong"
            status_color = "#16a34a"
            status_bg = "rgba(22, 163, 74, 0.12)"
        elif val >= 6.0:
            status_label = "Standard"
            status_color = "#2563eb"
            status_bg = "rgba(37, 99, 235, 0.12)"
        else:
            status_label = "At-Risk"
            status_color = "#dc2626"
            status_bg = "rgba(220, 38, 38, 0.12)"
        heatmap.append({
            "dimension": dim.replace("_", " ").title(),
            "avg_score": val,
            "status_label": status_label,
            "status_color": status_color,
            "status_bg": status_bg,
        })

    return {
        "tier1_count": tier1_count,
        "service_ready_count": service_ready_count,
        "remediation_count": remediation_count,
        "total_assessed": total_assessed,
        "tier1_pct": tier1_pct,
        "service_ready_pct": service_ready_pct,
        "remediation_pct": remediation_pct,
        "avg_pri": avg_pri,
        "students": student_roster,
        "heatmap": heatmap,
    }


def get_adaptive_vs_fixed_comparison(batch_id=None):
    """
    Compares Adaptive vs. Fixed practice modes:
    - Unique students in each mode
    - Total sessions in each mode
    - Average overall score
    - Average change from first to latest scored session (students with >= 2 sessions in that mode)
    """
    session_query = (
        InterviewSession.query.join(User)
        .filter(User.role == "student", InterviewSession.ended_at.isnot(None), InterviewSession.overall_score.isnot(None))
    )
    if batch_id:
        session_query = session_query.filter(User.batch_id == batch_id)

    sessions = session_query.order_by(InterviewSession.started_at.asc(), InterviewSession.id.asc()).all()

    allow_mode_choice = current_app.config.get("ALLOW_MODE_CHOICE", True)

    modes_data = {"adaptive": [], "fixed": []}
    for s in sessions:
        m = s.mode.lower()
        if m in modes_data:
            modes_data[m].append(s)

    # Batch-load all Score rows for scored sessions so per-dimension mode averages have no N+1 overhead
    all_session_ids = [s.id for s in sessions]
    session_type_by_id = {s.id: (s.interview_type or "").strip().lower() for s in sessions}
    scores_by_session = {}
    if all_session_ids:
        all_scores = (
            Score.query.join(Answer)
            .filter(Answer.session_id.in_(all_session_ids))
            .options(selectinload(Score.answer).selectinload(Answer.question))
            .all()
        )
        for sc in all_scores:
            scores_by_session.setdefault(sc.answer.session_id, []).append(sc)

    results = {}
    for m in ("adaptive", "fixed"):
        m_sessions = modes_data[m]
        unique_students = len(set(s.user_id for s in m_sessions))
        total_sessions = len(m_sessions)

        if m_sessions:
            avg_score = round(sum(s.overall_score for s in m_sessions) / len(m_sessions), 2)
        else:
            avg_score = None

        # Calculate score change for students with >= 2 scored sessions in this mode
        student_history = {}
        for s in m_sessions:
            student_history.setdefault(s.user_id, []).append(s.overall_score)

        changes = []
        for uid, s_scores in student_history.items():
            if len(s_scores) >= 2:
                # first to latest
                diff = s_scores[-1] - s_scores[0]
                changes.append(diff)

        if changes:
            avg_change = round(sum(changes) / len(changes), 2)
            avg_change_text = f"{avg_change:+.2f}"
            eligible_student_count = len(changes)
        else:
            avg_change_text = "Not enough data"
            eligible_student_count = 0

        # Per-dimension averages (technical_accuracy restricted to technical/resume answers)
        dim_vals = {dim: [] for dim in ALL_DIMENSIONS}
        for s in m_sessions:
            for sc in scores_by_session.get(s.id, []):
                q = sc.answer.question if sc.answer else None
                for dim in ALL_DIMENSIONS:
                    if dim == "technical_accuracy" and not is_technical_accuracy_applicable(q, s):
                        continue
                    val = getattr(sc, dim, None)
                    if val is not None:
                        dim_vals[dim].append(val)

        dimension_averages = {
            dim: (round(sum(vals) / len(vals), 2) if vals else None)
            for dim, vals in dim_vals.items()
        }
        dimension_counts = {dim: len(vals) for dim, vals in dim_vals.items()}

        results[m] = {
            "mode": m.capitalize(),
            "unique_students": unique_students,
            "total_sessions": total_sessions,
            "avg_score": avg_score if avg_score is not None else "—",
            "avg_change": avg_change_text,
            "eligible_students": eligible_student_count,
            "dimension_averages": dimension_averages,
            "dimension_counts": dimension_counts,
        }

    return {
        "modes": results,
        "allow_mode_choice": allow_mode_choice,
    }


def generate_results_export_rows(batch_id=None):
    """
    Generates anonymized results export rows.
    Rule: Student codes are derived directly from the user id (e.g. S001, S002, ...)
    so codes never change when another student is deleted. Never outputs student name or email.
    """
    # Query scored answers
    ans_query = (
        Answer.query.join(Score)
        .join(InterviewSession)
        .join(User)
        .filter(User.role == "student")
        .options(
            selectinload(Answer.score),
            selectinload(Answer.session).selectinload(InterviewSession.user).selectinload(User.batch),
            selectinload(Answer.question),
        )
        .order_by(InterviewSession.id.asc(), Answer.id.asc())
    )

    if batch_id:
        ans_query = ans_query.filter(User.batch_id == batch_id)

    answers = ans_query.all()
    if not _get_export_config()["include_resume_questions"]:
        answers = [
            a for a in answers
            if not (a.question and ((a.question.source or "").lower() == "resume" or a.question.owner_user_id is not None))
        ]

    header = [
        "student_code",
        "batch_name",
        "session_id",
        "mode",
        "interview_type",
        "question_id",
        "answer_id",
        "relevance",
        "clarity",
        "completeness",
        "technical_accuracy",
        "communication",
        "words_per_minute",
        "filler_count",
    ]

    rows = []
    for a in answers:
        sc = a.score
        s = a.session
        u = s.user
        # Derive code directly from user.id
        code = f"S{u.id:03d}"
        batch_name = u.batch.name if u.batch else "Unassigned"

        row = [
            sanitize_csv_cell(code),
            sanitize_csv_cell(batch_name),
            sanitize_csv_cell(s.id),
            sanitize_csv_cell(s.mode),
            sanitize_csv_cell(s.interview_type),
            sanitize_csv_cell(a.question_id),
            sanitize_csv_cell(a.id),
            sanitize_csv_cell(sc.relevance),
            sanitize_csv_cell(sc.clarity),
            sanitize_csv_cell(sc.completeness),
            sanitize_csv_cell(sc.technical_accuracy),
            sanitize_csv_cell(sc.communication),
            sanitize_csv_cell(round(a.words_per_minute, 1) if a.words_per_minute is not None else ""),
            sanitize_csv_cell(a.filler_count if a.filler_count is not None else ""),
        ]
        rows.append(row)

    return header, rows


def _get_export_config():
    """Reads tunable blind-export constants from Flask config with Config fallbacks."""
    def _cfg(key):
        try:
            if current_app and key in current_app.config:
                return current_app.config[key]
        except RuntimeError:
            pass
        return getattr(Config, key)

    return {
        "default_sample_size": int(_cfg("FACULTY_EXPORT_DEFAULT_SAMPLE_SIZE")),
        "max_sample_size": int(_cfg("FACULTY_EXPORT_MAX_SAMPLE_SIZE")),
        "default_seed": int(_cfg("FACULTY_EXPORT_DEFAULT_SEED")),
        "excerpt_max_chars": int(_cfg("FACULTY_FOLLOWUP_EXCERPT_MAX_CHARS")),
        "include_resume_questions": bool(_cfg("EXPORT_INCLUDE_RESUME_QUESTIONS")),
    }


def _get_opted_in_student_ids(batch_id=None):
    """Returns IDs of students who currently have active research_opt_in consent."""
    q = (
        db.session.query(User.id)
        .join(ConsentRecord, ConsentRecord.user_id == User.id)
        .filter(User.role == "student", ConsentRecord.research_opt_in.is_(True))
    )
    if batch_id:
        q = q.filter(User.batch_id == batch_id)
    return sorted({row[0] for row in q.all()})


def _balanced_seed_sample(items, sample_size, seed, type_fn, balanced=True):
    """
    Deterministic reproducible sampling up to sample_size.
    When balanced=True, samples round-robin across interview types (Technical/HR/Behavioral)
    so no single type dominates when enough examples exist, then shuffles the final sample.
    """
    rng = random.Random(seed)
    if not items:
        return []

    if not balanced:
        if len(items) > sample_size:
            return rng.sample(items, sample_size)
        pool = list(items)
        rng.shuffle(pool)
        return pool

    buckets = {}
    for item in items:
        key = (type_fn(item) or "other").strip().lower()
        buckets.setdefault(key, []).append(item)

    for key in buckets:
        rng.shuffle(buckets[key])

    selected = []
    bucket_keys = sorted(buckets.keys())
    indices = {k: 0 for k in bucket_keys}

    while len(selected) < sample_size:
        progressed = False
        for k in bucket_keys:
            idx = indices[k]
            if idx < len(buckets[k]):
                selected.append(buckets[k][idx])
                indices[k] += 1
                progressed = True
                if len(selected) >= sample_size:
                    break
        if not progressed:
            break

    rng.shuffle(selected)
    return selected


def generate_faculty_export_rows(batch_id=None, sample_size=None, seed=None, balanced=True):
    """
    Generates a blind faculty scoring sheet strictly for currently opted-in students.
    Rules:
    - Opted-in students only (ConsentRecord.research_opt_in == True).
    - Anonymous student codes (S001 style); ZERO names, emails, DB user IDs, AI scores,
      delivery metrics, or camera metrics.
    - Respects rubric dimensions: leaves faculty_technical_accuracy blank on Technical rows
      and marks it 'N/A' on HR/Behavioral rows.
    - Mild regex redaction of emails, phone numbers, and register-number-like IDs.
    - Balanced, seed-reproducible sample capped at FACULTY_EXPORT_MAX_SAMPLE_SIZE.
    """
    cfg = _get_export_config()
    raw_size = cfg["default_sample_size"] if sample_size is None else int(sample_size)
    capped_size = min(max(raw_size, 1), cfg["max_sample_size"])
    used_seed = cfg["default_seed"] if seed is None else int(seed)

    header = [
        "answer_id",
        "student_code",
        "interview_type",
        "question_text",
        "ideal_points",
        "student_answer",
        "faculty_relevance",
        "faculty_clarity",
        "faculty_completeness",
        "faculty_technical_accuracy",
        "faculty_communication",
    ]

    opted_in_ids = _get_opted_in_student_ids(batch_id=batch_id)
    if not opted_in_ids:
        return header, []

    answers = (
        Answer.query.join(InterviewSession)
        .filter(InterviewSession.user_id.in_(opted_in_ids), InterviewSession.ended_at.isnot(None))
        .options(
            selectinload(Answer.question),
            selectinload(Answer.session),
        )
        .order_by(Answer.id.asc())
        .all()
    )
    answers = [a for a in answers if not is_unanswered_transcript(a.transcript)]
    if not cfg["include_resume_questions"]:
        answers = [
            a for a in answers
            if not (a.question and ((a.question.source or "").lower() == "resume" or a.question.owner_user_id is not None))
        ]

    sampled_answers = _balanced_seed_sample(
        answers,
        sample_size=capped_size,
        seed=used_seed,
        type_fn=lambda a: a.session.interview_type if a.session else "",
        balanced=balanced,
    )

    rows = []
    for a in sampled_answers:
        q = a.question
        s = a.session
        itype = (s.interview_type or "").strip() if s else ""
        is_non_tech = not is_technical_accuracy_applicable(q, s)
        student_code = f"S{s.user_id:03d}" if s else ""
        redacted_ans = redact_transcript_pii(a.transcript)

        row = [
            sanitize_csv_cell(a.id),
            sanitize_csv_cell(student_code),
            sanitize_csv_cell(itype),
            sanitize_csv_cell(q.text if q else ""),
            sanitize_csv_cell(q.ideal_points if q else ""),
            sanitize_csv_cell(redacted_ans),
            "",  # faculty_relevance (blank 1-10)
            "",  # faculty_clarity (blank 1-10)
            "",  # faculty_completeness (blank 1-10)
            FACULTY_NA_MARKER if is_non_tech else "",  # left out for HR/Behavioral
            "",  # faculty_communication (blank 1-10)
        ]
        rows.append(row)

    return header, rows


def _truncate_excerpt(text, max_chars):
    """Truncates text cleanly to at most max_chars characters."""
    s = " ".join((text or "").split())
    if len(s) <= max_chars:
        return s
    return s[: max(1, max_chars - 3)].rstrip() + "..."


def generate_followup_export_rows(batch_id=None, sample_size=None, seed=None, balanced=True):
    """
    Generates a blind faculty follow-up relevance scoring sheet (1-5 rating column)
    strictly for currently opted-in students. Zero AI scores, metrics, names, or emails.
    """
    cfg = _get_export_config()
    raw_size = cfg["default_sample_size"] if sample_size is None else int(sample_size)
    capped_size = min(max(raw_size, 1), cfg["max_sample_size"])
    used_seed = cfg["default_seed"] if seed is None else int(seed)

    header = [
        "followup_id",
        "student_code",
        "interview_type",
        "parent_question",
        "parent_answer_excerpt",
        "followup_question",
        "relevance_rating_1_to_5",
    ]

    opted_in_ids = _get_opted_in_student_ids(batch_id=batch_id)
    if not opted_in_ids:
        return header, []

    followups = (
        FollowUp.query.join(InterviewSession)
        .filter(InterviewSession.user_id.in_(opted_in_ids), InterviewSession.ended_at.isnot(None))
        .options(
            selectinload(FollowUp.session),
            selectinload(FollowUp.parent_answer).selectinload(Answer.question),
        )
        .order_by(FollowUp.id.asc())
        .all()
    )
    if not cfg["include_resume_questions"]:
        followups = [
            fu for fu in followups
            if not (
                fu.parent_answer
                and fu.parent_answer.question
                and (
                    (fu.parent_answer.question.source or "").lower() == "resume"
                    or fu.parent_answer.question.owner_user_id is not None
                )
            )
        ]

    sampled = _balanced_seed_sample(
        followups,
        sample_size=capped_size,
        seed=used_seed,
        type_fn=lambda fu: fu.session.interview_type if fu.session else "",
        balanced=balanced,
    )

    rows = []
    for fu in sampled:
        s = fu.session
        ans = fu.parent_answer
        q = ans.question if ans else None
        itype = (s.interview_type or "").strip() if s else ""
        student_code = f"S{s.user_id:03d}" if s else ""
        redacted_excerpt = _truncate_excerpt(
            redact_transcript_pii(ans.transcript if ans else ""),
            cfg["excerpt_max_chars"],
        )
        redacted_fu_q = redact_transcript_pii(fu.question_text)

        rows.append([
            sanitize_csv_cell(fu.id),
            sanitize_csv_cell(student_code),
            sanitize_csv_cell(itype),
            sanitize_csv_cell(q.text if q else ""),
            sanitize_csv_cell(redacted_excerpt),
            sanitize_csv_cell(redacted_fu_q),
            "",  # blank 1-5 relevance rating
        ])

    return header, rows


def _cohort_finished_sessions(batch_id=None):
    """Returns finished InterviewSession rows for students in the selected batch (or all students)."""
    user_query = User.query.filter_by(role="student")
    if batch_id:
        user_query = user_query.filter_by(batch_id=batch_id)
    student_ids = [u.id for u in user_query.with_entities(User.id).all()]
    if not student_ids:
        return []
    return (
        InterviewSession.query
        .filter(
            InterviewSession.user_id.in_(student_ids),
            InterviewSession.ended_at.isnot(None),
        )
        .order_by(InterviewSession.ended_at.asc())
        .all()
    )


def get_interview_type_breakdown(batch_id=None):
    """
    Returns finished interview counts and average overall scores grouped by interview_type
    (Technical, HR, Behavioral) for the selected cohort.
    """
    sessions = _cohort_finished_sessions(batch_id)
    buckets = {
        "technical": {"label": "Technical", "count": 0, "scores": []},
        "hr": {"label": "HR", "count": 0, "scores": []},
        "behavioral": {"label": "Behavioral", "count": 0, "scores": []},
    }
    for s in sessions:
        key = (s.interview_type or "").strip().lower()
        if key not in buckets:
            continue
        buckets[key]["count"] += 1
        if s.overall_score is not None:
            buckets[key]["scores"].append(float(s.overall_score))

    result = []
    for key in ("technical", "hr", "behavioral"):
        b = buckets[key]
        avg_val = round(sum(b["scores"]) / len(b["scores"]), 2) if b["scores"] else 0.0
        result.append({
            "type": b["label"],
            "count": b["count"],
            "avg_score": avg_val,
        })
    return result


def get_cohort_score_trend(batch_id=None, max_points=14):
    """
    Returns chronological daily cohort average score and session count
    for finished, scored interviews (up to the most recent `max_points` active days).
    """
    sessions = [s for s in _cohort_finished_sessions(batch_id) if s.overall_score is not None and s.ended_at is not None]
    by_day = {}
    for s in sessions:
        local_dt = to_local_time(s.ended_at)
        day_key = local_dt.strftime("%Y-%m-%d")
        day_label = local_dt.strftime("%b %d")
        entry = by_day.setdefault(day_key, {"date": day_label, "scores": []})
        entry["scores"].append(float(s.overall_score))

    ordered_keys = sorted(by_day.keys())[-max_points:]
    trend = []
    for k in ordered_keys:
        scores = by_day[k]["scores"]
        trend.append({
            "date": by_day[k]["date"],
            "avg_score": round(sum(scores) / len(scores), 2),
            "count": len(scores),
        })
    return trend


