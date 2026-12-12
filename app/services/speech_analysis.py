"""
Speech Delivery Analysis Service
=================================
Analyzes acoustic and delivery characteristics for voice-transcribed answers:
  1. Words per minute (pace)
  2. Spoken filler words count and breakdown
  3. Rule-based delivery score feeding into the Communication rubric dimension

Principles:
  - Transparent, rule-based heuristics that are easy to explain in a BCA viva.
  - Safe defaults: short answers (< 20 words) and typed answers are NEVER penalized.
"""

import json
import math
import re

from config import Config

MAX_METRICS_JSON_BYTES = 2048

# Standard list of verbal fillers for campus mock interview evaluation
# ("like", "actually", "kind of", "sort of" are excluded because they are frequently standard lexical words)
FILLER_WORDS = [
    "um",
    "uh",
    "umm",
    "er",
    "ah",
    "you know",
    "i mean",
    "basically",
]

# Minimum transcript length (in words) required to reliably compute pace and filler metrics
MIN_WORDS_FOR_METRICS = 20

# Sentinel transcript recorded when a question times out with no speech (Stage 13)
UNANSWERED_TRANSCRIPT = "[Unanswered - no speech detected]"


def is_unanswered_transcript(transcript):
    """
    Returns True when a transcript is the unanswered no-speech sentinel.
    Unanswered questions must never be counted as real speech in WPM, fillers, or word counts.
    """
    if not transcript or not isinstance(transcript, str):
        return False
    return transcript.strip() == UNANSWERED_TRANSCRIPT

# Pace thresholds (approximate words per minute)
IDEAL_WPM_MIN = 110
IDEAL_WPM_MAX = 160
SLOW_WPM_THRESHOLD = 80
FAST_WPM_THRESHOLD = 190

# Maximum acceptable fillers per 100 words before penalty applies
MAX_FILLERS_PER_100_WORDS = 5.0

# Maximum penalty caps to prevent over-penalizing
MAX_PAUSE_PENALTY = 3
MAX_FILLER_PENALTY = 3


def round_half_up(val):
    """
    Standard round-half-up rounding for scores (e.g. 4.5 -> 5, 5.5 -> 6).
    Python's built-in round() uses round-half-to-even, so this helper ensures
    consistent and intuitive rounding for grading.
    """
    return int(val + 0.5)


def words_per_minute(transcript, duration_ms):
    """
    Calculates speaking pace in words per minute (WPM).
    Returns None if:
      - duration is missing or < 5000 ms (under 5 seconds)
      - transcript is empty or has fewer than MIN_WORDS_FOR_METRICS (20 words)
    """
    if not transcript or not isinstance(transcript, str) or is_unanswered_transcript(transcript):
        return None

    if duration_ms is None or not isinstance(duration_ms, (int, float)) or duration_ms < 5000:
        return None

    words = transcript.strip().split()
    if len(words) < MIN_WORDS_FOR_METRICS:
        return None

    minutes = duration_ms / 60000.0
    if minutes <= 0:
        return None

    return round(len(words) / minutes, 1)


def count_fillers(transcript):
    """
    Counts verbal filler phrases in the transcript using whole-word boundary regex.
    Case-insensitive matching ensures words like "Likely" or "Summer" are NOT counted as "like" or "um".
    
    Returns:
      (total_count: int, breakdown: dict[str, int])
    """
    if not transcript or not isinstance(transcript, str) or is_unanswered_transcript(transcript):
        return 0, {}

    breakdown = {}
    total_count = 0

    for phrase in FILLER_WORDS:
        # Match multi-word phrases with flexible whitespace and whole-word boundaries
        parts = [re.escape(p) for p in phrase.split()]
        pattern = r"\b" + r"\s+".join(parts) + r"\b"
        matches = re.findall(pattern, transcript, flags=re.IGNORECASE)
        count = len(matches)
        if count > 0:
            breakdown[phrase] = count
            total_count += count

    return total_count, breakdown


def delivery_score(wpm, fillers_per_100_words, long_pauses):
    """
    Computes a rule-based speech delivery score from 1 to 10.
    
    Rubric Rules:
      - Starts at a baseline of 10.
      - Pace:
          - If wpm is None: no penalty (pace skipped).
          - Ideal (110 <= wpm <= 160): no penalty.
          - Slightly slow (80 <= wpm < 110) or fast (160 < wpm <= 190): -1 point.
          - Very slow (< 80) or very fast (> 190): -2 points.
      - Fillers:
          - If fillers_per_100_words > 5.0: deduct 1 point for every 2 excess fillers, capped at -3.
      - Long pauses:
          - Deduct 1 point per long pause (gaps > 3s), capped at -3.
      - Final score clamped strictly between 1 and 10.
    """
    score = 10

    # 1. Pace Penalty
    if wpm is not None:
        if wpm < SLOW_WPM_THRESHOLD or wpm > FAST_WPM_THRESHOLD:
            score -= 2
        elif (SLOW_WPM_THRESHOLD <= wpm < IDEAL_WPM_MIN) or (IDEAL_WPM_MAX < wpm <= FAST_WPM_THRESHOLD):
            score -= 1

    # 2. Filler Penalty
    if fillers_per_100_words is not None and fillers_per_100_words > MAX_FILLERS_PER_100_WORDS:
        excess = fillers_per_100_words - MAX_FILLERS_PER_100_WORDS
        penalty = min(MAX_FILLER_PENALTY, int(excess / 2.0) + 1)
        score -= penalty

    # 3. Long Pause Penalty
    if long_pauses is not None and long_pauses > 0:
        pause_penalty = min(MAX_PAUSE_PENALTY, int(long_pauses))
        score -= pause_penalty

    # Clamp between 1 and 10
    return max(1, min(10, score))


def _valid_finite_float(val, min_val, max_val, decimals=4):
    """Validates a strictly numeric finite float within [min_val, max_val]."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f) or f < min_val or f > max_val:
        return None
    return round(f, decimals)


def parse_answer_metrics_json(raw_json):
    """
    Strictly parses and range-checks the browser's per-answer delivery/camera
    metrics JSON payload (Stage 13, Step 5).
    Returns a clean dict ready to populate AnswerMetrics, or None if missing/malformed.
    Never raises exceptions or rejects the student's answer.
    """
    if not raw_json or not isinstance(raw_json, str):
        return None
    trimmed = raw_json.strip()
    if not trimmed or len(trimmed) > MAX_METRICS_JSON_BYTES:
        return None

    try:
        data = json.loads(trimmed)
    except (ValueError, TypeError):
        return None

    if not isinstance(data, dict):
        return None

    audio_used = data.get("audio_used") is True
    camera_used = data.get("camera_used") is True

    if audio_used:
        avg_volume = _valid_finite_float(data.get("avg_volume"), 0.0, 1.0, 4)
        volume_variation = _valid_finite_float(data.get("volume_variation"), 0.0, 1.0, 4)
        longest_pause_sec = _valid_finite_float(data.get("longest_pause_sec"), 0.0, 600.0, 2)
        speaking_time_ratio = _valid_finite_float(data.get("speaking_time_ratio"), 0.0, 1.0, 4)
        if (
            avg_volume is None
            and volume_variation is None
            and longest_pause_sec is None
            and speaking_time_ratio is None
        ):
            audio_used = False
    else:
        avg_volume = None
        volume_variation = None
        longest_pause_sec = None
        speaking_time_ratio = None

    if camera_used:
        face_visible_pct = _valid_finite_float(data.get("face_visible_pct"), 0.0, 100.0, 1)
        eye_contact_pct = _valid_finite_float(data.get("eye_contact_pct"), 0.0, 100.0, 1)
        head_steadiness = _valid_finite_float(data.get("head_steadiness"), 0.0, 100.0, 1)
        smile_pct = _valid_finite_float(data.get("smile_pct"), 0.0, 100.0, 1)
        if (
            face_visible_pct is None
            and eye_contact_pct is None
            and head_steadiness is None
            and smile_pct is None
        ):
            camera_used = False
    else:
        face_visible_pct = None
        eye_contact_pct = None
        head_steadiness = None
        smile_pct = None

    if not audio_used and not camera_used:
        return None

    return {
        "audio_used": audio_used,
        "avg_volume": avg_volume,
        "volume_variation": volume_variation,
        "longest_pause_sec": longest_pause_sec,
        "speaking_time_ratio": speaking_time_ratio,
        "camera_used": camera_used,
        "face_visible_pct": face_visible_pct,
        "eye_contact_pct": eye_contact_pct,
        "head_steadiness": head_steadiness,
        "smile_pct": smile_pct,
    }


def _avg_attr(metrics_list, attr, decimals=1):
    """Computes arithmetic mean of non-None values for an attribute."""
    vals = [getattr(m, attr) for m in metrics_list if getattr(m, attr) is not None]
    if not vals:
        return None
    return round(sum(vals) / float(len(vals)), decimals)


def build_session_delivery_summary(answers, app_config=None):
    """
    Aggregates AnswerMetrics across answered questions (excluding unanswered answers)
    for the report page 'Delivery and Non-verbal' card and generates rule-based tips
    using thresholds from config.py. Feedback only; never affects scores.
    """
    cfg = app_config or {}

    def _cfg(key):
        return cfg[key] if key in cfg else getattr(Config, key)

    answered_metrics = [
        a.metrics
        for a in (answers or [])
        if not is_unanswered_transcript(a.transcript) and getattr(a, "metrics", None) is not None
    ]

    audio_rows = [m for m in answered_metrics if m.audio_used]
    camera_rows = [m for m in answered_metrics if m.camera_used]

    avg_volume = _avg_attr(audio_rows, "avg_volume", 3)
    volume_variation = _avg_attr(audio_rows, "volume_variation", 3)
    longest_pause_sec = _avg_attr(audio_rows, "longest_pause_sec", 2)
    speaking_time_ratio = _avg_attr(audio_rows, "speaking_time_ratio", 3)
    speaking_time_pct = (
        round(speaking_time_ratio * 100.0, 1) if speaking_time_ratio is not None else None
    )

    face_visible_pct = _avg_attr(camera_rows, "face_visible_pct", 1)
    eye_contact_pct = _avg_attr(camera_rows, "eye_contact_pct", 1)
    head_steadiness = _avg_attr(camera_rows, "head_steadiness", 1)
    smile_pct = _avg_attr(camera_rows, "smile_pct", 1)

    has_audio = len(audio_rows) > 0 and any(
        v is not None for v in (avg_volume, volume_variation, longest_pause_sec, speaking_time_ratio)
    )
    has_camera = len(camera_rows) > 0 and face_visible_pct is not None

    tips = []
    if has_camera:
        if eye_contact_pct is not None and eye_contact_pct < float(_cfg("METRICS_LOW_EYE_CONTACT_PCT")):
            tips.append(
                f"Estimated eye contact averaged {eye_contact_pct}%. Looking near the camera lens while explaining key points helps project confidence."
            )
        if face_visible_pct is not None and face_visible_pct < float(_cfg("METRICS_LOW_FACE_VISIBLE_PCT")):
            tips.append(
                f"Your face was visible in {face_visible_pct}% of sampled frames. Try centering yourself in front of the webcam with even front lighting."
            )
        if head_steadiness is not None and head_steadiness < float(_cfg("METRICS_LOW_HEAD_STEADINESS")):
            tips.append(
                f"Head steadiness was {head_steadiness}/100. Keeping a calm, steady posture can reduce distracting movement."
            )

    if has_audio:
        if volume_variation is not None and volume_variation < float(_cfg("METRICS_FLAT_VOLUME_VARIATION")):
            tips.append(
                "Your vocal volume variation was relatively flat. Emphasizing important keywords can make your delivery more engaging."
            )
        if longest_pause_sec is not None and longest_pause_sec >= float(_cfg("METRICS_LONG_PAUSE_SEC_THRESHOLD")):
            tips.append(
                f"Average longest pause was {longest_pause_sec}s. Using short bridging phrases can make thinking pauses feel smoother."
            )
        if speaking_time_ratio is not None and speaking_time_ratio < float(_cfg("METRICS_LOW_SPEAKING_RATIO")):
            tips.append(
                f"Active speaking covered {speaking_time_pct}% of listening time. Aim for steady, continuous explanations."
            )

    return {
        "has_any_metrics": has_audio or has_camera,
        "has_audio_metrics": has_audio,
        "has_camera_metrics": has_camera,
        "avg_volume": avg_volume,
        "volume_variation": volume_variation,
        "longest_pause_sec": longest_pause_sec,
        "speaking_time_ratio": speaking_time_ratio,
        "speaking_time_pct": speaking_time_pct,
        "face_visible_pct": face_visible_pct,
        "eye_contact_pct": eye_contact_pct,
        "head_steadiness": head_steadiness,
        "smile_pct": smile_pct,
        "tips": tips,
    }

