"""
Comparison Summary & Narration Service (Stage 14, Step 9)
========================================================
Compares a student's scored interview session with their previous finished,
scored session of the SAME interview type and same user_id.

Principles:
  - Code computes EVERY number, delta, and comparison strictly in Python.
  - Pre-formatted display strings (1 decimal for scores and seconds; whole numbers
    for counts, WPM, percentages) are shared across template, prompt, and validator.
  - Deterministic template summary always works with Ollama off.
  - Optional local LLM narration receives ONLY numeric facts (zero student text),
    and every number + modality claim is strictly validated against facts.
  - Idempotent post-commit generation: stored once in session_comparisons and never
    regenerated on page refresh; old sessions generate template-only on first view.
"""

import json
import logging
import os
import re
import time
import zoneinfo
from datetime import timezone
from sqlalchemy.exc import IntegrityError

from config import Config
from app.extensions import db
from app.models import InterviewSession, SessionComparison, utc_now
from app.services.improvement_service import (
    VALID_DIMENSIONS,
    PROGRESS_NOISE_THRESHOLD,
    compute_session_dimension_averages,
)
from app.services.local_llm_service import is_available, generate_json
from app.services.speech_analysis import (
    is_unanswered_transcript,
    build_session_delivery_summary,
)

logger = logging.getLogger(__name__)

LOCAL_TIMEZONE = "Asia/Kolkata"

DISALLOWED_NARRATION_PATTERNS = [
    r"\bignore\s+(all\s+)?(previous|prior|above)\s+instructions\b",
    r"\bsystem\s+prompt\b",
    r"\bdeveloper\s+prompt\b",
    r"\bas\s+an\s+ai\b",
    r"</?student_answer",
    r"(^|\s)(system|assistant|user)\s*:",
]

CAMERA_TERMS_PATTERN = re.compile(
    r"\b(camera|webcam|eye\s+contact|head\s+steadiness|steadiness|smile|face\s+visible)\b",
    flags=re.IGNORECASE,
)

VOICE_DELIVERY_TERMS_PATTERN = re.compile(
    r"\b(words\s+per\s+minute|wpm|filler|fillers|longest\s+pause|pauses?|speaking\s+ratio|volume)\b",
    flags=re.IGNORECASE,
)


def load_comparison_prompt_template():
    """Loads the comparison narration prompt template from app/prompts/comparison_prompt.txt."""
    prompt_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "prompts",
        "comparison_prompt.txt",
    )
    with open(prompt_path, "r", encoding="utf-8") as f:
        return f.read()


def get_comparison_config(app_config=None):
    """Reads all Stage 14 Step 9 comparison settings from app_config or Config defaults."""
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
        "COMPARISON_NARRATION_ENABLED": bool(_get("COMPARISON_NARRATION_ENABLED")),
        "LOCAL_LLM_URL": str(_get("LOCAL_LLM_URL")).rstrip("/"),
        "LOCAL_LLM_MODEL": str(_get("LOCAL_LLM_MODEL")),
        "COMPARISON_TIMEOUT_SECONDS": float(_get("COMPARISON_TIMEOUT_SECONDS")),
        "COMPARISON_MAX_WORDS": int(_get("COMPARISON_MAX_WORDS")),
        "COMPARISON_MAX_TOKENS": int(_get("COMPARISON_MAX_TOKENS")),
        "COMPARISON_TEMPERATURE": float(_get("COMPARISON_TEMPERATURE")),
        "COMPARISON_WPM_NOISE_THRESHOLD": float(_get("COMPARISON_WPM_NOISE_THRESHOLD")),
        "COMPARISON_PCT_NOISE_THRESHOLD": float(_get("COMPARISON_PCT_NOISE_THRESHOLD")),
        "COMPARISON_PAUSE_NOISE_SEC": float(_get("COMPARISON_PAUSE_NOISE_SEC")),
        "COMPARISON_FILLER_NOISE_THRESHOLD": float(_get("COMPARISON_FILLER_NOISE_THRESHOLD")),
        "FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS": float(_get("FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS")),
    }


def _format_local_date(dt):
    """Formats a UTC datetime as 'DD Mon YYYY' in Asia/Kolkata timezone."""
    if not dt:
        return "an earlier date"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(zoneinfo.ZoneInfo(LOCAL_TIMEZONE))
    return local_dt.strftime("%d %b %Y").lstrip("0")


def _fmt_score(val):
    return f"{round(float(val), 1):.1f}"


def _fmt_signed_score(delta):
    rounded = round(float(delta), 1)
    if rounded > 0:
        return f"+{rounded:.1f}"
    return f"{rounded:.1f}"


def _fmt_int(val):
    return str(int(round(float(val))))


def _fmt_signed_int(delta):
    rounded = int(round(float(delta)))
    if rounded > 0:
        return f"+{rounded}"
    return str(rounded)


def _answered_real_answers(session_obj):
    """Returns non-unanswered answers for a session."""
    return [
        a for a in (session_obj.answers or [])
        if not is_unanswered_transcript(a.transcript)
    ]


def _classify_delta(delta, noise_threshold):
    if abs(delta) < noise_threshold:
        return "about the same"
    return "improved" if delta > 0 else "declined"


def _compute_voice_transcript_averages(real_answers):
    """Computes average WPM and average fillers per answered voice question."""
    wpm_vals = [
        a.words_per_minute
        for a in real_answers
        if a.input_method == "voice" and a.words_per_minute is not None
    ]
    filler_vals = [
        a.filler_count
        for a in real_answers
        if a.input_method == "voice"
        and a.words_per_minute is not None
        and a.filler_count is not None
    ]
    avg_wpm = (sum(wpm_vals) / float(len(wpm_vals))) if wpm_vals else None
    avg_fillers = (sum(filler_vals) / float(len(filler_vals))) if filler_vals else None
    return avg_wpm, avg_fillers


def _make_metric_pair(prev_val, curr_val, noise_threshold, decimals=0, unit=""):
    """Creates a standardized pre-formatted comparison dict for a numeric metric."""
    if prev_val is None or curr_val is None:
        return None
    if decimals == 0:
        p_num = int(round(float(prev_val)))
        c_num = int(round(float(curr_val)))
        d_num = c_num - p_num
        p_str = str(p_num)
        c_str = str(c_num)
        d_str = _fmt_signed_int(d_num)
        abs_str = str(abs(d_num))
    else:
        p_num = round(float(prev_val), decimals)
        c_num = round(float(curr_val), decimals)
        d_num = round(c_num - p_num, decimals)
        p_str = f"{p_num:.{decimals}f}"
        c_str = f"{c_num:.{decimals}f}"
        d_str = _fmt_signed_score(d_num)
        abs_str = f"{abs(d_num):.{decimals}f}"

    return {
        "previous": p_str,
        "current": c_str,
        "delta": d_str,
        "abs_delta": abs_str,
        "delta_num": d_num,
        "status": _classify_delta(d_num, noise_threshold),
        "unit": unit,
    }


def _find_previous_eligible_session(session_obj):
    """
    Finds the same student's latest previous finished & scored session
    of the exact same interview type AND target_role, having at least 1 real (non-unanswered) answer.
    """
    role_filter = (
        InterviewSession.target_role == session_obj.target_role
        if session_obj.target_role
        else InterviewSession.target_role.is_(None)
    )
    candidates = (
        InterviewSession.query.filter(
            InterviewSession.user_id == session_obj.user_id,
            InterviewSession.id < session_obj.id,
            InterviewSession.interview_type == session_obj.interview_type,
            role_filter,
            InterviewSession.ended_at.isnot(None),
            InterviewSession.overall_score.isnot(None),
        )
        .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
        .all()
    )
    for cand in candidates:
        if len(_answered_real_answers(cand)) > 0:
            return cand
    return None


def build_comparison_facts(current_session, previous_session=None, app_config=None):
    """
    Pure comparison facts builder.
    Checks eligibility and computes all numeric comparisons strictly in code.
    """
    cfg = get_comparison_config(app_config)
    raw_type = (current_session.interview_type or "").strip()
    if current_session.target_role:
        from app.services.role_service import get_role_display_name
        display_type = get_role_display_name(current_session.target_role)
    else:
        display_type = "HR" if raw_type.lower() == "hr" else raw_type.capitalize()

    curr_real = _answered_real_answers(current_session)
    if len(curr_real) == 0 or current_session.overall_score is None:
        return {
            "eligible": False,
            "reason": "no_current_answers",
            "message": f"Complete another {display_type} interview to see how you are progressing.",
        }

    prev_session = previous_session
    if prev_session is None:
        prev_session = _find_previous_eligible_session(current_session)
    elif (
        prev_session.user_id != current_session.user_id
        or (prev_session.interview_type or "").strip().lower() != raw_type.lower()
        or (prev_session.target_role or None) != (current_session.target_role or None)
        or prev_session.ended_at is None
        or prev_session.overall_score is None
    ):
        prev_session = None

    if not prev_session:
        return {
            "eligible": False,
            "reason": "no_previous_session",
            "message": f"Complete another {display_type} interview to see how you are progressing.",
        }

    prev_real = _answered_real_answers(prev_session)
    if len(prev_real) == 0:
        return {
            "eligible": False,
            "reason": "no_previous_answers",
            "message": f"Complete another {display_type} interview to see how you are progressing.",
        }

    # Active dimensions for this interview type (4 for HR/Behavioral, 5 for Technical)
    active_dims = list(VALID_DIMENSIONS)
    if raw_type.lower() in ("hr", "behavioral") and "technical_accuracy" in active_dims:
        active_dims.remove("technical_accuracy")

    curr_avgs = compute_session_dimension_averages(current_session)
    prev_avgs = compute_session_dimension_averages(prev_session)

    dim_items = []
    for dim in active_dims:
        p_val = round(float(prev_avgs.get(dim, 0.0)), 1)
        c_val = round(float(curr_avgs.get(dim, 0.0)), 1)
        d_val = round(c_val - p_val, 1)
        dim_items.append({
            "name": dim,
            "label": dim.replace("_", " ").capitalize(),
            "previous": _fmt_score(p_val),
            "current": _fmt_score(c_val),
            "delta": _fmt_signed_score(d_val),
            "abs_delta": _fmt_score(abs(d_val)),
            "delta_num": d_val,
            "status": _classify_delta(d_val, PROGRESS_NOISE_THRESHOLD),
        })

    improved_dims = [d for d in dim_items if d["status"] == "improved"]
    declined_dims = [d for d in dim_items if d["status"] == "declined"]
    stable_dims = [d for d in dim_items if d["status"] == "about the same"]

    biggest_improvement = (
        max(improved_dims, key=lambda d: d["delta_num"]) if improved_dims else None
    )
    biggest_drop = (
        min(declined_dims, key=lambda d: d["delta_num"]) if declined_dims else None
    )
    stable_highlight = (
        min(stable_dims, key=lambda d: abs(d["delta_num"])) if stable_dims else None
    )

    overall_pair = _make_metric_pair(
        prev_session.overall_score,
        current_session.overall_score,
        PROGRESS_NOISE_THRESHOLD,
        decimals=1,
        unit="/10",
    )

    # Delivery & non-verbal comparisons (ONLY when BOTH sessions have valid data)
    prev_wpm, prev_fillers = _compute_voice_transcript_averages(prev_real)
    curr_wpm, curr_fillers = _compute_voice_transcript_averages(curr_real)
    prev_deliv = build_session_delivery_summary(prev_real, app_config=cfg)
    curr_deliv = build_session_delivery_summary(curr_real, app_config=cfg)

    delivery = {}
    wpm_pair = _make_metric_pair(
        prev_wpm, curr_wpm, cfg["COMPARISON_WPM_NOISE_THRESHOLD"], decimals=0, unit=" WPM"
    )
    if wpm_pair:
        delivery["wpm"] = wpm_pair

    filler_pair = _make_metric_pair(
        prev_fillers,
        curr_fillers,
        cfg["COMPARISON_FILLER_NOISE_THRESHOLD"],
        decimals=0,
        unit=" per answer",
    )
    if filler_pair:
        delivery["avg_fillers_per_answer"] = filler_pair

    speaking_pair = _make_metric_pair(
        prev_deliv.get("speaking_time_pct"),
        curr_deliv.get("speaking_time_pct"),
        cfg["COMPARISON_PCT_NOISE_THRESHOLD"],
        decimals=0,
        unit="%",
    )
    if speaking_pair:
        delivery["speaking_ratio_pct"] = speaking_pair

    pause_pair = _make_metric_pair(
        prev_deliv.get("longest_pause_sec"),
        curr_deliv.get("longest_pause_sec"),
        cfg["COMPARISON_PAUSE_NOISE_SEC"],
        decimals=1,
        unit="s",
    )
    if pause_pair:
        delivery["longest_pause_sec"] = pause_pair

    eye_pair = _make_metric_pair(
        prev_deliv.get("eye_contact_pct"),
        curr_deliv.get("eye_contact_pct"),
        cfg["COMPARISON_PCT_NOISE_THRESHOLD"],
        decimals=0,
        unit="%",
    )
    if eye_pair:
        delivery["eye_contact_pct"] = eye_pair

    steady_pair = _make_metric_pair(
        prev_deliv.get("head_steadiness"),
        curr_deliv.get("head_steadiness"),
        cfg["COMPARISON_PCT_NOISE_THRESHOLD"],
        decimals=0,
        unit="/100",
    )
    if steady_pair:
        delivery["head_steadiness"] = steady_pair

    has_voice_delivery = any(
        k in delivery for k in ("wpm", "avg_fillers_per_answer", "speaking_ratio_pct", "longest_pause_sec")
    )
    has_camera_delivery = any(k in delivery for k in ("eye_contact_pct", "head_steadiness"))

    prev_date_str = _format_local_date(prev_session.ended_at or prev_session.started_at)

    # Explicit set of allowed exact numeric strings for narration validation
    allowed_nums = {
        str(len(curr_real)),
        str(len(prev_real)),
        _fmt_score(PROGRESS_NOISE_THRESHOLD),
        "10",
        overall_pair["previous"],
        overall_pair["current"],
        overall_pair["abs_delta"],
    }
    for date_num in re.findall(r"\d+", prev_date_str):
        allowed_nums.add(date_num)

    for d in dim_items:
        allowed_nums.add(d["previous"])
        allowed_nums.add(d["current"])
        allowed_nums.add(d["abs_delta"])

    for key, pair in delivery.items():
        allowed_nums.add(pair["previous"])
        allowed_nums.add(pair["current"])
        allowed_nums.add(pair["abs_delta"])
        if key == "head_steadiness":
            allowed_nums.add("100")

    return {
        "eligible": True,
        "interview_type": display_type,
        "previous_session_id": prev_session.id,
        "previous_session_date": prev_date_str,
        "previous_answered_count": str(len(prev_real)),
        "current_answered_count": str(len(curr_real)),
        "noise_threshold": _fmt_score(PROGRESS_NOISE_THRESHOLD),
        "overall_score": overall_pair,
        "dimensions": dim_items,
        "biggest_improvement": biggest_improvement,
        "biggest_drop": biggest_drop,
        "stable_highlight": stable_highlight,
        "delivery": delivery,
        "has_voice_delivery": has_voice_delivery,
        "has_camera_delivery": has_camera_delivery,
        "allowed_numbers": sorted(allowed_nums),
    }


def render_template_comparison(facts):
    """
    Deterministic 2-to-4 sentence summary built strictly from the pre-formatted facts dictionary.
    Works 100% offline with Ollama disabled.
    """
    if not facts or not facts.get("eligible"):
        return ""

    ov = facts["overall_score"]
    if ov["status"] == "improved":
        ov_phrase = f"rose from {ov['previous']} to {ov['current']} out of 10 ({ov['delta']})"
    elif ov["status"] == "declined":
        ov_phrase = f"dipped from {ov['previous']} to {ov['current']} out of 10 ({ov['delta']})"
    else:
        ov_phrase = f"stayed about the same ({ov['previous']} vs {ov['current']} out of 10)"

    sentences = [
        (
            f"Compared with your {facts['interview_type']} interview on {facts['previous_session_date']} "
            f"({facts['previous_answered_count']} vs {facts['current_answered_count']} answered questions), "
            f"your overall score {ov_phrase}."
        )
    ]

    imp = facts.get("biggest_improvement")
    drop = facts.get("biggest_drop")
    stable = facts.get("stable_highlight")

    if imp and drop:
        sentences.append(
            f"Your biggest improvement was in {imp['label']} ({imp['previous']} to {imp['current']}), "
            f"while {drop['label']} slipped ({drop['previous']} to {drop['current']})."
        )
    elif imp and stable:
        sentences.append(
            f"Your biggest improvement was in {imp['label']} ({imp['previous']} to {imp['current']}), "
            f"and {stable['label']} remained about the same ({stable['previous']} to {stable['current']})."
        )
    elif imp:
        sentences.append(
            f"Your biggest improvement was in {imp['label']} ({imp['previous']} to {imp['current']})."
        )
    elif drop:
        sentences.append(
            f"{drop['label']} had the largest drop ({drop['previous']} to {drop['current']})."
        )
    elif stable:
        sentences.append(
            f"All rubric dimensions stayed about the same, including {stable['label']} ({stable['previous']} to {stable['current']})."
        )

    # Add one fair per-answer / session-average delivery observation if available
    delivery = facts.get("delivery") or {}
    delivery_sentence = None
    if "eye_contact_pct" in delivery:
        ec = delivery["eye_contact_pct"]
        if ec["status"] == "improved":
            delivery_sentence = f"Estimated eye contact improved from {ec['previous']}% to {ec['current']}%."
        elif ec["status"] == "declined":
            delivery_sentence = f"Estimated eye contact moved from {ec['previous']}% to {ec['current']}%."
        else:
            delivery_sentence = f"Estimated eye contact stayed about the same ({ec['previous']}% vs {ec['current']}%)."
    elif "wpm" in delivery:
        wpm = delivery["wpm"]
        if wpm["status"] == "about the same":
            delivery_sentence = f"Your speaking pace stayed about the same at {wpm['current']} words per minute (vs {wpm['previous']})."
        else:
            delivery_sentence = f"Your average speaking pace shifted from {wpm['previous']} to {wpm['current']} words per minute."
    elif "avg_fillers_per_answer" in delivery:
        fl = delivery["avg_fillers_per_answer"]
        if fl["status"] == "about the same":
            delivery_sentence = f"Average filler words per answered question stayed about the same ({fl['previous']} vs {fl['current']})."
        else:
            delivery_sentence = f"Average filler words per answered question moved from {fl['previous']} to {fl['current']}."
    elif "speaking_ratio_pct" in delivery:
        sr = delivery["speaking_ratio_pct"]
        delivery_sentence = f"Estimated speaking time ratio moved from {sr['previous']}% to {sr['current']}%."
    elif "longest_pause_sec" in delivery:
        lp = delivery["longest_pause_sec"]
        delivery_sentence = f"Your average longest pause went from {lp['previous']}s to {lp['current']}s."
    elif "head_steadiness" in delivery:
        hs = delivery["head_steadiness"]
        delivery_sentence = f"Estimated head steadiness went from {hs['previous']} to {hs['current']} out of 100."

    if delivery_sentence:
        sentences.append(delivery_sentence)

    return " ".join(sentences)


def validate_narration_output(data, facts, app_config=None):
    """
    Validates local LLM comparison narration JSON strictly against `facts`:
      - Valid dict with non-empty string 'summary'
      - Word count <= COMPARISON_MAX_WORDS
      - Every number token in 'summary' matches an exact pre-formatted value in facts['allowed_numbers']
      - No camera/voice claims when the corresponding data is absent from facts
      - No instruction, delimiter, or role-marker text

    Returns:
      (is_valid: bool, cleaned_summary: str | None, reason: str)
    """
    cfg = get_comparison_config(app_config)

    if not isinstance(data, dict) or "summary" not in data:
        return False, None, "missing_summary_key"

    raw = data.get("summary")
    if not isinstance(raw, str):
        return False, None, "non_string_summary"

    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return False, None, "empty_summary"

    words = cleaned.split()
    if len(words) < 8 or len(words) > cfg["COMPARISON_MAX_WORDS"]:
        return False, None, "word_count_out_of_range"

    for pattern in DISALLOWED_NARRATION_PATTERNS:
        if re.search(pattern, cleaned, flags=re.IGNORECASE):
            return False, None, "disallowed_instruction_or_role_text"

    # Reject hallucinated claims when delivery modality is absent
    if not facts.get("has_camera_delivery") and CAMERA_TERMS_PATTERN.search(cleaned):
        return False, None, "unbacked_camera_claim"
    if not facts.get("has_voice_delivery") and VOICE_DELIVERY_TERMS_PATTERN.search(cleaned):
        return False, None, "unbacked_voice_claim"

    # Number grounding: every numeric token in the summary must appear in facts['allowed_numbers']
    allowed = set(facts.get("allowed_numbers") or [])
    found_numbers = re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", cleaned)
    for num_tok in found_numbers:
        if num_tok not in allowed:
            return False, None, f"invented_number:{num_tok}"

    return True, cleaned, "ok"


def _prompt_facts_payload(facts):
    """Builds a compact JSON-serializable view of facts for the local LLM prompt."""
    return {
        "interview_type": facts["interview_type"],
        "previous_session_date": facts["previous_session_date"],
        "previous_answered_count": facts["previous_answered_count"],
        "current_answered_count": facts["current_answered_count"],
        "noise_threshold": facts["noise_threshold"],
        "overall_score": {
            "previous": facts["overall_score"]["previous"],
            "current": facts["overall_score"]["current"],
            "delta": facts["overall_score"]["delta"],
            "status": facts["overall_score"]["status"],
        },
        "dimensions": [
            {
                "label": d["label"],
                "previous": d["previous"],
                "current": d["current"],
                "delta": d["delta"],
                "status": d["status"],
            }
            for d in facts["dimensions"]
        ],
        "delivery": {
            k: {
                "previous": v["previous"],
                "current": v["current"],
                "delta": v["delta"],
                "status": v["status"],
                "unit": v["unit"],
            }
            for k, v in (facts.get("delivery") or {}).items()
        },
        "has_voice_delivery": facts["has_voice_delivery"],
        "has_camera_delivery": facts["has_camera_delivery"],
    }


def generate_session_comparison(
    session_obj,
    allow_narration=True,
    app_config=None,
    availability_fn=None,
    generate_fn=None,
):
    """
    Generates and persists a SessionComparison row once for a scored session.
    - Idempotent: returns existing row if already created (page refresh never regenerates).
    - Runs template fallback when COMPARISON_NARRATION_ENABLED is False, when
      allow_narration=False (e.g. old historical session on first report view),
      or when the local LLM is unavailable/times out/fails validation.
    - Never raises into scoring or report view.
    """
    if not session_obj or not session_obj.id:
        return None

    existing = SessionComparison.query.filter_by(session_id=session_obj.id).first()
    if existing:
        return existing

    cfg = get_comparison_config(app_config)
    facts = build_comparison_facts(session_obj, app_config=cfg)
    if not facts.get("eligible"):
        return None

    summary_text = render_template_comparison(facts)
    source = "template"

    if allow_narration and cfg["COMPARISON_NARRATION_ENABLED"]:
        t0 = time.perf_counter()
        try:
            check_fn = availability_fn or is_available
            health = check_fn(
                base_url=cfg["LOCAL_LLM_URL"],
                model_name=cfg["LOCAL_LLM_MODEL"],
                timeout_seconds=cfg["FOLLOWUP_HEALTHCHECK_TIMEOUT_SECONDS"],
            )
            if health and health.get("available"):
                template = load_comparison_prompt_template()
                prompt = template.format(
                    noise_threshold=facts["noise_threshold"],
                    max_words=cfg["COMPARISON_MAX_WORDS"],
                    facts_json=json.dumps(_prompt_facts_payload(facts), indent=2),
                )
                llm_call = generate_fn or generate_json
                llm_res = llm_call(
                    prompt=prompt,
                    base_url=cfg["LOCAL_LLM_URL"],
                    model_name=cfg["LOCAL_LLM_MODEL"],
                    timeout_seconds=cfg["COMPARISON_TIMEOUT_SECONDS"],
                    max_tokens=cfg["COMPARISON_MAX_TOKENS"],
                    temperature=cfg["COMPARISON_TEMPERATURE"],
                )
                if llm_res and llm_res.get("success"):
                    is_valid, cleaned, val_reason = validate_narration_output(
                        llm_res.get("data"),
                        facts,
                        app_config=cfg,
                    )
                    if is_valid and cleaned:
                        summary_text = cleaned
                        source = "local_model"
                    else:
                        logger.info("Comparison narration rejected (%s); using template.", val_reason)
        except Exception as exc:
            logger.warning("Comparison narration failed safely (%s); using template.", exc)
        finally:
            elapsed = time.perf_counter() - t0
            logger.info(
                "Comparison narration step took %.2fs (source=%s) for session %s",
                elapsed,
                source,
                session_obj.id,
            )

    comp = SessionComparison(
        session_id=session_obj.id,
        previous_session_id=facts["previous_session_id"],
        summary_text=summary_text,
        source=source,
        created_at=utc_now(),
    )
    try:
        db.session.add(comp)
        db.session.commit()
        return comp
    except IntegrityError:
        db.session.rollback()
        return SessionComparison.query.filter_by(session_id=session_obj.id).first()
