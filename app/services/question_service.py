import random
from sqlalchemy import func
from app.models import Question


def pick_questions(
    interview_type,
    count,
    exclude_ids=None,
    target_dimension=None,
    difficulty=None,
    role_slug=None,
):
    """
    Selects up to `count` unique random shared bank questions for an interview session.
    Strictly excludes per-student resume questions (`owner_user_id IS NOT NULL` or `source == 'resume'`).

    Parameters:
    - interview_type (str): 'HR', 'technical', or 'behavioral' (case-insensitive)
    - count (int): Desired number of questions (returns available if fewer exist)
    - exclude_ids (iterable, optional): IDs of questions to exclude (prevents repeats)
    - target_dimension (str, optional): Preferred rubric dimension tag
    - difficulty (str, optional): Preferred difficulty level ('easy', 'medium', 'hard')
    - role_slug (str, optional): Role slug for role-specific bank questions; None selects generic pool

    Returns:
    - list[Question]: Unique Question objects (no duplicates within the returned list)
    """
    if count <= 0:
        return []

    exclude_set = set(exclude_ids or [])

    # Base query: shared bank questions only (never leak per-student resume questions, and exclude disabled)
    query = Question.query.filter(
        func.lower(Question.type) == interview_type.strip().lower(),
        Question.owner_user_id.is_(None),
        func.lower(Question.source) != "resume",
        Question.is_enabled.is_(True),
    )

    if role_slug:
        query = query.filter(func.lower(Question.role_slug) == role_slug.strip().lower())
    else:
        query = query.filter(Question.role_slug.is_(None))

    # Exclude previously asked question IDs
    if exclude_set:
        query = query.filter(~Question.id.in_(exclude_set))

    # Apply difficulty filter if specified
    if difficulty:
        query = query.filter(func.lower(Question.difficulty) == difficulty.strip().lower())

    candidates = query.all()
    if not candidates:
        return []

    if len(candidates) <= count:
        random.shuffle(candidates)
        return candidates

    if target_dimension:
        norm_target = target_dimension.strip().lower()
        preferred = [q for q in candidates if q.dimension_tag.lower() == norm_target]
        others = [q for q in candidates if q.dimension_tag.lower() != norm_target]

        random.shuffle(preferred)
        random.shuffle(others)

        selected = preferred[:count]
        if len(selected) < count:
            remaining_slots = count - len(selected)
            selected.extend(others[:remaining_slots])

        return selected

    return random.sample(candidates, count)
