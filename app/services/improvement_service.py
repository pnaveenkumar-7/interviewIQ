"""
Improvement Plan & Progress Tracking Service
============================================
Generates targeted, offline practice exercise plans for finished interview sessions
and tracks skill progression between consecutive interviews of the same type.

Principles:
  - 100% offline and deterministic: Zero Gemini API calls.
  - Transparent heuristics: Weakest dimension gets 2 exercises, second-weakest gets 1.
  - Resilient architecture: Plan generation runs in an isolated transaction after scores
    are committed; plan issues never block or corrupt evaluation results.
  - Progress Tracking: Compares against previous finished session of the same type.
    Changes < 0.5 points are treated as noise ("—").
"""

import os
import json
import logging
from sqlalchemy.exc import IntegrityError
from app.extensions import db
from app.models import InterviewSession, ImprovementPlanItem, Question, Answer, Score, utc_now
from app.services.evaluation_service import is_technical_accuracy_applicable

logger = logging.getLogger(__name__)

# Named Constants
PROGRESS_NOISE_THRESHOLD = 0.5     # Score changes < 0.5 points are considered noise
STRETCH_THRESHOLD = 8.0            # If weakest dimension is >= 8.0, mark all 3 exercises as stretch
MIN_EXERCISES_PER_DIMENSION = 4    # Exercise dataset must contain at least 4 per dimension

VALID_DIMENSIONS = [
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
]

ROLE_DRILL_EXAMPLES = {
    "python_developer": {
        "technical_accuracy": "list vs tuple mutability, generators vs lists, decorators, and GIL trade-offs",
        "clarity": "problem -> Pythonic approach -> time/space trade-off",
        "completeness": "edge cases (empty inputs, None, exceptions) and standard library choices",
        "relevance": "directly answering the Python/backend design requirement first",
        "communication": "explaining Python internals and trade-offs concisely without jargon",
    },
    "java_developer": {
        "technical_accuracy": "JVM memory model, HashMap internals, checked vs unchecked exceptions, and SOLID",
        "clarity": "interface/contract -> implementation -> concurrency/memory impact",
        "completeness": "thread safety, null handling, and Spring/OOP design considerations",
        "relevance": "staying focused on the Java architecture or OOP constraint asked",
        "communication": "articulating enterprise Java design choices calmly and clearly",
    },
    "full_stack_web_developer": {
        "technical_accuracy": "REST vs GraphQL, CORS, JWT vs cookie sessions, and React state/SQL indexing",
        "clarity": "UI interaction -> API request -> database update -> response",
        "completeness": "validation, auth, error states, and frontend/backend performance",
        "relevance": "answering the specific frontend or backend bottleneck asked",
        "communication": "walking through full-stack data flow clearly for both technical and product peers",
    },
    "android_developer": {
        "technical_accuracy": "Activity/Fragment lifecycle, ViewModel + Coroutines, Room, and RecyclerView recycling",
        "clarity": "UI event -> ViewModel state -> repository/local DB",
        "completeness": "configuration changes, offline handling, and main-thread safety",
        "relevance": "addressing mobile lifecycle or UI performance directly",
        "communication": "explaining mobile architecture decisions clearly and concisely",
    },
    "data_analyst": {
        "technical_accuracy": "SQL JOINs vs window functions, GROUP BY vs HAVING, KPIs, and data cleaning",
        "clarity": "business question -> metric/SQL logic -> actionable insight",
        "completeness": "null handling, outliers, sample bias, and stakeholder context",
        "relevance": "tying analysis directly to the business metric requested",
        "communication": "translating numbers and charts into clear business recommendations",
    },
    "ai_ml_engineer": {
        "technical_accuracy": "bias-variance trade-off, regularization, precision/recall, and cross-validation",
        "clarity": "problem framing -> features/model -> evaluation metric",
        "completeness": "data leakage checks, baseline comparison, and deployment/latency limits",
        "relevance": "focusing on the exact modeling or evaluation constraint asked",
        "communication": "explaining model behavior and trade-offs simply without math overload",
    },
    "software_tester_qa": {
        "technical_accuracy": "boundary value analysis, equivalence partitioning, regression vs smoke, and API assertions",
        "clarity": "precondition -> test steps -> expected vs actual result",
        "completeness": "positive, negative, edge, and integration test scenarios",
        "relevance": "targeting the highest-risk user flow in the prompt",
        "communication": "reporting defects and test coverage objectively and concisely",
    },
    "cloud_devops_associate": {
        "technical_accuracy": "CI/CD pipelines, Docker containers vs VMs, IAM least privilege, and load balancing",
        "clarity": "code commit -> build/test -> deploy -> monitor/rollback",
        "completeness": "security, health checks, logging, and rollback strategy",
        "relevance": "addressing availability, automation, or deployment safety directly",
        "communication": "explaining infrastructure incidents and trade-offs clearly",
    },
    "cybersecurity_analyst": {
        "technical_accuracy": "OWASP Top 10 (XSS, SQLi, CSRF), TLS/hashing vs encryption, and CIA triad",
        "clarity": "threat vector -> impact -> mitigation control",
        "completeness": "detection, containment, remediation, and prevention steps",
        "relevance": "staying focused on the specific vulnerability or attack surface asked",
        "communication": "communicating security risk and fixes clearly to non-security teams",
    },
    "database_administrator": {
        "technical_accuracy": "B-tree indexes, ACID vs isolation levels, normalization, and backup/recovery",
        "clarity": "query/schema issue -> execution plan -> indexing or lock fix",
        "completeness": "read/write trade-offs, locking, replication, and recovery RPO/RTO",
        "relevance": "focusing on the specific query, schema, or availability problem",
        "communication": "explaining database bottlenecks and maintenance risks clearly",
    },
    "it_support_networking": {
        "technical_accuracy": "OSI layers, DNS/DHCP/TCP handshake, subnetting, and ping/traceroute triage",
        "clarity": "symptom -> layer-by-layer isolation -> verified fix",
        "completeness": "physical/network/DNS checks, permissions, and user confirmation",
        "relevance": "prioritizing the most likely root cause first",
        "communication": "guiding non-technical users patiently through troubleshooting steps",
    },
}


def _extract_weak_answer_topics(session):
    """Returns distinct short topic phrases from the lowest-scoring answers in `session`."""
    scored = []
    for ans in getattr(session, "answers", []) or []:
        if not ans.score or not ans.question:
            continue
        avg_s = (
            float(ans.score.relevance)
            + float(ans.score.clarity)
            + float(ans.score.completeness)
            + float(ans.score.communication)
        ) / 4.0
        q_txt = (ans.question.text or "").strip().rstrip("?.")
        short_q = (q_txt[:75] + "...") if len(q_txt) > 75 else q_txt
        if short_q:
            scored.append((avg_s, short_q))
    scored.sort(key=lambda x: x[0])
    seen = set()
    topics = []
    for _, t in scored:
        key = t.lower()
        if key not in seen:
            seen.add(key)
            topics.append(t)
    return topics


def _personalize_exercise_for_role(ex, role_slug, topic_hint=None, pos=1):
    """Returns a copy of exercise dict keeping its unique instructions and adding a specific weak-answer topic."""
    item = dict(ex)
    base_instr = (item.get("instructions") or "").strip()
    if topic_hint:
        item["instructions"] = f"{base_instr} Apply this directly to: \"{topic_hint}\"."
        return item

    if not role_slug:
        return item
    norm_role = role_slug.strip().lower()
    role_map = ROLE_DRILL_EXAMPLES.get(norm_role)
    if not role_map:
        return item
    dim = (item.get("dimension") or "").strip().lower()
    focus = role_map.get(dim)
    if not focus:
        return item
    role_label = norm_role.replace("_", " ").title()
    item["instructions"] = f"{base_instr} ({role_label} focus #{pos}: {focus}.)"
    return item

_EXERCISES_CACHE = None


def validate_exercises(exercises):
    """
    Validates exercise dataset:
    - Root must be a list.
    - Each item must have: unique id (non-empty str), valid dimension, non-empty title & instructions,
      estimated_minutes between 5 and 20.
    - Every dimension in VALID_DIMENSIONS must have at least MIN_EXERCISES_PER_DIMENSION (4) exercises.

    Returns:
      (is_valid: bool, error_message: str | None)
    """
    if not isinstance(exercises, list):
        return False, "Exercise dataset must be a JSON array."

    seen_ids = set()
    dimension_counts = {dim: 0 for dim in VALID_DIMENSIONS}

    for idx, ex in enumerate(exercises):
        if not isinstance(ex, dict):
            return False, f"Exercise at index {idx} is not an object."

        eid = ex.get("id")
        if not eid or not isinstance(eid, str) or not eid.strip():
            return False, f"Exercise at index {idx} has missing or empty 'id'."
        if eid in seen_ids:
            return False, f"Duplicate exercise id '{eid}' found."
        seen_ids.add(eid)

        dim = ex.get("dimension")
        if not dim or dim not in VALID_DIMENSIONS:
            return False, f"Exercise '{eid}' has invalid or unknown dimension '{dim}'."
        dimension_counts[dim] += 1

        title = ex.get("title")
        if not title or not isinstance(title, str) or not title.strip():
            return False, f"Exercise '{eid}' has missing or empty 'title'."

        instructions = ex.get("instructions")
        if not instructions or not isinstance(instructions, str) or not instructions.strip():
            return False, f"Exercise '{eid}' has missing or empty 'instructions'."

        minutes = ex.get("estimated_minutes")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 5 or minutes > 20:
            return False, f"Exercise '{eid}' has invalid estimated_minutes: {minutes}. Must be integer between 5 and 20."

    for dim, count in dimension_counts.items():
        if count < MIN_EXERCISES_PER_DIMENSION:
            return False, f"Dimension '{dim}' has only {count} exercises; minimum required is {MIN_EXERCISES_PER_DIMENSION}."

    return True, None


def load_exercises(json_path=None):
    """
    Loads and validates the exercise bank from JSON file.
    Caches the list in-memory. Raises ValueError if validation fails.
    """
    global _EXERCISES_CACHE
    if _EXERCISES_CACHE is not None:
        return _EXERCISES_CACHE

    if json_path is None:
        json_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "data",
            "exercises.json",
        )

    if not os.path.exists(json_path):
        raise FileNotFoundError(f"Exercises data file not found at: {json_path}")

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    is_valid, err = validate_exercises(data)
    if not is_valid:
        raise ValueError(f"Invalid exercises dataset: {err}")

    _EXERCISES_CACHE = data
    return _EXERCISES_CACHE


def compute_session_dimension_averages(session, rounded=True):
    """
    Computes arithmetic average per dimension for an interview session from its Score rows.
    Returns:
      dict[str, float]: Dimension -> average score (e.g. {'relevance': 7.5, ...})
    """
    scored_answers = [ans for ans in session.answers if ans.score is not None]
    if not scored_answers:
        return {}

    averages = {}
    for dim in VALID_DIMENSIONS:
        vals = []
        for ans in scored_answers:
            if dim == "technical_accuracy" and not is_technical_accuracy_applicable(ans.question, session):
                continue
            val = getattr(ans.score, dim, None)
            if val is not None:
                vals.append(val)
        if vals:
            raw_avg = sum(vals) / float(len(vals))
            averages[dim] = round(raw_avg, 1) if rounded else raw_avg
        elif dim != "technical_accuracy":
            averages[dim] = 0.0

    return averages


def get_recent_plan_exercise_ids(user_id, num_plans=2):
    """
    Retrieves exercise IDs assigned to the student in their last N improvement plans.
    Used to prevent assigning identical exercises in consecutive sessions.
    """
    if not user_id:
        return set()

    # Query latest finished sessions for this student
    recent_sessions = (
        InterviewSession.query.filter(
            InterviewSession.user_id == user_id,
            InterviewSession.ended_at.isnot(None),
        )
        .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
        .limit(num_plans + 1)  # Fetch recent candidates
        .all()
    )

    recent_exercise_ids = set()
    found_plans = 0
    for s in recent_sessions:
        if s.plan_items:
            for item in s.plan_items:
                recent_exercise_ids.add(item.exercise_id)
            found_plans += 1
            if found_plans >= num_plans:
                break

    return recent_exercise_ids


def select_exercises_for_dimension(dimension, count, excluded_ids, chosen_in_current_plan):
    """
    Selects `count` unique exercises for a given dimension:
    1. First prefers exercises outside excluded_ids (recent plans) and chosen_in_current_plan.
    2. If insufficient exercises remain, relaxes excluded_ids (while strictly maintaining
       chosen_in_current_plan to prevent duplicates within the same plan).
    """
    all_ex = load_exercises()
    dim_pool = [e for e in all_ex if e["dimension"] == dimension]

    # Candidate list avoiding recent plans and current plan
    preferred = [
        e for e in dim_pool
        if e["id"] not in excluded_ids and e["id"] not in chosen_in_current_plan
    ]

    selected = preferred[:count]
    if len(selected) < count:
        # Relax recent plans filter if pool was exhausted
        fallback_candidates = [
            e for e in dim_pool
            if e["id"] not in chosen_in_current_plan and e not in selected
        ]
        needed = count - len(selected)
        selected.extend(fallback_candidates[:needed])

    return selected


def generate_improvement_plan(session):
    """
    Generates a 3-item improvement plan for a completed and scored interview session:
    - Runs in an isolated database transaction.
    - Idempotent: If plan already exists or encounters unique constraint, returns existing items.
    - Weakest dimension gets 2 exercises (pos 1, 2); second-weakest gets 1 (pos 3).
    - Ignores technical_accuracy for HR and Behavioral interview types.
    - Stretch rule: Only when the weakest dimension average is >= 8.0, all 3 exercises
      are marked as stretch (is_stretch=True).
    - Excludes exercises assigned in student's last 2 plans when possible.

    Returns:
      list[ImprovementPlanItem]
    """
    # 1. Idempotency check: Return existing plan if already generated
    existing_items = ImprovementPlanItem.query.filter_by(session_id=session.id).order_by(ImprovementPlanItem.position).all()
    if len(existing_items) == 3:
        return existing_items

    averages = compute_session_dimension_averages(session)
    if not averages:
        return []

    # 2. Candidate dimensions (omit technical_accuracy for HR / behavioral or when no technical answers exist)
    candidate_dims = list(VALID_DIMENSIONS)
    if (
        session.interview_type.strip().lower() in ("hr", "behavioral")
        or "technical_accuracy" not in averages
    ):
        if "technical_accuracy" in candidate_dims:
            candidate_dims.remove("technical_accuracy")

    # Sort candidate dimensions ascending by average (lowest = weakest)
    ranked = [(dim, averages.get(dim, 0.0)) for dim in candidate_dims]
    ranked.sort(key=lambda x: x[1])

    weakest_dim, weakest_avg = ranked[0]
    second_dim, second_avg = ranked[1] if len(ranked) > 1 else (weakest_dim, weakest_avg)

    # 3. Stretch rule: Only when the weakest dimension average of the session is 8.0 or higher,
    # mark all 3 exercises as stretch.
    is_stretch_mode = (weakest_avg >= STRETCH_THRESHOLD)

    # 4. Anti-repetition: Exclude exercises from last 2 plans
    recent_exercise_ids = get_recent_plan_exercise_ids(session.user_id, num_plans=2)

    chosen_plan_items = []
    chosen_ids = set()

    # Slot 1 & 2: Weakest dimension (2 exercises)
    weakest_exercises = select_exercises_for_dimension(
        dimension=weakest_dim,
        count=2,
        excluded_ids=recent_exercise_ids,
        chosen_in_current_plan=chosen_ids,
    )
    for ex in weakest_exercises:
        chosen_ids.add(ex["id"])

    # Slot 3: Second-weakest dimension (1 exercise)
    second_exercises = select_exercises_for_dimension(
        dimension=second_dim,
        count=1,
        excluded_ids=recent_exercise_ids,
        chosen_in_current_plan=chosen_ids,
    )
    for ex in second_exercises:
        chosen_ids.add(ex["id"])

    assigned_exercises = weakest_exercises + second_exercises
    # Safety fallback: if fewer than 3 were assigned, fill from available exercises
    if len(assigned_exercises) < 3:
        all_ex = load_exercises()
        for ex in all_ex:
            if ex["id"] not in chosen_ids:
                assigned_exercises.append(ex)
                chosen_ids.add(ex["id"])
                if len(assigned_exercises) == 3:
                    break

    role_slug = getattr(session, "target_role", None)
    weak_topics = _extract_weak_answer_topics(session)
    used_descriptions = set()
    try:
        for pos, ex in enumerate(assigned_exercises[:3], start=1):
            topic_hint = weak_topics[pos - 1] if (pos - 1) < len(weak_topics) else None
            personalized = _personalize_exercise_for_role(ex, role_slug, topic_hint=topic_hint, pos=pos)
            if personalized["instructions"] in used_descriptions:
                personalized["instructions"] = f"{personalized['instructions']} (Drill #{pos})"
            used_descriptions.add(personalized["instructions"])
            item = ImprovementPlanItem(
                session_id=session.id,
                position=pos,
                dimension=personalized["dimension"],
                exercise_id=personalized["id"],
                title=personalized["title"],
                instructions=personalized["instructions"],
                estimated_minutes=personalized["estimated_minutes"],
                is_stretch=is_stretch_mode,
                created_at=utc_now(),
            )
            db.session.add(item)
            chosen_plan_items.append(item)
        db.session.commit()
    except IntegrityError:
        # Concurrency safety: double submit or duplicate request caught cleanly
        db.session.rollback()
        logger.info("Improvement plan for session %s already exists. Returning existing items.", session.id)
        chosen_plan_items = ImprovementPlanItem.query.filter_by(session_id=session.id).order_by(ImprovementPlanItem.position).all()

    return chosen_plan_items


def compute_progress_comparison(session):
    """
    Compares the current session's dimension averages against the student's
    previous finished and scored session OF THE SAME INTERVIEW TYPE.

    Rules:
      - Ignores technical_accuracy for HR and Behavioral interview types.
      - If no previous session of the same type exists:
          returns has_previous=False and message="No earlier session of this type yet."
      - Noise threshold: Changes with abs(delta) < PROGRESS_NOISE_THRESHOLD (0.5) show "—".
      - Generates highlight lines for dimensions that were assigned in the previous plan:
          e.g. "Last time you worked on Completeness: 4.2 to 5.6 (+1.4)"
      - If previous session had no plan (historical session), skips highlight lines gracefully.

    Returns:
      dict with keys: has_previous, message, rows, highlight_lines
    """
    curr_avgs_raw = compute_session_dimension_averages(session, rounded=False)
    curr_avgs = {k: round(v, 1) for k, v in curr_avgs_raw.items()}
    if not curr_avgs:
        return {
            "has_previous": False,
            "message": "No score data available for current session.",
            "rows": [],
            "highlight_lines": [],
        }

    # Find student's previous finished and scored session of the exact same interview type AND role
    role_filter = (
        InterviewSession.target_role == session.target_role
        if session.target_role
        else InterviewSession.target_role.is_(None)
    )
    prev_session = (
        InterviewSession.query.filter(
            InterviewSession.user_id == session.user_id,
            InterviewSession.id < session.id,
            InterviewSession.interview_type == session.interview_type,
            role_filter,
            InterviewSession.ended_at.isnot(None),
            InterviewSession.overall_score.isnot(None),
        )
        .order_by(InterviewSession.ended_at.desc(), InterviewSession.id.desc())
        .first()
    )

    if not prev_session:
        return {
            "has_previous": False,
            "message": "No earlier session of this type yet. Complete another interview to see your progress.",
            "rows": [],
            "highlight_lines": [],
        }

    prev_avgs_raw = compute_session_dimension_averages(prev_session, rounded=False)
    prev_avgs = {k: round(v, 1) for k, v in prev_avgs_raw.items()}

    # Filter dimensions: omit technical_accuracy for HR and Behavioral
    candidate_dims = list(VALID_DIMENSIONS)
    if session.interview_type.strip().lower() in ("hr", "behavioral"):
        if "technical_accuracy" in candidate_dims:
            candidate_dims.remove("technical_accuracy")

    rows = []
    for dim in candidate_dims:
        c_raw = curr_avgs_raw.get(dim, 0.0)
        p_raw = prev_avgs_raw.get(dim, 0.0)
        c_val = round(c_raw, 1)
        p_val = round(p_raw, 1)
        delta = round(c_raw - p_raw, 1)
        delta_str = f"+{delta:.1f}" if delta > 0 else (f"{delta:.1f}" if delta < 0 else "0.0")

        # Apply noise threshold ONLY to trend arrow, never to the displayed Change number
        if abs(delta) < PROGRESS_NOISE_THRESHOLD:
            arrow = "—"
            trend = "stable"
        elif delta >= PROGRESS_NOISE_THRESHOLD:
            arrow = "▲"
            trend = "improved"
        else:
            arrow = "▼"
            trend = "declined"

        rows.append({
            "dimension": dim,
            "dimension_label": dim.replace("_", " ").capitalize(),
            "prev_avg": p_val,
            "curr_avg": c_val,
            "delta": delta,
            "delta_str": delta_str,
            "arrow": arrow,
            "trend": trend,
        })

    # Generate highlights for dimensions that were assigned in the previous plan
    highlight_lines = []
    if prev_session.plan_items:
        targeted_prev_dims = set(item.dimension for item in prev_session.plan_items)
        for dim in candidate_dims:
            if dim in targeted_prev_dims:
                p_score = prev_avgs.get(dim)
                c_score = curr_avgs.get(dim)
                if p_score is not None and c_score is not None:
                    diff = round(c_score - p_score, 1)
                    sign = f"+{diff}" if diff > 0 else f"{diff}"
                    label = dim.replace("_", " ").capitalize()
                    highlight_lines.append(
                        f"Last time you worked on {label}: {p_score:.1f} to {c_score:.1f} ({sign})"
                    )

    return {
        "has_previous": True,
        "message": None,
        "previous_session_id": prev_session.id,
        "rows": rows,
        "highlight_lines": highlight_lines,
    }

