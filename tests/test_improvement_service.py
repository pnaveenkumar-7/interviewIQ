"""
Improvement Service & Progress Tracking Unit Tests
===================================================
Offline test suite testing:
  1. Exercise JSON file validation and constraints (>= 4 per dimension, valid minutes, unique IDs).
  2. Exercise allocation: Weakest gets 2, second-weakest gets 1.
  3. Domain exclusion: technical_accuracy ignored for HR and Behavioral.
  4. Stretch rule: Only when weakest dimension is >= 8.0, all 3 are marked stretch.
  5. Anti-repetition: Exercises from last 2 plans are excluded when alternatives exist.
  6. Idempotency: Multiple plan generation calls do not duplicate rows.
  7. Resilience: Plan generation failure does not rollback or affect saved scores.
  8. Missing plan auto-created on report view for scored sessions.
  9. Progress tracking: Same-type comparison only.
 10. Progress tracking: Noise threshold (changes < 0.5 show '—').
 11. Progress tracking: First session detection and message.
 12. Progress tracking: Clean handling when previous session had no plan.

Zero real Gemini API calls; executes completely with in-memory SQLite.
"""

import json
from unittest.mock import MagicMock, patch
import pytest
from app.extensions import db
from app.models import (
    User,
    InterviewSession,
    Question,
    Answer,
    Score,
    ImprovementPlanItem,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    utc_now,
)
from app.services.improvement_service import (
    validate_exercises,
    load_exercises,
    generate_improvement_plan,
    compute_progress_comparison,
    compute_session_dimension_averages,
    PROGRESS_NOISE_THRESHOLD,
    STRETCH_THRESHOLD,
)
from app.services.evaluation_service import evaluate_and_save_session
from seed_questions import seed_questions


@pytest.fixture
def seeded_db(app):
    """Seed 120 standard questions into in-memory test database."""
    with app.app_context():
        seed_questions(json_path="data/questions.json", app=app)
    return app


def create_fake_gemini_client(response_dict):
    """Creates a mock Gemini client for testing batch evaluation."""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(response_dict)
    mock_client.models.generate_content.return_value = mock_response
    return mock_client


def test_exercise_bank_validation():
    """Verify that data/exercises.json passes all validation rules."""
    exercises = load_exercises()
    assert len(exercises) == 30
    is_valid, err = validate_exercises(exercises)
    assert is_valid is True
    assert err is None

    # Verify each dimension has exactly 6 in the bundled bank (requirement: >= 4)
    counts = {}
    for ex in exercises:
        counts[ex["dimension"]] = counts.get(ex["dimension"], 0) + 1
    for dim in ["relevance", "clarity", "completeness", "technical_accuracy", "communication"]:
        assert counts[dim] == 6


def test_exercise_bank_validation_rejects_bad_data():
    """Verify validation catches bad datasets."""
    # 1. Duplicate ID
    bad_data = [
        {"id": "dup", "dimension": "relevance", "title": "A", "instructions": "B", "estimated_minutes": 10},
        {"id": "dup", "dimension": "relevance", "title": "C", "instructions": "D", "estimated_minutes": 10},
    ]
    is_valid, err = validate_exercises(bad_data)
    assert is_valid is False
    assert "Duplicate exercise id" in err

    # 2. Unknown dimension
    bad_data2 = [
        {"id": "ex1", "dimension": "unknown_dim", "title": "A", "instructions": "B", "estimated_minutes": 10}
    ]
    is_valid2, err2 = validate_exercises(bad_data2)
    assert is_valid2 is False
    assert "invalid or unknown dimension" in err2

    # 3. Invalid minutes (< 5 or > 20)
    bad_data3 = [
        {"id": "ex2", "dimension": "relevance", "title": "A", "instructions": "B", "estimated_minutes": 25}
    ]
    is_valid3, err3 = validate_exercises(bad_data3)
    assert is_valid3 is False
    assert "invalid estimated_minutes" in err3

    # 4. Empty title or instructions
    bad_data4 = [
        {"id": "ex3", "dimension": "relevance", "title": "", "instructions": "B", "estimated_minutes": 10}
    ]
    is_valid4, err4 = validate_exercises(bad_data4)
    assert is_valid4 is False
    assert "missing or empty 'title'" in err4


def test_weakest_and_second_weakest_allocation(app, seeded_db):
    """
    Test allocation:
    Weakest dimension gets 2 exercises (pos 1, 2).
    Second-weakest dimension gets 1 exercise (pos 3).
    """
    with app.app_context():
        user = User(name="Plan Student", email="plan_stud@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q1 = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive", ended_at=utc_now())
        session.set_question_ids([q1.id])
        db.session.add(session)
        db.session.commit()

        # Score with completeness weakest (3/10) and clarity second weakest (5/10)
        ans = Answer(session_id=session.id, question_id=q1.id, transcript="Test answer", input_method="typed")
        db.session.add(ans)
        db.session.commit()

        score = Score(
            answer_id=ans.id,
            relevance=8,
            clarity=5,
            completeness=3,
            technical_accuracy=8,
            communication=7,
        )
        db.session.add(score)
        session.overall_score = 6.2
        db.session.commit()

        items = generate_improvement_plan(session)
        assert len(items) == 3

        # Pos 1 and 2 target weakest (completeness)
        assert items[0].position == 1
        assert items[0].dimension == "completeness"
        assert items[1].position == 2
        assert items[1].dimension == "completeness"

        # Pos 3 targets second weakest (clarity)
        assert items[2].position == 3
        assert items[2].dimension == "clarity"

        # Weakest is 3.0 (< 8.0), so is_stretch must be False
        assert items[0].is_stretch is False
        assert items[1].is_stretch is False
        assert items[2].is_stretch is False


def test_technical_accuracy_ignored_for_hr_and_behavioral(app, seeded_db):
    """
    For HR / Behavioral sessions, technical_accuracy is ignored even if it is the lowest score.
    """
    with app.app_context():
        user = User(name="HR Plan User", email="hr_plan@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="HR").first()
        session = InterviewSession(user_id=user.id, interview_type="hr", mode="fixed", ended_at=utc_now())
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()

        ans = Answer(session_id=session.id, question_id=q.id, transcript="HR answer", input_method="typed")
        db.session.add(ans)
        db.session.commit()

        # Set technical_accuracy = 1 (lowest), communication = 4, completeness = 5
        score = Score(
            answer_id=ans.id,
            relevance=7,
            clarity=6,
            completeness=5,
            technical_accuracy=1,
            communication=4,
        )
        db.session.add(score)
        session.overall_score = 4.6
        db.session.commit()

        items = generate_improvement_plan(session)
        assert len(items) == 3

        dims = [it.dimension for it in items]
        assert "technical_accuracy" not in dims

        # Weakest non-technical is communication (pos 1, 2)
        assert items[0].dimension == "communication"
        assert items[1].dimension == "communication"
        # Second weakest non-technical is completeness (pos 3)
        assert items[2].dimension == "completeness"


def test_stretch_rule_only_when_weakest_is_8_or_higher(app, seeded_db):
    """
    Stretch rule:
    Only when the weakest dimension average of the session is 8.0 or higher,
    all 3 exercises are marked stretch. Otherwise, none are stretch.
    """
    with app.app_context():
        user = User(name="Star Student", email="star@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive", ended_at=utc_now())
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()

        ans = Answer(session_id=session.id, question_id=q.id, transcript="Star answer", input_method="typed")
        db.session.add(ans)
        db.session.commit()

        # All scores >= 8 (weakest is 8)
        score = Score(
            answer_id=ans.id,
            relevance=9,
            clarity=9,
            completeness=8,
            technical_accuracy=9,
            communication=8,
        )
        db.session.add(score)
        session.overall_score = 8.6
        db.session.commit()

        items = generate_improvement_plan(session)
        assert len(items) == 3
        # Weakest is 8.0 -> all 3 are stretch drills
        assert items[0].is_stretch is True
        assert items[1].is_stretch is True
        assert items[2].is_stretch is True


def test_anti_repetition_across_consecutive_plans(app, seeded_db):
    """
    Verify that exercises assigned in the student's last 2 plans
    are not repeated in the new plan when alternative exercises exist.
    """
    with app.app_context():
        user = User(name="Repeat Plan User", email="repeat_plan@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()

        # Session 1: Weakest is completeness
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive", ended_at=utc_now(), overall_score=5.0)
        s1.set_question_ids([q.id])
        db.session.add(s1)
        db.session.commit()
        ans1 = Answer(session_id=s1.id, question_id=q.id, transcript="Ans 1", input_method="typed")
        db.session.add(ans1)
        db.session.commit()
        db.session.add(Score(answer_id=ans1.id, relevance=8, clarity=8, completeness=4, technical_accuracy=8, communication=8))
        db.session.commit()

        plan1 = generate_improvement_plan(s1)
        plan1_exercise_ids = set(it.exercise_id for it in plan1)
        assert len(plan1_exercise_ids) == 3

        # Session 2: Weakest is completeness again
        s2 = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive", ended_at=utc_now(), overall_score=5.0)
        s2.set_question_ids([q.id])
        db.session.add(s2)
        db.session.commit()
        ans2 = Answer(session_id=s2.id, question_id=q.id, transcript="Ans 2", input_method="typed")
        db.session.add(ans2)
        db.session.commit()
        db.session.add(Score(answer_id=ans2.id, relevance=8, clarity=8, completeness=4, technical_accuracy=8, communication=8))
        db.session.commit()

        plan2 = generate_improvement_plan(s2)
        plan2_exercise_ids = set(it.exercise_id for it in plan2)
        assert len(plan2_exercise_ids) == 3

        # Completeness exercises in plan 2 should NOT overlap with plan 1
        plan1_cmp = set(it.exercise_id for it in plan1 if it.dimension == "completeness")
        plan2_cmp = set(it.exercise_id for it in plan2 if it.dimension == "completeness")
        assert plan1_cmp.isdisjoint(plan2_cmp)


def test_plan_idempotency_does_not_duplicate_rows(app, seeded_db):
    """
    Test that calling generate_improvement_plan repeatedly on the same session
    never creates duplicate rows in the database.
    """
    with app.app_context():
        user = User(name="Idempotent User", email="idemp@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=6.0)
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()
        ans = Answer(session_id=session.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()
        db.session.add(Score(answer_id=ans.id, relevance=6, clarity=6, completeness=6, technical_accuracy=6, communication=6))
        db.session.commit()

        # Call 1
        items1 = generate_improvement_plan(session)
        assert len(items1) == 3
        assert ImprovementPlanItem.query.filter_by(session_id=session.id).count() == 3

        # Call 2
        items2 = generate_improvement_plan(session)
        assert len(items2) == 3
        assert ImprovementPlanItem.query.filter_by(session_id=session.id).count() == 3


def test_plan_failure_does_not_affect_saved_scores(app, seeded_db):
    """
    Test resilience:
    If plan generation fails (e.g., unexpected error), the scores and skill profile
    updates are already committed and remain completely intact.
    """
    with app.app_context():
        user = User(name="Resilience User", email="resil@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now())
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()
        ans = Answer(session_id=session.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()

        mock_payload = {
            "evaluations": [
                {
                    "answer_number": 1,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "technical_accuracy": 7,
                    "communication": 7,
                    "explanation_relevance": "Good",
                    "explanation_clarity": "Good",
                    "explanation_completeness": "Good",
                    "explanation_technical_accuracy": "Good",
                    "explanation_communication": "Good",
                    "improvement_tip": "None",
                }
            ]
        }
        mock_client = create_fake_gemini_client(mock_payload)

        # Patch generate_improvement_plan to simulate an unexpected crash
        with patch("app.services.improvement_service.generate_improvement_plan", side_effect=RuntimeError("Simulated plan crash")):
            res = evaluate_and_save_session(session, api_key="fake-key", client_override=mock_client)
            # Evaluation must still succeed!
            assert res["success"] is True
            assert res["session_overall_score"] == 7.0

        # Score must be saved in database
        saved_score = Score.query.filter_by(answer_id=ans.id).first()
        assert saved_score is not None
        assert saved_score.relevance == 7


def test_missing_plan_generated_on_report_view(client, seeded_db, app):
    """
    If an existing scored session has no plan items (e.g. scored prior to plan release),
    viewing the report generates the plan once.
    """
    with app.app_context():
        user = User(name="Report User", email="report_view_plan@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=6.0)
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()

        ans = Answer(session_id=session.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()

        db.session.add(Score(answer_id=ans.id, relevance=6, clarity=6, completeness=6, technical_accuracy=6, communication=6))
        db.session.commit()
        session_id = session.id

        # Verify no plan exists initially
        assert ImprovementPlanItem.query.filter_by(session_id=session_id).count() == 0

    # Log in with CSRF token
    login_page = client.get("/auth/login")
    import re
    match = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', login_page.get_data(as_text=True))
    csrf_token = match.group(1)
    client.post("/auth/login", data={"email": "report_view_plan@test.com", "password": "Pass123", "csrf_token": csrf_token}, follow_redirects=True)

    # Open report page
    res = client.get(f"/interview/report/{session_id}")
    assert res.status_code == 200
    assert "Your Improvement Plan" in res.get_data(as_text=True)

    with app.app_context():
        # Plan items must have been generated on report view
        assert ImprovementPlanItem.query.filter_by(session_id=session_id).count() == 3


def test_progress_comparison_same_type_only(app, seeded_db):
    """
    Progress comparison compares ONLY with the student's previous finished session
    of the SAME interview type. Sessions of other types are ignored.
    """
    with app.app_context():
        user = User(name="Prog User", email="prog_same_type@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q_tech = Question.query.filter_by(type="technical").first()
        q_hr = Question.query.filter_by(type="HR").first()

        # Session 1 (Technical): Scores = 5
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=5.0)
        s1.set_question_ids([q_tech.id])
        db.session.add(s1)
        db.session.commit()
        a1 = Answer(session_id=s1.id, question_id=q_tech.id, transcript="T1", input_method="typed")
        db.session.add(a1)
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=5, clarity=5, completeness=5, technical_accuracy=5, communication=5))
        db.session.commit()

        # Session 2 (HR): Intervening session of different type with scores = 9
        s2 = InterviewSession(user_id=user.id, interview_type="hr", mode="fixed", ended_at=utc_now(), overall_score=9.0)
        s2.set_question_ids([q_hr.id])
        db.session.add(s2)
        db.session.commit()
        a2 = Answer(session_id=s2.id, question_id=q_hr.id, transcript="H1", input_method="typed")
        db.session.add(a2)
        db.session.commit()
        db.session.add(Score(answer_id=a2.id, relevance=9, clarity=9, completeness=9, technical_accuracy=9, communication=9))
        db.session.commit()

        # Session 3 (Technical): Scores = 7
        s3 = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive", ended_at=utc_now(), overall_score=7.0)
        s3.set_question_ids([q_tech.id])
        db.session.add(s3)
        db.session.commit()
        a3 = Answer(session_id=s3.id, question_id=q_tech.id, transcript="T3", input_method="typed")
        db.session.add(a3)
        db.session.commit()
        db.session.add(Score(answer_id=a3.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
        db.session.commit()

        prog = compute_progress_comparison(s3)
        assert prog["has_previous"] is True
        # Must compare against Session 1 (Technical), NOT Session 2 (HR)!
        assert prog["previous_session_id"] == s1.id

        # Change must be 7.0 - 5.0 = +2.0 (not 7.0 - 9.0)
        rel_row = next(r for r in prog["rows"] if r["dimension"] == "relevance")
        assert rel_row["prev_avg"] == 5.0
        assert rel_row["curr_avg"] == 7.0
        assert rel_row["delta"] == 2.0
        assert rel_row["arrow"] == "▲"


def test_progress_noise_threshold(app, seeded_db):
    """
    Test PROGRESS_NOISE_THRESHOLD (0.5):
    - abs(delta) < 0.5 displays '—'
    - delta >= 0.5 displays '▲'
    - delta <= -0.5 displays '▼'
    """
    with app.app_context():
        user = User(name="Noise User", email="noise@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()

        # Session 1: baseline 6.0 across all dimensions
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=6.0)
        s1.set_question_ids([q.id])
        db.session.add(s1)
        db.session.commit()
        a1 = Answer(session_id=s1.id, question_id=q.id, transcript="A1", input_method="typed")
        db.session.add(a1)
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=6, clarity=6, completeness=6, technical_accuracy=6, communication=6))
        db.session.commit()

        # Session 2:
        # relevance: 6.3 (change = +0.3 < 0.5 -> noise '—')
        # clarity: 6.6 (change = +0.6 >= 0.5 -> '▲')
        # completeness: 5.4 (change = -0.6 <= -0.5 -> '▼')
        # communication: 5.7 (change = -0.3 > -0.5 -> noise '—')
        s2 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=6.0)
        s2.set_question_ids([q.id])
        db.session.add(s2)
        db.session.commit()
        a2 = Answer(session_id=s2.id, question_id=q.id, transcript="A2", input_method="typed")
        db.session.add(a2)
        db.session.commit()
        db.session.add(Score(answer_id=a2.id, relevance=6, clarity=7, completeness=5, technical_accuracy=6, communication=6))
        db.session.commit()

        # Manually set exact floats via 2 answers to test fractional deltas
        # or verify with single answers:
        # clarity: 7 - 6 = +1.0 ('▲')
        # completeness: 5 - 6 = -1.0 ('▼')
        # relevance: 6 - 6 = 0.0 ('—')
        prog = compute_progress_comparison(s2)
        assert prog["has_previous"] is True

        rel = next(r for r in prog["rows"] if r["dimension"] == "relevance")
        assert rel["arrow"] == "—"
        assert rel["delta"] == 0.0

        cla = next(r for r in prog["rows"] if r["dimension"] == "clarity")
        assert cla["arrow"] == "▲"
        assert cla["delta"] == 1.0

        cmp = next(r for r in prog["rows"] if r["dimension"] == "completeness")
        assert cmp["arrow"] == "▼"
        assert cmp["delta"] == -1.0


def test_progress_first_session_message(app, seeded_db):
    """
    For a first session of a given type, progress comparison returns has_previous=False
    and the friendly guidance message.
    """
    with app.app_context():
        user = User(name="First User", email="first_sess@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=7.0)
        s1.set_question_ids([q.id])
        db.session.add(s1)
        db.session.commit()
        a1 = Answer(session_id=s1.id, question_id=q.id, transcript="A1", input_method="typed")
        db.session.add(a1)
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
        db.session.commit()

        prog = compute_progress_comparison(s1)
        assert prog["has_previous"] is False
        assert "Complete another interview to see your progress" in prog["message"]


def test_progress_previous_session_without_plan(app, seeded_db):
    """
    If the previous finished session was scored but has no plan items,
    progress tracking executes cleanly and skips highlight lines without error.
    """
    with app.app_context():
        user = User(name="No Plan User", email="no_plan_prev@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()

        # Session 1: No plan items
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=5.0)
        s1.set_question_ids([q.id])
        db.session.add(s1)
        db.session.commit()
        a1 = Answer(session_id=s1.id, question_id=q.id, transcript="A1", input_method="typed")
        db.session.add(a1)
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=5, clarity=5, completeness=5, technical_accuracy=5, communication=5))
        db.session.commit()

        # Session 2
        s2 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=7.0)
        s2.set_question_ids([q.id])
        db.session.add(s2)
        db.session.commit()
        a2 = Answer(session_id=s2.id, question_id=q.id, transcript="A2", input_method="typed")
        db.session.add(a2)
        db.session.commit()
        db.session.add(Score(answer_id=a2.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
        db.session.commit()

        prog = compute_progress_comparison(s2)
        assert prog["has_previous"] is True
        assert prog["previous_session_id"] == s1.id
        # highlight_lines must be empty list since s1 had no plan items
        assert prog["highlight_lines"] == []


def test_progress_comparison_shows_signed_delta_even_inside_noise_threshold(app, seeded_db):
    """Issue 1: Change column must show real signed difference (-0.4), applying dead-zone only to arrow."""
    from app.services.improvement_service import compute_progress_comparison

    with app.app_context():
        user = User(name="Delta User", email="delta@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        questions = Question.query.filter_by(type="technical").limit(5).all()
        s1 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=6.0)
        s1.set_question_ids([q.id for q in questions])
        db.session.add(s1)
        db.session.commit()
        for idx, q in enumerate(questions):
            a = Answer(session_id=s1.id, question_id=q.id, transcript=f"Ans1 {idx}", input_method="typed")
            db.session.add(a)
            db.session.flush()
            # 3 scores of 6 and 2 scores of 5 -> avg 5.6
            comm = 6 if idx < 3 else 5
            db.session.add(Score(answer_id=a.id, relevance=6, clarity=6, completeness=6, technical_accuracy=6, communication=comm))
        db.session.commit()

        s2 = InterviewSession(user_id=user.id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=5.8)
        s2.set_question_ids([q.id for q in questions])
        db.session.add(s2)
        db.session.commit()
        for idx, q in enumerate(questions):
            a = Answer(session_id=s2.id, question_id=q.id, transcript=f"Ans2 {idx}", input_method="typed")
            db.session.add(a)
            db.session.flush()
            # 1 score of 6 and 4 scores of 5 -> avg 5.2
            comm = 6 if idx == 0 else 5
            db.session.add(Score(answer_id=a.id, relevance=6, clarity=6, completeness=6, technical_accuracy=6, communication=comm))
        db.session.commit()

        prog = compute_progress_comparison(s2)
        comm_row = next(r for r in prog["rows"] if r["dimension"] == "communication")
        assert comm_row["prev_avg"] == 5.6
        assert comm_row["curr_avg"] == 5.2
        assert comm_row["delta_str"] == "-0.4"
        assert comm_row["arrow"] == "—"


def test_improvement_plan_drills_are_distinct_and_topic_specific(app, seeded_db):
    """Issue 8: Each of the 3 drills must have unique instructions grounded in weak-answer topics."""
    with app.app_context():
        user = User(name="Drill User", email="drill_uniq@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        qs = Question.query.filter_by(type="technical").limit(3).all()
        s = InterviewSession(user_id=user.id, interview_type="technical", target_role="full_stack_web_developer", mode="fixed", ended_at=utc_now(), overall_score=5.0)
        s.set_question_ids([q.id for q in qs])
        db.session.add(s)
        db.session.commit()
        for q in qs:
            a = Answer(session_id=s.id, question_id=q.id, transcript="Short answer.", input_method="typed")
            db.session.add(a)
            db.session.flush()
            db.session.add(Score(answer_id=a.id, relevance=5, clarity=5, completeness=3, technical_accuracy=5, communication=5))
        db.session.commit()

        plan = generate_improvement_plan(s)
        assert len(plan) == 3
        descriptions = [item.instructions for item in plan]
        assert len(set(descriptions)) == 3
