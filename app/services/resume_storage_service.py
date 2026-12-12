"""
Student Resume Storage, Retention & Question Pool Service
=========================================================
Manages the single active StudentResume per student (PII-stripped text + structured
Ollama analysis), generates/refreshes per-student resume-based questions, and
handles explicit deletion and retention cleanup.
"""

from datetime import timedelta
import os
from flask import current_app, has_app_context
from sqlalchemy import func

from config import Config
from app.extensions import db
from app.models import Answer, Question, QuestionSelectionLog, StudentResume, utc_now
from app.services.resume_analyzer import strip_resume_pii
from app.services.resume_llm_service import (
    analyze_resume_with_ollama,
    generate_resume_questions_with_ollama,
)


def _cfg(key):
    if has_app_context() and key in current_app.config:
        return current_app.config[key]
    return getattr(Config, key)


def get_resume_upload_dir():
    """Returns a directory outside app/static for temporary resume file handling."""
    configured = str(_cfg("RESUME_UPLOAD_DIR") or "").strip()
    if configured:
        return configured
    if has_app_context():
        return os.path.join(current_app.instance_path, "resume_uploads")
    return os.path.join(os.getcwd(), "instance", "resume_uploads")


def _remove_unreferenced_resume_questions(user_id):
    """
    Removes all resume-generated questions for user_id that are not referenced
    by historical Answers or QuestionSelectionLogs; marks any historical ones
    inactive so they are never picked again.
    """
    q_rows = Question.query.filter_by(owner_user_id=user_id, source="resume").all()
    if not q_rows:
        return
    q_ids = [q.id for q in q_rows]
    used_in_answers = {
        row[0]
        for row in db.session.query(Answer.question_id)
        .filter(Answer.question_id.in_(q_ids))
        .all()
    }
    used_in_logs = {
        row[0]
        for row in db.session.query(QuestionSelectionLog.question_id)
        .filter(QuestionSelectionLog.question_id.in_(q_ids))
        .all()
    }
    referenced = used_in_answers | used_in_logs
    for q in q_rows:
        if q.id in referenced:
            q.role_slug = "__deleted_resume__"
        else:
            db.session.delete(q)


def _store_generated_resume_questions(user_id, analysis_dict, llm_question_fn=None):
    """Generates and persists validated resume-based Question rows for user_id."""
    if not analysis_dict or analysis_dict.get("analysis_source") != "ollama":
        return []

    generated = (
        llm_question_fn(analysis_dict)
        if llm_question_fn is not None
        else generate_resume_questions_with_ollama(analysis_dict)
    )
    created = []
    for item in generated or []:
        q = Question(
            text=item["text"],
            type="technical",
            difficulty=item.get("difficulty", "medium"),
            dimension_tag=item.get("dimension_tag", "technical_accuracy"),
            source="resume",
            owner_user_id=user_id,
            role_slug=None,
            skill_tags=None,
        )
        db.session.add(q)
        created.append(q)
    return created


def save_or_replace_student_resume(
    user_id,
    raw_or_cleaned_text,
    analysis_dict=None,
    target_role="",
    original_ext=None,
    llm_question_fn=None,
):
    """
    Saves or replaces the student's stored resume (PII-stripped text only)
    and structured analysis, and refreshes their resume-based question pool.
    """
    max_chars = max(500, int(_cfg("RESUME_STORED_TEXT_MAX_CHARS")))
    cleaned_text = strip_resume_pii(raw_or_cleaned_text)[:max_chars]

    is_ollama = bool(analysis_dict and analysis_dict.get("analysis_source") == "ollama")
    status = "analyzed" if is_ollama else "pending_analysis"

    record = StudentResume.query.filter_by(user_id=user_id).first()
    if record is None:
        record = StudentResume(
            user_id=user_id,
            cleaned_text=cleaned_text,
            analysis_status=status,
            target_role=(target_role or "").strip()[:100] or None,
            original_ext=(original_ext or "")[:16] or None,
        )
        db.session.add(record)
    else:
        record.cleaned_text = cleaned_text
        record.analysis_status = status
        record.target_role = (target_role or "").strip()[:100] or None
        record.original_ext = (original_ext or "")[:16] or None
        record.updated_at = utc_now()

    record.set_analysis(analysis_dict)

    _remove_unreferenced_resume_questions(user_id)
    if is_ollama:
        _store_generated_resume_questions(user_id, analysis_dict, llm_question_fn=llm_question_fn)

    db.session.commit()
    return record


def retry_pending_resume_analysis(user_id, analyze_fn=None, llm_question_fn=None):
    """
    Retries Ollama analysis + question generation for a student's saved resume text.
    Returns (record, analysis_dict).
    """
    record = StudentResume.query.filter_by(user_id=user_id).first()
    if not record:
        return None, None

    fn = analyze_fn or analyze_resume_with_ollama
    analysis = fn(record.cleaned_text, record.target_role or "")
    is_ollama = bool(analysis and analysis.get("analysis_source") == "ollama")
    record.analysis_status = "analyzed" if is_ollama else "pending_analysis"
    record.set_analysis(analysis)
    record.updated_at = utc_now()

    if is_ollama:
        _remove_unreferenced_resume_questions(user_id)
        _store_generated_resume_questions(user_id, analysis, llm_question_fn=llm_question_fn)

    db.session.commit()
    return record, analysis


def delete_student_resume(user_id):
    """
    Deletes the student's stored resume text, structured analysis, and
    unreferenced resume-generated questions.
    Returns True if a resume existed and was deleted, else False.
    """
    record = StudentResume.query.filter_by(user_id=user_id).first()
    _remove_unreferenced_resume_questions(user_id)
    if record is None:
        db.session.commit()
        return False

    db.session.delete(record)
    db.session.commit()
    return True


def get_active_resume_questions(user_id):
    """Returns active resume-based Question rows owned strictly by user_id."""
    if not user_id:
        return []
    return (
        Question.query.filter(
            Question.owner_user_id == user_id,
            func.lower(Question.source) == "resume",
            Question.role_slug.is_(None),
        )
        .order_by(Question.id.asc())
        .all()
    )


def cleanup_expired_resumes(retention_days=None):
    """
    Deletes StudentResume records (and their unreferenced resume questions)
    older than RESUME_RETENTION_DAYS.
    """
    days = int(retention_days if retention_days is not None else _cfg("RESUME_RETENTION_DAYS"))
    if days <= 0:
        return 0
    cutoff = utc_now() - timedelta(days=days)
    expired = StudentResume.query.filter(StudentResume.updated_at < cutoff).all()
    count = 0
    for rec in expired:
        _remove_unreferenced_resume_questions(rec.user_id)
        db.session.delete(rec)
        count += 1
    if count:
        db.session.commit()
    return count
