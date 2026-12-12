"""
Adaptive Question Selection Service
===================================
Selects tailored questions for an interview session based on the student's
cumulative SkillProfile across the 5 rubric dimensions.

Principles:
  - Explainable heuristic rules designed for a BCA final year viva defense.
  - Cold Start: If the student has no prior evaluation history, behaves like
    fixed mode and logs "No history yet, random choice".
  - Weakest Dimension Focus: Targets weakest dimension (lowest running average),
    second-weakest, and reserves variety questions.
  - Domain Integrity: technical_accuracy is excluded from candidate weakest
    dimensions for HR and Behavioral interview sessions.
  - Difficulty Pacing: 70% main difficulty and 30% adjacent difficulty based
    on student's cumulative average.
  - Anti-Repetition: Excludes questions from student's last 3 completed sessions
    unless the question bank lacks sufficient alternatives.
  - No within-session duplicates: Reuses pick_questions to ensure distinct IDs.
"""

import math
import random
from flask import current_app, has_app_context
from sqlalchemy import func
from config import Config
from app.extensions import db
from app.models import Question, InterviewSession, SkillProfile, QuestionSelectionLog, utc_now
from app.services.question_service import pick_questions
from app.services.resume_storage_service import get_active_resume_questions

# Difficulty thresholds based on student overall average (1 to 10 scale)
DIFF_THRESHOLD_LOW = 4.0      # Overall average < 4.0: mostly easy
DIFF_THRESHOLD_HIGH = 7.0     # Overall average >= 7.0: includes hard questions

# Proportions of main vs adjacent difficulty
RATIO_MAIN_DIFFICULTY = 0.7       # 70% from primary difficulty
RATIO_ADJACENT_DIFFICULTY = 0.3   # 30% from adjacent difficulty

# The 5 standard rubric dimensions
ALL_DIMENSIONS = [
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
]


def determine_session_mode(user, requested_mode=None, allow_choice=True):
    """
    Determines whether an interview session is 'adaptive' or 'fixed'.
    - If allow_choice is True and requested_mode is valid ('adaptive' or 'fixed'), uses student selection.
    - If allow_choice is False (e.g. research evaluation comparing modes), assigns deterministically:
        even user.id -> 'adaptive'
        odd user.id  -> 'fixed'
    """
    if allow_choice and requested_mode in ("adaptive", "fixed"):
        return requested_mode

    # Deterministic A/B assignment by student ID
    if user and user.id is not None:
        return "adaptive" if (user.id % 2 == 0) else "fixed"

    return "adaptive"


def compute_slot_allocation(count):
    """
    Calculates exact question slot distribution:
    - weakest_count = ceil(count / 2)
    - second_count = floor(count / 4)
    - variety_count = count - (weakest_count + second_count)
    
    Guarantees at least 1 variety question so no session is single-dimension:
    reduces second-weakest slots first, then weakest slots if needed.
    """
    if count <= 0:
        return 0, 0, 0

    weakest_count = math.ceil(count / 2.0)
    second_count = math.floor(count / 4.0)
    variety_count = count - (weakest_count + second_count)

    # Ensure at least 1 variety slot
    while variety_count < 1:
        if second_count > 0:
            second_count -= 1
        elif weakest_count > 1:
            weakest_count -= 1
        variety_count = count - (weakest_count + second_count)

    return weakest_count, second_count, variety_count


def get_recent_question_ids(user_id, num_sessions=3):
    """
    Retrieves all question IDs answered in the student's last N finished
    sessions (where ended_at is set).
    """
    if not user_id:
        return set()

    recent_sessions = (
        InterviewSession.query.filter(
            InterviewSession.user_id == user_id,
            InterviewSession.ended_at.isnot(None),
        )
        .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
        .limit(num_sessions)
        .all()
    )

    recent_q_ids = set()
    for s in recent_sessions:
        recent_q_ids.update(s.get_question_ids())
    return recent_q_ids


def get_student_profiles(user_id, interview_type):
    """
    Loads student's SkillProfile entries.
    Returns:
      (has_history: bool, overall_avg: float, ranked_dims: list[tuple[str, float]])
    Filters out 'technical_accuracy' for HR and behavioral interviews.
    """
    profiles = SkillProfile.query.filter_by(user_id=user_id).all()
    profiles_with_data = [p for p in profiles if p.count > 0]

    if not profiles_with_data:
        return False, 5.0, []

    overall_avg = round(
        sum(p.running_avg for p in profiles_with_data) / len(profiles_with_data), 2
    )

    # Candidate dimensions for weakness analysis
    candidate_dims = list(ALL_DIMENSIONS)
    if interview_type.strip().lower() in ("hr", "behavioral"):
        # Technical accuracy is irrelevant for HR and Behavioral rounds
        if "technical_accuracy" in candidate_dims:
            candidate_dims.remove("technical_accuracy")

    # Map existing averages; unattempted dimensions default to 0.0 (weakest)
    prof_map = {p.dimension.lower(): p.running_avg for p in profiles_with_data}
    dim_scores = []
    for dim in candidate_dims:
        score = prof_map.get(dim.lower(), 0.0)
        dim_scores.append((dim, score))

    # Sort ascending by running average (lowest = weakest)
    dim_scores.sort(key=lambda x: x[1])
    return True, overall_avg, dim_scores


def determine_difficulty_plan(count, overall_avg):
    """
    Creates a list of target difficulties of length `count`.
    - overall_avg < 4.0: 70% easy, 30% medium
    - 4.0 <= overall_avg < 7.0: 70% medium, 30% easy (or hard if overall_avg >= 5.5)
    - overall_avg >= 7.0: 70% hard, 30% medium
    """
    if overall_avg < DIFF_THRESHOLD_LOW:
        main_diff = "easy"
        adj_diff = "medium"
    elif overall_avg < DIFF_THRESHOLD_HIGH:
        main_diff = "medium"
        adj_diff = "hard" if overall_avg >= 5.5 else "easy"
    else:
        main_diff = "hard"
        adj_diff = "medium"

    main_count = round(count * RATIO_MAIN_DIFFICULTY)
    adj_count = count - main_count

    plan = [main_diff] * main_count + [adj_diff] * adj_count
    random.shuffle(plan)
    return plan


def pick_question_with_fallback(interview_type, target_dimension, target_difficulty, exclude_ids, role_slug=None):
    """
    Picks a single question targeting dimension and difficulty, with safe fallbacks:
    1. Target dimension + target difficulty (excluding recent questions)
    2. Target dimension + adjacent difficulties (excluding recent questions)
    3. Target dimension + any difficulty (excluding recent questions)
    4. Any question within the interview type (excluding recent questions)
    """
    diff_fallbacks = {
        "easy": ["easy", "medium", "hard"],
        "medium": ["medium", "easy", "hard"],
        "hard": ["hard", "medium", "easy"],
    }
    diff_order = diff_fallbacks.get(target_difficulty, ["medium", "easy", "hard"])

    # Attempt 1: Target dimension with progressive difficulty fallback
    for diff in diff_order:
        picked = pick_questions(
            interview_type=interview_type,
            count=1,
            exclude_ids=exclude_ids,
            target_dimension=target_dimension,
            difficulty=diff,
            role_slug=role_slug,
        )
        if picked:
            return picked[0]

    # Attempt 2: Target dimension with any difficulty
    picked = pick_questions(
        interview_type=interview_type,
        count=1,
        exclude_ids=exclude_ids,
        target_dimension=target_dimension,
        difficulty=None,
        role_slug=role_slug,
    )
    if picked:
        return picked[0]

    # Attempt 3: Any question within the interview type
    picked = pick_questions(
        interview_type=interview_type,
        count=1,
        exclude_ids=exclude_ids,
        target_dimension=None,
        difficulty=None,
        role_slug=role_slug,
    )
    if picked:
        return picked[0]

    return None


def select_adaptive_questions(user, interview_type, count, session, role_slug=None, start_position=1):
    """
    Orchestrates adaptive question selection:
    1. Checks student history (Cold start vs ongoing).
    2. Identifies weakest and second-weakest dimensions.
    3. Allocates question slots (weakest, second-weakest, variety).
    4. Computes difficulty distribution.
    5. Excludes questions answered in the last 3 finished sessions.
    6. Ensures zero duplicates within the session.
    7. Creates QuestionSelectionLog entries explaining each pick.

    Returns:
      list[Question]: Selected questions in interview order.
    """
    has_history, overall_avg, ranked_dims = get_student_profiles(user.id, interview_type)
    recent_q_ids = get_recent_question_ids(user.id, num_sessions=3)

    chosen_questions = []
    chosen_ids = set()

    # --- CASE 1: COLD START (No prior evaluation history) ---
    if not has_history or not ranked_dims:
        # First attempt excluding recent questions
        picked = pick_questions(
            interview_type=interview_type,
            count=count,
            exclude_ids=recent_q_ids,
            role_slug=role_slug,
        )
        # If insufficient questions due to exclusions, relax exclusions
        if len(picked) < count:
            needed = count - len(picked)
            already_ids = set(q.id for q in picked)
            extra = pick_questions(
                interview_type=interview_type,
                count=needed,
                exclude_ids=already_ids,
                role_slug=role_slug,
            )
            picked.extend(extra)

        # Log cold start rationale for each question
        for offset, q in enumerate(picked):
            log_entry = QuestionSelectionLog(
                session_id=session.id,
                position=start_position + offset,
                question_id=q.id,
                reason="No history yet, random choice",
                created_at=utc_now(),
            )
            db.session.add(log_entry)

        return picked

    # --- CASE 2: ADAPTIVE TARGETING BASED ON SKILL PROFILE ---
    weakest_dim, weakest_avg = ranked_dims[0]
    second_dim, second_avg = (
        ranked_dims[1] if len(ranked_dims) > 1 else (None, 0.0)
    )

    weakest_count, second_count, variety_count = compute_slot_allocation(count)
    diff_plan = determine_difficulty_plan(count, overall_avg)

    # Build slot plan: list of (slot_type, target_dim, reason_label)
    slots = []
    for _ in range(weakest_count):
        slots.append((
            "weakest",
            weakest_dim,
            f"Targets weakest dimension: {weakest_dim} (prior average {weakest_avg:.1f})",
        ))
    for _ in range(second_count):
        if second_dim:
            slots.append((
                "second",
                second_dim,
                f"Targets second weakest dimension: {second_dim} (your average {second_avg:.1f})",
            ))
        else:
            slots.append(("variety", None, "Variety question"))
    for _ in range(variety_count):
        slots.append(("variety", None, "Variety question"))

    # Select question for each slot sequentially
    for offset, (slot_type, target_dim, reason) in enumerate(slots):
        target_diff = diff_plan[offset] if offset < len(diff_plan) else "medium"

        # Try excluding recent session questions first
        active_exclusions = chosen_ids | recent_q_ids
        q = pick_question_with_fallback(
            interview_type=interview_type,
            target_dimension=target_dim,
            target_difficulty=target_diff,
            exclude_ids=active_exclusions,
            role_slug=role_slug,
        )

        # If not enough questions exist outside recent sessions, relax recent sessions
        # (while strictly maintaining chosen_ids to prevent in-session duplicates)
        if not q:
            q = pick_question_with_fallback(
                interview_type=interview_type,
                target_dimension=target_dim,
                target_difficulty=target_diff,
                exclude_ids=chosen_ids,
                role_slug=role_slug,
            )

        if q:
            chosen_questions.append(q)
            chosen_ids.add(q.id)
            actual_reason = reason
            if target_dim and (q.dimension_tag or "").strip().lower() != target_dim.strip().lower():
                actual_reason = "Role practice question" if role_slug else "Practice question"
            log_entry = QuestionSelectionLog(
                session_id=session.id,
                position=start_position + offset,
                question_id=q.id,
                reason=actual_reason,
                created_at=utc_now(),
            )
            db.session.add(log_entry)

    return chosen_questions


def _cfg_int(app_config, key):
    if app_config is not None and key in app_config:
        return int(app_config[key])
    if has_app_context() and key in current_app.config:
        return int(current_app.config[key])
    return int(getattr(Config, key))


def select_resume_questions_for_user(user_id, max_count, avoid_recent_sessions=3, exclude_ids=None):
    """
    Picks up to `max_count` resume-based questions strictly owned by `user_id`,
    preferring ones not asked in the student's last `avoid_recent_sessions` finished sessions.
    """
    if max_count <= 0 or not user_id:
        return []

    pool = get_active_resume_questions(user_id)
    if not pool:
        return []

    exclude_set = set(exclude_ids or [])
    recent_ids = get_recent_question_ids(user_id, num_sessions=avoid_recent_sessions)

    fresh = [q for q in pool if q.id not in exclude_set and q.id not in recent_ids]
    random.shuffle(fresh)
    selected = fresh[:max_count]

    if len(selected) < max_count:
        already = exclude_set | {q.id for q in selected}
        fallback = [q for q in pool if q.id not in already]
        random.shuffle(fallback)
        selected.extend(fallback[: max_count - len(selected)])

    return selected


def select_role_session_questions(user, role_slug, mode, session, app_config=None):
    """
    Builds an ordered role-based interview session from config counts:
      1. Opening generic HR question(s)
      2. Role-specific technical questions (adaptive or fixed)
      3. Up to N resume-based questions owned by the student (if available)
      4. Closing generic Behavioral question(s)
    Logs QuestionSelectionLog entries when mode == 'adaptive'.
    """
    hr_count = max(0, _cfg_int(app_config, "ROLE_SESSION_HR_COUNT"))
    tech_count = max(0, _cfg_int(app_config, "ROLE_SESSION_TECH_COUNT"))
    coding_count = max(0, _cfg_int(app_config, "ROLE_SESSION_CODING_COUNT"))
    resume_max = max(0, _cfg_int(app_config, "ROLE_SESSION_RESUME_MAX_COUNT"))
    beh_count = max(0, _cfg_int(app_config, "ROLE_SESSION_BEHAVIORAL_COUNT"))
    avoid_sessions = max(0, _cfg_int(app_config, "RESUME_QUESTION_AVOID_RECENT_SESSIONS"))

    recent_q_ids = get_recent_question_ids(user.id, num_sessions=3)
    chosen = []
    chosen_ids = set()

    # Check if this role has coding questions; if so, replace 1 tech slot with coding
    coding_picks = pick_questions("coding", coding_count, exclude_ids=recent_q_ids, role_slug=role_slug)
    if len(coding_picks) < coding_count:
        coding_picks.extend(
            pick_questions(
                "coding",
                coding_count - len(coding_picks),
                exclude_ids={q.id for q in coding_picks},
                role_slug=role_slug,
            )
        )
    if coding_picks:
        tech_count = max(0, tech_count - len(coding_picks))

    # 0. Compulsory warm-up HR questions (always asked in every role interview, without reducing main count)
    warmup_texts = (
        app_config.get("ROLE_SESSION_COMPULSORY_WARMUP_TEXTS")
        if app_config is not None and "ROLE_SESSION_COMPULSORY_WARMUP_TEXTS" in app_config
        else (
            current_app.config.get("ROLE_SESSION_COMPULSORY_WARMUP_TEXTS")
            if has_app_context() and "ROLE_SESSION_COMPULSORY_WARMUP_TEXTS" in current_app.config
            else getattr(Config, "ROLE_SESSION_COMPULSORY_WARMUP_TEXTS", ())
        )
    )
    for w_text in (warmup_texts or ()):
        wq = Question.query.filter(
            Question.text == w_text,
            Question.owner_user_id.is_(None),
            func.lower(Question.source) != "resume",
            Question.is_enabled.is_(True),
        ).first()
        if wq and wq.id not in chosen_ids:
            chosen.append((wq, "Compulsory warm-up question"))
            chosen_ids.add(wq.id)

    # 1. Opening HR question(s)
    hr_picks = pick_questions("HR", hr_count, exclude_ids=recent_q_ids | chosen_ids)
    if len(hr_picks) < hr_count:
        hr_picks.extend(
            pick_questions("HR", hr_count - len(hr_picks), exclude_ids=chosen_ids | {q.id for q in hr_picks})
        )
    for q in hr_picks:
        chosen.append((q, "Opening HR question"))
        chosen_ids.add(q.id)

    # 2. Role-specific technical questions
    if mode == "adaptive":
        tech_picks = select_adaptive_questions(
            user=user,
            interview_type="technical",
            count=tech_count,
            session=session,
            role_slug=role_slug,
            start_position=len(chosen) + 1,
        )
        for q in tech_picks:
            chosen.append((q, None))  # already logged by select_adaptive_questions
            chosen_ids.add(q.id)
    else:
        tech_picks = pick_questions(
            "technical", tech_count, exclude_ids=recent_q_ids | chosen_ids, role_slug=role_slug
        )
        if len(tech_picks) < tech_count:
            tech_picks.extend(
                pick_questions(
                    "technical",
                    tech_count - len(tech_picks),
                    exclude_ids=chosen_ids | {q.id for q in tech_picks},
                    role_slug=role_slug,
                )
            )
        for q in tech_picks:
            chosen.append((q, "Role technical question"))
            chosen_ids.add(q.id)

    # 2b. Role-specific coding question(s) right after role technical questions
    for q in coding_picks:
        if q.id not in chosen_ids:
            chosen.append((q, "Role coding question"))
            chosen_ids.add(q.id)

    # 3. Resume-based questions (strictly student's own)
    resume_picks = select_resume_questions_for_user(
        user_id=user.id,
        max_count=resume_max,
        avoid_recent_sessions=avoid_sessions,
        exclude_ids=chosen_ids,
    )
    for q in resume_picks:
        chosen.append((q, "From your resume"))
        chosen_ids.add(q.id)

    # 4. Closing Behavioral question(s)
    beh_picks = pick_questions("behavioral", beh_count, exclude_ids=recent_q_ids | chosen_ids)
    if len(beh_picks) < beh_count:
        beh_picks.extend(
            pick_questions(
                "behavioral",
                beh_count - len(beh_picks),
                exclude_ids=chosen_ids | {q.id for q in beh_picks},
            )
        )
    for q in beh_picks:
        chosen.append((q, "Behavioral question"))
        chosen_ids.add(q.id)

    if mode == "adaptive":
        for pos, (q, reason) in enumerate(chosen, start=1):
            if reason is not None:
                db.session.add(
                    QuestionSelectionLog(
                        session_id=session.id,
                        position=pos,
                        question_id=q.id,
                        reason=reason,
                        created_at=utc_now(),
                    )
                )

    return [q for q, _ in chosen]


_DIFFICULTY_ORDER = ("easy", "medium", "hard")


def choose_next_difficulty(
    current_difficulty,
    answer_score=None,
    ideal_coverage_ratio=None,
    app_config=None,
):
    """
    Rule-based difficulty step:
      - Step up ('easy' -> 'medium' -> 'hard') after a strong answer
        (score >= ADAPTIVE_DIFFICULTY_UP_THRESHOLD or coverage >= ADAPTIVE_COVERAGE_UP_THRESHOLD).
      - Step down ('hard' -> 'medium' -> 'easy') after a weak answer
        (score < ADAPTIVE_DIFFICULTY_DOWN_THRESHOLD or coverage < ADAPTIVE_COVERAGE_DOWN_THRESHOLD).
      - Stay on current difficulty otherwise.
    """
    cur = (current_difficulty or "medium").strip().lower()
    if cur not in _DIFFICULTY_ORDER:
        cur = "medium"
    idx = _DIFFICULTY_ORDER.index(cur)

    def _get_float(key, default):
        if app_config is not None and key in app_config:
            return float(app_config[key])
        if has_app_context() and key in current_app.config:
            return float(current_app.config[key])
        return float(getattr(Config, key, default))

    up_score = _get_float("ADAPTIVE_DIFFICULTY_UP_THRESHOLD", 7.5)
    down_score = _get_float("ADAPTIVE_DIFFICULTY_DOWN_THRESHOLD", 5.0)
    up_cov = _get_float("ADAPTIVE_COVERAGE_UP_THRESHOLD", 0.70)
    down_cov = _get_float("ADAPTIVE_COVERAGE_DOWN_THRESHOLD", 0.35)

    is_strong = (
        (answer_score is not None and float(answer_score) >= up_score)
        or (ideal_coverage_ratio is not None and float(ideal_coverage_ratio) >= up_cov)
    )
    is_weak = (
        (answer_score is not None and float(answer_score) < down_score)
        or (ideal_coverage_ratio is not None and float(ideal_coverage_ratio) < down_cov)
    )

    if is_strong and not is_weak and idx < len(_DIFFICULTY_ORDER) - 1:
        return _DIFFICULTY_ORDER[idx + 1]
    if is_weak and not is_strong and idx > 0:
        return _DIFFICULTY_ORDER[idx - 1]
    return cur


def adapt_next_question_in_session(session_obj, last_answer, app_config=None):
    """
    Dynamically adjusts the next unanswered slot's difficulty in an adaptive session
    after each main answer, preserving weakest-dimension/variety rules and avoiding repeats.
    """
    if not session_obj or not last_answer:
        return False
    enabled = (
        bool(app_config.get("ADAPTIVE_DIFFICULTY_ENABLED"))
        if app_config is not None and "ADAPTIVE_DIFFICULTY_ENABLED" in app_config
        else bool(getattr(Config, "ADAPTIVE_DIFFICULTY_ENABLED", True))
    )
    if not enabled or (session_obj.mode or "").lower() != "adaptive":
        return False

    q_ids = session_obj.get_question_ids()
    next_idx = len(session_obj.answers)
    if next_idx >= len(q_ids):
        return False

    next_q = db.session.get(Question, q_ids[next_idx])
    last_q = db.session.get(Question, last_answer.question_id)
    if not next_q or not last_q:
        return False

    from app.services.speech_analysis import is_unanswered_transcript
    transcript = (last_answer.transcript or "").strip()
    if is_unanswered_transcript(transcript) or not transcript:
        est_score = 1.0
        cov_ratio = 0.0
    else:
        wc = len(transcript.split())
        est_score = 4.0 if wc < 10 else (6.5 if wc < 30 else 8.0)
        cov_ratio = None
        if last_q.ideal_points:
            from app.services.embedding_service import evaluate_ideal_point_coverage
            cov = evaluate_ideal_point_coverage(transcript, last_q.ideal_points, use_embeddings=False)
            cov_ratio = cov.get("coverage_ratio")

    target_diff = choose_next_difficulty(
        last_q.difficulty,
        answer_score=est_score,
        ideal_coverage_ratio=cov_ratio,
        app_config=app_config,
    )

    # Find the next adaptable slot (compulsory warm-ups, coding, and resume questions keep their own level)
    target_idx = next_idx
    while target_idx < len(q_ids):
        cand_q = db.session.get(Question, q_ids[target_idx])
        if cand_q and (cand_q.type or "").lower() != "coding" and (cand_q.source or "").lower() != "resume":
            next_q = cand_q
            break
        target_idx += 1
    else:
        return False

    if next_q.difficulty == target_diff:
        return False

    exclude = set(q_ids) | get_recent_question_ids(session_obj.user_id, num_sessions=3)
    candidates = pick_questions(
        next_q.type,
        1,
        exclude_ids=exclude,
        target_dimension=next_q.dimension_tag,
        difficulty=target_diff,
        role_slug=next_q.role_slug,
    )
    if not candidates:
        candidates = pick_questions(
            next_q.type,
            1,
            exclude_ids=set(q_ids),
            target_dimension=next_q.dimension_tag,
            difficulty=target_diff,
            role_slug=next_q.role_slug,
        )
    if not candidates:
        return False

    new_q = candidates[0]
    q_ids[target_idx] = new_q.id
    session_obj.set_question_ids(q_ids)

    log_row = QuestionSelectionLog.query.filter_by(session_id=session_obj.id, position=target_idx + 1).first()
    reason = f"Adaptive difficulty -> {target_diff} (stepped from {last_q.difficulty}; previous answer est. {est_score:.1f}/10)"
    if log_row:
        log_row.question_id = new_q.id
        log_row.reason = reason
    else:
        db.session.add(QuestionSelectionLog(
            session_id=session_obj.id,
            position=next_idx + 1,
            question_id=new_q.id,
            reason=reason,
            created_at=utc_now(),
        ))
    db.session.commit()
    return True

