import os
import sys
import json
from config import Config
from app import create_app
from app.extensions import db
from app.models import Question
from app.services.role_service import load_roles

# Validation constraints
VALID_TYPES = {"HR", "technical", "behavioral", "coding"}
DISALLOWED_CODING_SYMBOLS = ("`", "=>", "{}")
VALID_DIFFICULTIES = {"easy", "medium", "hard"}
VALID_DIMENSIONS = {
    "relevance",
    "clarity",
    "completeness",
    "technical_accuracy",
    "communication",
}


def validate_question_data(data, require_skill_tags=False):
    """
    Validates every entry in a question dataset.
    Returns (True, None) if all are valid, or (False, error_message).
    """
    if not isinstance(data, list) or len(data) == 0:
        return False, "Data must be a non-empty list of question objects."

    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            return False, f"Entry #{idx} is not a valid JSON object."

        text = item.get("text")
        if not text or not isinstance(text, str) or not text.strip():
            return False, f"Entry #{idx} has an empty or invalid 'text' field."

        q_type = item.get("type")
        if q_type not in VALID_TYPES:
            return False, (
                f"Entry #{idx} ('{text[:40]}...') has invalid type '{q_type}'. "
                f"Must be one of {sorted(VALID_TYPES)}."
            )

        if q_type == "coding":
            for sym in DISALLOWED_CODING_SYMBOLS:
                if sym in text:
                    return False, (
                        f"Entry #{idx} ('{text[:40]}...') is a coding question and must not contain '{sym}'."
                    )
            wc = len(text.split())
            if wc < Config.CODING_QUESTION_MIN_WORDS or wc > Config.CODING_QUESTION_MAX_WORDS:
                return False, (
                    f"Entry #{idx} ('{text[:40]}...') coding question word count {wc} "
                    f"must be between {Config.CODING_QUESTION_MIN_WORDS} and {Config.CODING_QUESTION_MAX_WORDS}."
                )

        difficulty = item.get("difficulty")
        if difficulty not in VALID_DIFFICULTIES:
            return False, (
                f"Entry #{idx} ('{text[:40]}...') has invalid difficulty '{difficulty}'. "
                f"Must be one of {sorted(VALID_DIFFICULTIES)}."
            )

        dimension_tag = item.get("dimension_tag")
        if dimension_tag not in VALID_DIMENSIONS:
            return False, (
                f"Entry #{idx} ('{text[:40]}...') has invalid dimension_tag '{dimension_tag}'. "
                f"Must be one of {sorted(VALID_DIMENSIONS)}."
            )

        skill_tags = item.get("skill_tags")
        if require_skill_tags:
            if not isinstance(skill_tags, list) or not all(isinstance(t, str) and t.strip() for t in skill_tags):
                return False, f"Entry #{idx} ('{text[:40]}...') must include a list of non-empty 'skill_tags'."
        elif skill_tags is not None:
            if not isinstance(skill_tags, list) or not all(isinstance(t, str) and t.strip() for t in skill_tags):
                return False, f"Entry #{idx} ('{text[:40]}...') has invalid 'skill_tags' (must be a list of strings)."

    return True, None


def _normalize_ideal_points(raw_points):
    if isinstance(raw_points, list):
        return "\n".join(str(p).strip() for p in raw_points if str(p).strip()) or None
    if isinstance(raw_points, str):
        return raw_points.strip() or None
    return None


def _normalize_skill_tags(raw_tags):
    if not raw_tags:
        return None
    cleaned = [str(t).strip() for t in raw_tags if str(t).strip()]
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else None


def _upsert_question_list(questions_data, role_slug=None):
    """
    Inserts new bank questions and updates existing ones (matching role_slug and
    normalized text, with owner_user_id IS NULL). Never duplicates.
    """
    stats = {
        "added": {"HR": 0, "technical": 0, "behavioral": 0, "coding": 0},
        "updated": 0,
        "skipped": 0,
        "total_in_file": len(questions_data),
    }

    existing_rows = Question.query.filter(
        Question.owner_user_id.is_(None),
        Question.role_slug == role_slug,
    ).all()
    existing_by_text = {q.text.strip().lower(): q for q in existing_rows}

    for item in questions_data:
        text_clean = item["text"].strip()
        normalized_text = text_clean.lower()
        q_type = item["type"].strip()
        difficulty = item["difficulty"].strip()
        dimension_tag = item["dimension_tag"].strip()
        ideal_points = _normalize_ideal_points(item.get("ideal_points"))
        ideal_points_reviewed = bool(item.get("ideal_points_reviewed", True))
        skill_tags = _normalize_skill_tags(item.get("skill_tags"))
        source = item.get("source", "bank").strip()

        existing = existing_by_text.get(normalized_text)
        if existing:
            # Preserve admin-edited DB overrides across restarts/re-seeding
            if getattr(existing, "updated_by_id", None) is not None:
                stats["skipped"] += 1
                continue
            changed = (
                existing.text != text_clean
                or existing.type != q_type
                or existing.difficulty != difficulty
                or existing.dimension_tag != dimension_tag
                or existing.ideal_points != ideal_points
                or bool(getattr(existing, "ideal_points_reviewed", True)) != ideal_points_reviewed
                or existing.skill_tags != skill_tags
                or existing.source != source
            )
            if changed:
                existing.text = text_clean
                existing.type = q_type
                existing.difficulty = difficulty
                existing.dimension_tag = dimension_tag
                existing.ideal_points = ideal_points
                existing.ideal_points_reviewed = ideal_points_reviewed
                existing.skill_tags = skill_tags
                existing.source = source
                stats["updated"] += 1
            else:
                stats["skipped"] += 1
            continue

        question = Question(
            text=text_clean,
            type=q_type,
            difficulty=difficulty,
            dimension_tag=dimension_tag,
            ideal_points=ideal_points,
            ideal_points_reviewed=ideal_points_reviewed,
            source=source,
            role_slug=role_slug,
            skill_tags=skill_tags,
            owner_user_id=None,
        )
        db.session.add(question)
        existing_by_text[normalized_text] = question
        stats["added"][q_type] += 1

    db.session.commit()
    return stats


def seed_questions(json_path="data/questions.json", app=None, role_slug=None):
    """
    Reads questions from a JSON file, validates all entries,
    and inserts/updates non-duplicate questions into the database.
    Safe to run multiple times.
    """
    if not os.path.exists(json_path):
        print(f"[ERROR] Question file not found: {json_path}")
        return None

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            questions_data = json.load(f)
    except Exception as e:
        print(f"[ERROR] Failed to parse JSON from {json_path}: {e}")
        return None

    is_valid, error_msg = validate_question_data(
        questions_data, require_skill_tags=(role_slug is not None)
    )
    if not is_valid:
        print(f"[VALIDATION ERROR] Seeding aborted: {error_msg}")
        return None

    if app is None:
        app = create_app()

    with app.app_context():
        stats = _upsert_question_list(questions_data, role_slug=role_slug)

    label = f"role:{role_slug}" if role_slug else "generic"
    print(f"[SUCCESS] Question seeding ({label}) completed:")
    print(f" - HR Questions Added:         {stats['added']['HR']}")
    print(f" - Technical Questions Added:  {stats['added']['technical']}")
    print(f" - Behavioral Questions Added: {stats['added']['behavioral']}")
    print(f" - Coding Questions Added:     {stats['added']['coding']}")
    print(f" - Updated (Existing):         {stats['updated']}")
    print(f" - Skipped (Unchanged):        {stats['skipped']}")
    print(f" - Total Processed:            {stats['total_in_file']}")

    return stats


def seed_role_questions(roles_dir="data/role_questions", app=None):
    """Seeds all role-specific question banks listed in data/roles.json."""
    roles = load_roles()
    if app is None:
        app = create_app()

    summary = {}
    for role in roles:
        slug = role["slug"]
        path = os.path.join(roles_dir, f"{slug}.json")
        if not os.path.exists(path):
            print(f"[WARNING] Missing role question file: {path}")
            continue
        res = seed_questions(json_path=path, app=app, role_slug=slug)
        if res is None:
            return None
        summary[slug] = res
    return summary


if __name__ == "__main__":
    app_instance = create_app()
    generic_result = seed_questions(app=app_instance)
    if generic_result is None:
        sys.exit(1)
    role_result = seed_role_questions(app=app_instance)
    if role_result is None:
        sys.exit(1)
