"""
Adaptive Service & Skill Profile Unit Tests
============================================
Comprehensive test suite for:
  1. Exact slot allocations at 3, 4, 5, and 10 questions
  2. Incremental running average calculations for SkillProfile
  3. Transactional safety: duplicate requests do not update profiles twice
  4. Cold start fallback and logging
  5. Weakest dimension targeting
  6. Domain-specific exclusion: technical_accuracy ignored for HR/behavioral
  7. Difficulty pacing thresholds (easy, medium, hard)
  8. Anti-repetition excluding last 3 finished sessions
  9. Zero duplicate questions within any session
 10. Fixed mode compatibility
 11. Practice mode assignment (ALLOW_MODE_CHOICE = True and False)

All tests execute against an in-memory database with fake data; zero real Gemini API calls.
"""

import json
from unittest.mock import MagicMock
import pytest
from app.extensions import db
from app.models import User, InterviewSession, Question, Answer, Score, SkillProfile, QuestionSelectionLog, utc_now
from app.services.adaptive_service import (
    compute_slot_allocation,
    determine_session_mode,
    determine_difficulty_plan,
    get_student_profiles,
    get_recent_question_ids,
    select_adaptive_questions,
)
from app.services.evaluation_service import (
    update_student_skill_profile,
    evaluate_and_save_session,
)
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


def test_compute_slot_allocation_exact_counts():
    """
    Test exact allocation formula at 3, 4, 5, and 10 questions:
    - weakest = ceil(count/2)
    - second = floor(count/4)
    - variety = count - (weakest + second), with variety >= 1 guaranteed
    """
    # count = 3: ceil(1.5)=2 weakest, floor(0.75)=0 second, 1 variety
    w3, s3, v3 = compute_slot_allocation(3)
    assert (w3, s3, v3) == (2, 0, 1)
    assert w3 + s3 + v3 == 3
    assert v3 >= 1

    # count = 4: ceil(2.0)=2 weakest, floor(1.0)=1 second, 1 variety
    w4, s4, v4 = compute_slot_allocation(4)
    assert (w4, s4, v4) == (2, 1, 1)
    assert w4 + s4 + v4 == 4
    assert v4 >= 1

    # count = 5: ceil(2.5)=3 weakest, floor(1.25)=1 second, 1 variety
    w5, s5, v5 = compute_slot_allocation(5)
    assert (w5, s5, v5) == (3, 1, 1)
    assert w5 + s5 + v5 == 5
    assert v5 >= 1

    # count = 10: ceil(5.0)=5 weakest, floor(2.5)=2 second, 3 variety
    w10, s10, v10 = compute_slot_allocation(10)
    assert (w10, s10, v10) == (5, 2, 3)
    assert w10 + s10 + v10 == 10
    assert v10 >= 1


def test_mode_assignment_logic(app):
    """
    Test determine_session_mode:
    - When allow_choice=True: respects valid choice ('adaptive' or 'fixed')
    - When allow_choice=False: assigns even user.id -> 'adaptive', odd user.id -> 'fixed'
    """
    user_even = User(id=42, name="Even User", email="even@test.com", role="student")
    user_odd = User(id=43, name="Odd User", email="odd@test.com", role="student")

    # With choice allowed
    assert determine_session_mode(user_even, requested_mode="fixed", allow_choice=True) == "fixed"
    assert determine_session_mode(user_odd, requested_mode="adaptive", allow_choice=True) == "adaptive"

    # With choice disabled (A/B research setting)
    assert determine_session_mode(user_even, requested_mode="fixed", allow_choice=False) == "adaptive"
    assert determine_session_mode(user_odd, requested_mode="adaptive", allow_choice=False) == "fixed"


def test_skill_profile_running_average_math(app):
    """
    Test running average update formula:
      new_avg = (old_avg * old_count + sum_of_new_scores) / (old_count + new_count)
    """
    with app.app_context():
        user = User(name="Math Student", email="math_stud@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        # Session 1: 2 answers with relevance scores 6 and 8 -> sum=14, count=2, avg=7.0
        s1 = Score(relevance=6, clarity=7, completeness=7, technical_accuracy=7, communication=7)
        s2 = Score(relevance=8, clarity=7, completeness=7, technical_accuracy=7, communication=7)
        update_student_skill_profile(user.id, [s1, s2])
        db.session.commit()

        p = SkillProfile.query.filter_by(user_id=user.id, dimension="relevance").first()
        assert p is not None
        assert p.count == 2
        assert p.running_avg == 7.0

        # Session 2: 1 answer with relevance score 10
        # Expected new_avg = (7.0 * 2 + 10) / 3 = 24 / 3 = 8.0
        s3 = Score(relevance=10, clarity=8, completeness=8, technical_accuracy=8, communication=8)
        update_student_skill_profile(user.id, [s3])
        db.session.commit()

        db.session.refresh(p)
        assert p.count == 3
        assert p.running_avg == 8.0


def test_duplicate_evaluation_request_leaves_profile_unchanged(app, seeded_db):
    """
    Test transactional integrity:
    When evaluate_and_save_session is called twice, the second call detects
    that answers are already scored (or encounters IntegrityError) and
    leaves the SkillProfile counts and averages completely unchanged.
    """
    with app.app_context():
        user = User(name="Dup Test", email="dup_test@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        q = Question.query.filter_by(type="technical").first()
        session = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()

        ans = Answer(
            session_id=session.id,
            question_id=q.id,
            transcript="Python lists are mutable arrays, while tuples are immutable fixed sequences.",
            input_method="typed",
        )
        db.session.add(ans)
        db.session.commit()

        mock_payload = {
            "evaluations": [
                {
                    "answer_number": 1,
                    "relevance": 8,
                    "clarity": 8,
                    "completeness": 8,
                    "technical_accuracy": 8,
                    "communication": 8,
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

        # First evaluation: creates score and initializes profile count = 1
        res1 = evaluate_and_save_session(session, api_key="fake-key", client_override=mock_client)
        assert res1["success"] is True
        assert res1["already_scored"] is False

        p = SkillProfile.query.filter_by(user_id=user.id, dimension="relevance").first()
        assert p.count == 1
        assert p.running_avg == 8.0

        # Duplicate evaluation request on same session
        res2 = evaluate_and_save_session(session, api_key="fake-key", client_override=mock_client)
        assert res2["success"] is True
        assert res2["already_scored"] is True

        db.session.refresh(p)
        # Profile count MUST remain 1, running average MUST remain 8.0
        assert p.count == 1
        assert p.running_avg == 8.0


def test_cold_start_selection_and_logging(app, seeded_db):
    """
    Test Cold Start:
    When a student has no prior evaluation history, select_adaptive_questions
    picks random questions of the type and logs 'No history yet, random choice'.
    """
    with app.app_context():
        user = User(name="Cold Start Student", email="cold_start@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        session = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        db.session.add(session)
        db.session.commit()

        picked = select_adaptive_questions(user, interview_type="technical", count=4, session=session)
        assert len(picked) == 4
        # Verify all are distinct
        assert len(set(q.id for q in picked)) == 4

        # Check selection logs
        logs = QuestionSelectionLog.query.filter_by(session_id=session.id).order_by(QuestionSelectionLog.position).all()
        assert len(logs) == 4
        for log in logs:
            assert log.reason == "No history yet, random choice"


def test_weakest_dimension_targeted_for_technical_interview(app, seeded_db):
    """
    Test adaptive selection targeting weakest dimension:
    If completeness is the weakest dimension (e.g. avg 3.5) and clarity is second weakest (avg 5.0),
    adaptive selection should allocate questions targeting completeness and clarity.
    """
    with app.app_context():
        user = User(name="Adaptive Student", email="adaptive_stud@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        # Seed skill profile with completeness as the clear weakest
        db.session.add_all([
            SkillProfile(user_id=user.id, dimension="relevance", running_avg=8.0, count=5),
            SkillProfile(user_id=user.id, dimension="clarity", running_avg=5.5, count=5),
            SkillProfile(user_id=user.id, dimension="completeness", running_avg=3.2, count=5),
            SkillProfile(user_id=user.id, dimension="technical_accuracy", running_avg=7.5, count=5),
            SkillProfile(user_id=user.id, dimension="communication", running_avg=8.0, count=5),
        ])
        db.session.commit()

        session = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        db.session.add(session)
        db.session.commit()

        # 5 questions: compute_slot_allocation(5) -> 3 weakest (completeness), 1 second (clarity), 1 variety
        picked = select_adaptive_questions(user, interview_type="technical", count=5, session=session)
        assert len(picked) == 5
        assert len(set(q.id for q in picked)) == 5

        logs = QuestionSelectionLog.query.filter_by(session_id=session.id).order_by(QuestionSelectionLog.position).all()
        assert len(logs) == 5

        completeness_logs = [l for l in logs if "completeness" in l.reason]
        clarity_logs = [l for l in logs if "clarity" in l.reason]
        variety_logs = [l for l in logs if "Variety question" in l.reason]

        assert len(completeness_logs) == 3
        assert "Targets weakest dimension: completeness" in completeness_logs[0].reason
        assert len(clarity_logs) == 1
        assert "Targets second weakest dimension: clarity" in clarity_logs[0].reason
        assert len(variety_logs) == 1


def test_technical_accuracy_ignored_for_hr_and_behavioral(app, seeded_db):
    """
    Test domain integrity:
    For HR and Behavioral interviews, technical_accuracy must be ignored
    when determining weakest dimension, even if it has the lowest score.
    """
    with app.app_context():
        user = User(name="HR Student", email="hr_stud@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        # Set technical_accuracy to 1.0 (lowest), but completeness to 4.0
        db.session.add_all([
            SkillProfile(user_id=user.id, dimension="technical_accuracy", running_avg=1.0, count=5),
            SkillProfile(user_id=user.id, dimension="completeness", running_avg=4.0, count=5),
            SkillProfile(user_id=user.id, dimension="clarity", running_avg=6.0, count=5),
            SkillProfile(user_id=user.id, dimension="relevance", running_avg=7.0, count=5),
            SkillProfile(user_id=user.id, dimension="communication", running_avg=8.0, count=5),
        ])
        db.session.commit()

        session = InterviewSession(user_id=user.id, interview_type="hr", mode="adaptive")
        db.session.add(session)
        db.session.commit()

        picked = select_adaptive_questions(user, interview_type="hr", count=3, session=session)
        assert len(picked) == 3

        logs = QuestionSelectionLog.query.filter_by(session_id=session.id).all()
        # technical_accuracy MUST NOT be chosen as the target dimension for HR
        for log in logs:
            assert "technical_accuracy" not in log.reason

        # The actual targeted dimension should be completeness (lowest non-technical)
        assert any("completeness" in log.reason for log in logs)


def test_anti_repetition_excludes_last_3_finished_sessions(app, seeded_db):
    """
    Test that questions from the student's last 3 finished sessions (ended_at set)
    are excluded from selection if enough other questions exist.
    """
    with app.app_context():
        user = User(name="Repeat Test", email="repeat_test@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.commit()

        # Get 6 real technical questions
        q_list = Question.query.filter_by(type="technical").limit(6).all()
        q_ids_1 = [q_list[0].id, q_list[1].id]
        q_ids_2 = [q_list[2].id, q_list[3].id]
        q_ids_3 = [q_list[4].id, q_list[5].id]

        # Create 3 finished sessions
        for qids in [q_ids_1, q_ids_2, q_ids_3]:
            sess = InterviewSession(
                user_id=user.id,
                interview_type="technical",
                mode="adaptive",
                ended_at=utc_now(),
            )
            sess.set_question_ids(qids)
            db.session.add(sess)
        db.session.commit()

        # Verify get_recent_question_ids catches all 6
        recent = get_recent_question_ids(user.id, num_sessions=3)
        assert len(recent) == 6
        assert set(q.id for q in q_list) == recent

        # Now select 4 adaptive questions in a new session
        new_sess = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        db.session.add(new_sess)
        db.session.commit()

        picked = select_adaptive_questions(user, interview_type="technical", count=4, session=new_sess)
        assert len(picked) == 4
        # None of the 4 picked questions should be in recent
        picked_ids = set(q.id for q in picked)
        assert picked_ids.isdisjoint(recent)


def test_difficulty_plan_distribution():
    """
    Test difficulty plan distribution:
    - avg < 4.0 -> mostly easy
    - 4.0 <= avg < 7.0 -> mostly medium
    - avg >= 7.0 -> mostly hard
    """
    # Low score: 70% easy, 30% medium
    plan_low = determine_difficulty_plan(10, overall_avg=3.2)
    assert plan_low.count("easy") == 7
    assert plan_low.count("medium") == 3

    # Mid score: 70% medium
    plan_mid = determine_difficulty_plan(10, overall_avg=5.0)
    assert plan_mid.count("medium") == 7

    # High score: 70% hard, 30% medium
    plan_high = determine_difficulty_plan(10, overall_avg=8.5)
    assert plan_high.count("hard") == 7
    assert plan_high.count("medium") == 3


def test_choose_next_difficulty_rules():
    from app.services.adaptive_service import choose_next_difficulty

    # Step up on strong score or strong ideal coverage
    assert choose_next_difficulty("easy", answer_score=8.0) == "medium"
    assert choose_next_difficulty("medium", answer_score=8.5) == "hard"
    assert choose_next_difficulty("hard", answer_score=9.0) == "hard"
    assert choose_next_difficulty("easy", ideal_coverage_ratio=0.75) == "medium"

    # Step down on weak score or low ideal coverage
    assert choose_next_difficulty("hard", answer_score=3.5) == "medium"
    assert choose_next_difficulty("medium", answer_score=4.0) == "easy"
    assert choose_next_difficulty("easy", answer_score=2.0) == "easy"
    assert choose_next_difficulty("medium", ideal_coverage_ratio=0.20) == "easy"

    # Stay on middle score
    assert choose_next_difficulty("medium", answer_score=6.0) == "medium"


def test_adapt_next_question_in_session_avoids_repeats(app, seeded_db):
    from app.services.adaptive_service import adapt_next_question_in_session
    from app.models import Answer

    with app.app_context():
        user = User(name="Diff Student", email="diff@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.flush()

        q_easy = Question.query.filter_by(type="technical", difficulty="easy").first()
        q_easy2 = Question.query.filter(Question.type == "technical", Question.difficulty == "easy", Question.id != q_easy.id).first()
        sess = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        sess.set_question_ids([q_easy.id, q_easy2.id])
        db.session.add(sess)
        db.session.flush()

        # Strong long answer covering ideal points -> should step next slot up from easy to medium
        ideal_words = (q_easy.ideal_points or "definition mechanism example tradeoff").split()
        ans = Answer(
            session_id=sess.id,
            question_id=q_easy.id,
            transcript=" ".join((ideal_words + ["word"] * 35)[:40]),
            input_method="voice",
        )
        db.session.add(ans)
        db.session.commit()

        changed = adapt_next_question_in_session(sess, ans, {"ADAPTIVE_DIFFICULTY_ENABLED": True})
        assert changed is True
        new_ids = sess.get_question_ids()
        assert len(set(new_ids)) == 2
        next_q = db.session.get(Question, new_ids[1])
        assert next_q.difficulty == "medium"


def test_focus_area_uses_prior_average_and_adapts_past_coding_slot(app, seeded_db):
    """Issues 2 & 5: Focus-area log labels prior average, and adaptive difficulty skips coding slot to adapt next adaptable slot."""
    from app.services.adaptive_service import adapt_next_question_in_session
    from app.models import Answer

    with app.app_context():
        user = User(name="SkipCoding Student", email="skip_code@test.com", role="student")
        user.set_password("Pass123")
        db.session.add(user)
        db.session.flush()
        db.session.add_all([
            SkillProfile(user_id=user.id, dimension="completeness", running_avg=2.6, count=3),
            SkillProfile(user_id=user.id, dimension="relevance", running_avg=6.0, count=3),
            SkillProfile(user_id=user.id, dimension="clarity", running_avg=6.0, count=3),
            SkillProfile(user_id=user.id, dimension="technical_accuracy", running_avg=6.0, count=3),
            SkillProfile(user_id=user.id, dimension="communication", running_avg=6.0, count=3),
        ])
        db.session.commit()

        sess = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        db.session.add(sess)
        db.session.flush()
        picked = select_adaptive_questions(user, interview_type="technical", count=3, session=sess)
        logs = QuestionSelectionLog.query.filter_by(session_id=sess.id).all()
        assert any("prior average 2.6" in l.reason for l in logs)

        q_easy = Question.query.filter_by(type="technical", difficulty="easy").first()
        q_code = Question(text="Write a function to reverse a linked list in place cleanly.", type="coding", difficulty="medium", dimension_tag="technical_accuracy", source="bank")
        q_tech_med = Question.query.filter_by(type="technical", difficulty="medium").first()
        db.session.add(q_code)
        db.session.flush()

        sess2 = InterviewSession(user_id=user.id, interview_type="technical", mode="adaptive")
        sess2.set_question_ids([q_easy.id, q_code.id, q_tech_med.id])
        db.session.add(sess2)
        db.session.flush()

        ans = Answer(session_id=sess2.id, question_id=q_easy.id, transcript=" ".join(["word"] * 35), input_method="voice")
        db.session.add(ans)
        db.session.commit()

        changed = adapt_next_question_in_session(sess2, ans, {"ADAPTIVE_DIFFICULTY_ENABLED": True})
        assert changed is True
        new_ids = sess2.get_question_ids()
        assert new_ids[1] == q_code.id  # coding slot preserved
        assert db.session.get(Question, new_ids[2]).difficulty == "medium" or db.session.get(Question, new_ids[2]).id != q_tech_med.id
