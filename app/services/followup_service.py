"""
Follow-Up Question Engine (Stage 14)
====================================
Decides whether to ask ONE short follow-up question after a student answers,
runs a fast rule-based gate before calling the local Ollama LLM, and strictly
validates model output before persisting a FollowUp record.

Principles:
  - Rule-based gate first: avoid slow model calls when disabled, short, unanswered,
    capped, near session time cutoff, or when Ollama is offline.
  - Fail silent: any timeout, malformed JSON, or invalid output returns None so
    the interview seamlessly continues like Stage 13.
  - Prompt-injection safety: student text goes inside <student_answer> delimiters
    and echoed instructions/role tags are rejected.
  - All thresholds live in config.py (no hardcoded magic numbers).
"""

import logging
import os
import re
import threading
import time
from datetime import timezone
from sqlalchemy.exc import IntegrityError

from config import Config
from app.extensions import db
from app.models import FollowUp, utc_now
from app.services.evaluation_service import sanitize_answer_text
from app.services.local_llm_service import is_available, generate_json
from app.services.speech_analysis import is_unanswered_transcript

logger = logging.getLogger(__name__)

# Patterns indicating prompt-injection echo or unwanted role/scoring text
DISALLOWED_OUTPUT_PATTERNS = [
    r"\bignore\s+(all\s+)?(previous|prior|above)\s+instructions\b",
    r"\bsystem\s+prompt\b",
    r"\bdeveloper\s+prompt\b",
    r"\bas\s+an\s+ai\b",
    r"\blanguage\s+model\b",
    r"\bgive\s+me\s+10\b",
    r"\b10\s*/\s*10\b",
    r"\bscoring\s+rubric\b",
    r"(^|\s)(system|assistant|user)\s*:",
    r"</?student_answer",
    r"\[tag removed\]",
]


def load_followup_prompt_template():
    """Loads the follow-up prompt template from app/prompts/followup_prompt.txt."""
    prompt_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "prompts",
        "followup_prompt.txt",
    )
    with open(prompt_path, "r", encoding="utf-8") as f:
        return f.read()


def get_followup_config(app_config=None):
    """
    Collects all Stage 14 follow-up settings from app_config (or Flask current_app.config),
    falling back to Config class defaults.
    """
    cfg = app_config
    if cfg is None:
        try:
            from flask import current_app
            if current_app:
                cfg = current_app.config
        except RuntimeError:
            cfg = None

    def _get(key):
        if cfg is not None and key in cfg:
            return cfg[key]
        return getattr(Config, key)

    return {
        "FOLLOWUP_ENABLED": bool(_get("FOLLOWUP_ENABLED")),
        "LOCAL_LLM_URL": str(_get("LOCAL_LLM_URL")).rstrip("/"),
        "LOCAL_LLM_MODEL": str(_get("LOCAL_LLM_MODEL")),
        "FOLLOWUP_TIMEOUT_SECONDS": float(_get("FOLLOWUP_TIMEOUT_SECONDS")),
        "FOLLOWUP_MAX_PER_SESSION": int(_get("FOLLOWUP_MAX_PER_SESSION")),
        "FOLLOWUP_MAX_PER_QUESTION": int(_get("FOLLOWUP_MAX_PER_QUESTION")),
        "FOLLOWUP_MIN_ANSWER_WORDS": int(_get("FOLLOWUP_MIN_ANSWER_WORDS")),
        "FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS": int(_get("FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS")),
        "FOLLOWUP_MIN_WORDS": int(_get("FOLLOWUP_MIN_WORDS")),
        "FOLLOWUP_MAX_WORDS": int(_get("FOLLOWUP_MAX_WORDS")),
        "FOLLOWUP_MAX_TOKENS": int(_get("FOLLOWUP_MAX_TOKENS")),
        "FOLLOWUP_TEMPERATURE": float(_get("FOLLOWUP_TEMPERATURE")),
        "FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS": float(_get("FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS")),
        "FOLLOWUP_WAIT_BUDGET_SECONDS": float(_get("FOLLOWUP_WAIT_BUDGET_SECONDS")),
        "OLLAMA_KEEP_ALIVE": str(_get("OLLAMA_KEEP_ALIVE")),
        "FOLLOWUP_DUPLICATE_SIMILARITY_THRESHOLD": float(_get("FOLLOWUP_DUPLICATE_SIMILARITY_THRESHOLD")),
        "EMBEDDING_COVERAGE_ENABLED": bool(_get("EMBEDDING_COVERAGE_ENABLED")),
    }


def _normalize_tokens(text):
    """Extracts lowercase alphanumeric word tokens for near-duplicate checks."""
    if not text or not isinstance(text, str):
        return set()
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _is_near_duplicate(candidate_text, reference_texts, threshold):
    """Returns True if candidate_text matches or has high Jaccard overlap with any reference."""
    cand_norm = " ".join(re.findall(r"[a-z0-9]+", candidate_text.lower()))
    cand_tokens = _normalize_tokens(candidate_text)
    if not cand_tokens:
        return True

    for ref in reference_texts or []:
        if not ref:
            continue
        ref_norm = " ".join(re.findall(r"[a-z0-9]+", str(ref).lower()))
        if cand_norm == ref_norm:
            return True
        ref_tokens = _normalize_tokens(str(ref))
        if not ref_tokens:
            continue
        union = cand_tokens | ref_tokens
        if not union:
            continue
        jaccard = len(cand_tokens & ref_tokens) / float(len(union))
        if jaccard >= threshold:
            return True
    return False


def should_attempt_followup(
    session_obj,
    answer_obj,
    app_config=None,
    availability_fn=None,
    now_dt=None,
):
    """
    Rule-based gate executed BEFORE any local LLM inference call.

    Skips if:
      - FOLLOWUP_ENABLED is False
      - answer is missing, empty, or an unanswered sentinel
      - answer word count < FOLLOWUP_MIN_ANSWER_WORDS
      - per-question cap reached or a pending follow-up already exists for this answer
      - per-session cap reached
      - session elapsed time >= FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS
      - local LLM service is unavailable

    Returns:
      (allowed: bool, reason: str)
    """
    cfg = get_followup_config(app_config)

    if not cfg["FOLLOWUP_ENABLED"]:
        return False, "disabled"

    if not session_obj or not answer_obj:
        return False, "missing_context"

    q_obj = getattr(answer_obj, "question", None)
    if q_obj and (getattr(q_obj, "type", "") or "").strip().lower() == "coding":
        return False, "coding_question"

    transcript = (answer_obj.transcript or "").strip()
    if not transcript or is_unanswered_transcript(transcript):
        return False, "unanswered"

    word_count = len(transcript.split())
    if word_count < cfg["FOLLOWUP_MIN_ANSWER_WORDS"]:
        return False, "answer_too_short"

    # Per-question cap + double-submit pending check
    existing_for_answer = FollowUp.query.filter_by(answer_id=answer_obj.id).count()
    if existing_for_answer >= cfg["FOLLOWUP_MAX_PER_QUESTION"]:
        return False, "question_cap_reached"

    has_pending = (
        FollowUp.query.filter_by(answer_id=answer_obj.id, answered_at=None).first()
        is not None
    )
    if has_pending:
        return False, "pending_followup_exists"

    # Per-session cap
    existing_for_session = FollowUp.query.filter_by(session_id=session_obj.id).count()
    if existing_for_session >= cfg["FOLLOWUP_MAX_PER_SESSION"]:
        return False, "session_cap_reached"

    # Session elapsed time cutoff
    if session_obj.started_at is not None:
        current_time = now_dt or utc_now()
        started = session_obj.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        elapsed_seconds = (current_time - started).total_seconds()
        if elapsed_seconds >= cfg["FOLLOWUP_SESSION_MAX_ELAPSED_SECONDS"]:
            return False, "session_time_limit_reached"

    # Health check against Ollama
    check_fn = availability_fn or is_available
    health = check_fn(
        base_url=cfg["LOCAL_LLM_URL"],
        model_name=cfg["LOCAL_LLM_MODEL"],
        timeout_seconds=cfg["FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS"],
    )
    if not health or not health.get("available"):
        return False, "llm_unavailable"

    return True, "ok"


def validate_followup_output(
    data,
    original_question_text="",
    existing_followup_texts=None,
    app_config=None,
):
    """
    Validates raw parsed JSON from the local LLM:
      - Must be a dict with key 'follow_up'.
      - If follow_up is None: valid skip -> (True, None, 'null_followup').
      - Must be a single short question (1 '?' at the end, no lists/multi-part).
      - Word count between FOLLOWUP_MIN_WORDS and FOLLOWUP_MAX_WORDS.
      - Must not be a near-duplicate of original_question_text or earlier follow-ups.
      - Must not contain prompt-injection echoes, delimiters, or role text.

    Returns:
      (is_valid: bool, cleaned_question: str | None, reason: str)
    """
    cfg = get_followup_config(app_config)

    if not isinstance(data, dict) or "follow_up" not in data:
        return False, None, "missing_follow_up_key"

    raw_val = data.get("follow_up")
    if raw_val is None:
        return True, None, "null_followup"

    if not isinstance(raw_val, str):
        return False, None, "non_string_followup"

    # Reject multi-line / bullet / numbered list formatting before collapsing whitespace
    if "\n" in raw_val.strip():
        return False, None, "multiline_output"
    if re.search(r"(^|\s)(\d+[\.\)]|[-*•])\s+", raw_val.strip()):
        return False, None, "list_formatting"

    cleaned = " ".join(raw_val.strip().split())
    if not cleaned:
        return False, None, "empty_followup"

    # Must be strictly one question ending with '?'
    if cleaned.count("?") != 1 or not cleaned.endswith("?"):
        return False, None, "not_single_question"

    # Reject multi-part clauses joined by semicolons or multiple sentences before '?'
    if ";" in cleaned or re.search(r"[.!]\s+\S", cleaned[:-1]):
        return False, None, "multi_part_question"

    # Length bounds (words)
    words = cleaned.split()
    if len(words) < cfg["FOLLOWUP_MIN_WORDS"] or len(words) > cfg["FOLLOWUP_MAX_WORDS"]:
        return False, None, "word_count_out_of_range"

    # Prompt-injection / role-text / delimiter echo guard
    if sanitize_answer_text(cleaned) != cleaned:
        return False, None, "delimiter_echo"
    for pattern in DISALLOWED_OUTPUT_PATTERNS:
        if re.search(pattern, cleaned, flags=re.IGNORECASE):
            return False, None, "disallowed_instruction_or_role_echo"

    # Near-duplicate guard against original question and previous follow-ups
    references = [original_question_text] + list(existing_followup_texts or [])
    if _is_near_duplicate(cleaned, references, cfg["FOLLOWUP_DUPLICATE_SIMILARITY_THRESHOLD"]):
        return False, None, "near_duplicate"

    return True, cleaned, "ok"


def maybe_generate_followup(
    session_obj,
    answer_obj,
    question_obj,
    app_config=None,
    availability_fn=None,
    generate_fn=None,
):
    """
    Runs the gate, queries the local LLM, validates the output, and persists
    at most ONE pending FollowUp record for answer_obj.
    Never raises into the caller: returns FollowUp or None.
    """
    cfg = get_followup_config(app_config)

    allowed, reason = should_attempt_followup(
        session_obj=session_obj,
        answer_obj=answer_obj,
        app_config=cfg,
        availability_fn=availability_fn,
    )
    if not allowed:
        logger.info("[FollowUp] session=%s q=%s decision=skipped reason=%s", getattr(session_obj, "id", None), getattr(question_obj, "id", None), reason)
        return None

    existing_for_answer = FollowUp.query.filter_by(answer_id=answer_obj.id).count()
    probe_depth = min(3, existing_for_answer + 2)
    if probe_depth == 2:
        probe_focus = "Architecture & Trade-Offs (Why this choice over alternatives?)"
    else:
        probe_focus = "Failure Modes & Edge Cases (High concurrency, crashes, or recovery?)"

    # Phase 2: Optional ideal-point coverage check via local embeddings / keyword fallback
    ideal_points_text = getattr(question_obj, "ideal_points", None) if question_obj else None
    if cfg.get("EMBEDDING_COVERAGE_ENABLED") and ideal_points_text:
        try:
            from app.services.embedding_service import evaluate_ideal_point_coverage
            cov = evaluate_ideal_point_coverage(
                answer_text=answer_obj.transcript or "",
                ideal_points_text=ideal_points_text,
                use_embeddings=True,
            )
            missing = cov.get("missing") or []
            if missing:
                probe_focus = f"Missing Key Point: ask one short question specifically about '{missing[0]}'"
        except Exception as cov_err:
            logger.debug("Ideal-point coverage check skipped: %s", cov_err)

    persona = getattr(session_obj, "persona", "mentor") or "mentor"
    if persona == "skeptical_senior":
        persona_desc = "The Skeptical Senior Engineer (Strictly challenge architectural scalability, data integrity, and engineering trade-offs)"
    elif persona == "rapid_hr":
        persona_desc = "The Rapid-Fire HR (Fast, crisp, and direct situational or behavioral pressure)"
    else:
        persona_desc = "The Supportive Mentor (Encouraging and constructive technical probe)"

    template = load_followup_prompt_template()
    sanitized_student_answer = sanitize_answer_text(answer_obj.transcript)
    prompt = template.format(
        interview_type=session_obj.interview_type,
        persona_desc=persona_desc,
        question_text=question_obj.text if question_obj else "",
        student_answer=sanitized_student_answer,
        probe_depth=probe_depth,
        probe_focus=probe_focus,
    )

    llm_call = generate_fn or generate_json
    llm_res = llm_call(
        prompt=prompt,
        base_url=cfg["LOCAL_LLM_URL"],
        model_name=cfg["LOCAL_LLM_MODEL"],
        timeout_seconds=cfg["FOLLOWUP_TIMEOUT_SECONDS"],
        max_tokens=cfg["FOLLOWUP_MAX_TOKENS"],
        temperature=cfg["FOLLOWUP_TEMPERATURE"],
    )
    if not llm_res or not llm_res.get("success"):
        logger.info("[FollowUp] session=%s q=%s decision=skipped reason=llm_error_or_timeout detail=%s", session_obj.id, getattr(question_obj, "id", None), (llm_res or {}).get("error"))
        return None

    prior_followups = [f.question_text for f in FollowUp.query.filter_by(session_id=session_obj.id).all()]
    is_valid, cleaned_question, val_reason = validate_followup_output(
        data=llm_res.get("data"),
        original_question_text=question_obj.text if question_obj else "",
        existing_followup_texts=prior_followups,
        app_config=cfg,
    )
    if not is_valid or not cleaned_question:
        logger.info("[FollowUp] session=%s q=%s decision=skipped reason=%s", session_obj.id, getattr(question_obj, "id", None), val_reason)
        return None

    followup = FollowUp(
        session_id=session_obj.id,
        answer_id=answer_obj.id,
        question_text=cleaned_question,
    )
    try:
        db.session.add(followup)
        db.session.commit()
        logger.info("[FollowUp] session=%s q=%s decision=created followup_id=%s", session_obj.id, getattr(question_obj, "id", None), followup.id)
        return followup
    except IntegrityError:
        db.session.rollback()
        logger.warning("Duplicate pending follow-up prevented for answer %s.", answer_obj.id)
        return None


def maybe_generate_followup_async(
    app_obj,
    session_id,
    answer_id,
    question_id,
    app_config=None,
    wait_budget_seconds=None,
    availability_fn=None,
    generate_fn=None,
):
    """
    Runs follow-up generation in a background thread and waits at most `wait_budget_seconds`
    (~2.0s) so the student's Next Question transition never blocks on a slow Ollama call.
    If the budget expires before generation completes, marks the request cancelled so no
    stale FollowUp is persisted later, and returns None immediately.
    """
    from app.models import InterviewSession, Answer, Question

    t_total_start = time.monotonic()
    cfg = get_followup_config(app_config)
    budget = float(
        wait_budget_seconds
        if wait_budget_seconds is not None
        else cfg.get("FOLLOWUP_WAIT_BUDGET_SECONDS", 2.0)
    )

    session_obj = db.session.get(InterviewSession, session_id)
    answer_obj = db.session.get(Answer, answer_id)
    question_obj = db.session.get(Question, question_id) if question_id else None

    t_gate_start = time.monotonic()
    allowed, reason = should_attempt_followup(
        session_obj=session_obj,
        answer_obj=answer_obj,
        app_config=cfg,
        availability_fn=availability_fn,
    )
    gate_ms = (time.monotonic() - t_gate_start) * 1000
    if not allowed:
        logger.info(
            "Follow-up skipped session=%s answer=%s reason=%s gate_ms=%.1f",
            session_id, answer_id, reason, gate_ms,
        )
        return None

    # Precompute prompt inputs on the request thread before spawning background worker
    existing_for_answer = FollowUp.query.filter_by(answer_id=answer_obj.id).count()
    probe_depth = min(3, existing_for_answer + 2)
    probe_focus = (
        "Architecture & Trade-Offs (Why this choice over alternatives?)"
        if probe_depth == 2
        else "Failure Modes & Edge Cases (High concurrency, crashes, or recovery?)"
    )
    persona = getattr(session_obj, "persona", "mentor") or "mentor"
    if persona == "skeptical_senior":
        persona_desc = "The Skeptical Senior Engineer (Strictly challenge architectural scalability, data integrity, and engineering trade-offs)"
    elif persona == "rapid_hr":
        persona_desc = "The Rapid-Fire HR (Fast, crisp, and direct situational or behavioral pressure)"
    else:
        persona_desc = "The Supportive Mentor (Encouraging and constructive technical probe)"

    template = load_followup_prompt_template()
    prompt = template.format(
        interview_type=session_obj.interview_type,
        persona_desc=persona_desc,
        question_text=question_obj.text if question_obj else "",
        student_answer=sanitize_answer_text(answer_obj.transcript),
        probe_depth=probe_depth,
        probe_focus=probe_focus,
    )
    orig_q_text = question_obj.text if question_obj else ""
    prior_followups = [f.question_text for f in FollowUp.query.filter_by(session_id=session_id).all()]

    done_event = threading.Event()
    cancelled = threading.Event()
    result_holder = {"followup_id": None, "gen_ms": 0.0}

    def _worker():
        t_gen_start = time.monotonic()
        try:
            llm_call = generate_fn or generate_json
            llm_res = llm_call(
                prompt=prompt,
                base_url=cfg["LOCAL_LLM_URL"],
                model_name=cfg["LOCAL_LLM_MODEL"],
                timeout_seconds=cfg["FOLLOWUP_TIMEOUT_SECONDS"],
                max_tokens=cfg["FOLLOWUP_MAX_TOKENS"],
                temperature=cfg["FOLLOWUP_TEMPERATURE"],
            )
            result_holder["gen_ms"] = (time.monotonic() - t_gen_start) * 1000
            if cancelled.is_set() or not llm_res or not llm_res.get("success"):
                return

            is_valid, cleaned_question, val_reason = validate_followup_output(
                data=llm_res.get("data"),
                original_question_text=orig_q_text,
                existing_followup_texts=prior_followups,
                app_config=cfg,
            )
            if cancelled.is_set() or not is_valid or not cleaned_question:
                logger.info("Follow-up rejected (%s) in %.1fms", val_reason, result_holder["gen_ms"])
                return

            with app_obj.app_context():
                if cancelled.is_set():
                    return
                fu = FollowUp(
                    session_id=session_id,
                    answer_id=answer_id,
                    question_text=cleaned_question,
                )
                db.session.add(fu)
                db.session.commit()
                result_holder["followup_id"] = fu.id
        except Exception as exc:
            logger.warning("Background follow-up worker failed safely: %s", exc)
        finally:
            done_event.set()

    worker = threading.Thread(target=_worker, daemon=True, name=f"followup-{session_id}-{answer_id}")
    worker.start()

    finished_in_time = done_event.wait(timeout=max(0.05, budget))
    if not finished_in_time:
        cancelled.set()
        total_ms = (time.monotonic() - t_total_start) * 1000
        logger.info(
            "Follow-up budget (%.2fs) exceeded for session=%s answer=%s (gate_ms=%.1f, total_ms=%.1f); advancing immediately.",
            budget, session_id, answer_id, gate_ms, total_ms,
        )
        return None

    total_ms = (time.monotonic() - t_total_start) * 1000
    fu_id = result_holder.get("followup_id")
    logger.info(
        "Follow-up completed session=%s answer=%s fu_id=%s gate_ms=%.1f gen_ms=%.1f total_ms=%.1f",
        session_id, answer_id, fu_id, gate_ms, result_holder["gen_ms"], total_ms,
    )
    if fu_id:
        return db.session.get(FollowUp, fu_id)
    return None
