import json
import re
from unittest.mock import MagicMock
import pytest
from app.extensions import db
from app.models import (
    User,
    InterviewSession,
    Question,
    Answer,
    Score,
    SkillProfile,
    ImprovementPlanItem,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
)
from app.services.speech_analysis import (
    UNANSWERED_TRANSCRIPT,
    is_unanswered_transcript,
    words_per_minute,
    count_fillers,
)
from app.services.evaluation_service import evaluate_and_save_session
from app.services.adaptive_service import get_student_profiles
from seed_questions import seed_questions


def extract_csrf_token(response):
    """Helper to extract CSRF token from HTML response."""
    html = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert match is not None, "CSRF token not found in response HTML"
    return match.group(1)


@pytest.fixture
def seeded_db(app):
    """Seed question bank in test database."""
    with app.app_context():
        seed_questions(json_path="data/questions.json", app=app)
    return app


def create_and_login_user(client, app, name="Student Voice Tester", email="voicetest@test.com"):
    """Helper to register and log in a user with a fresh session."""
    with app.app_context():
        user = User.query.filter_by(email=email).first()
        if not user:
            user = User(name=name, email=email, role="student")
            user.set_password("Password123")
            db.session.add(user)
            db.session.flush()
            db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
            db.session.commit()
        user_id = user.id

    with client.session_transaction() as sess:
        sess.clear()

    res = client.get("/auth/login")
    token = extract_csrf_token(res)
    client.post("/auth/login", data={
        "csrf_token": token,
        "email": email,
        "password": "Password123"
    })
    return user_id


def test_valid_voice_answer_timing_and_pauses(client, seeded_db):
    """
    Test submitting an answer with valid voice parameters:
    - input_method='voice'
    - speech_duration_ms=45000 (45s) -> started_at is calculated from ended_at - 45s
    - long_pause_count=4 -> saved in Answer.long_pause_count
    """
    create_and_login_user(client, seeded_db)

    # Start 3-question interview
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Get question 1
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)

    # Submit voice answer with 45 seconds duration and 4 long pauses
    res_submit = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Inheritance allows a class to inherit properties and methods from another class.",
        "input_method": "voice",
        "speech_duration_ms": "45000",
        "long_pause_count": "4"
    })
    assert res_submit.status_code == 302

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert len(session_obj.answers) == 1
        ans = session_obj.answers[0]

        assert ans.input_method == "voice"
        assert ans.long_pause_count == 4
        assert ans.ended_at is not None
        assert ans.started_at is not None

        # Verify time difference is approximately 45 seconds (45000 ms)
        diff_seconds = (ans.ended_at - ans.started_at).total_seconds()
        assert pytest.approx(diff_seconds, 0.5) == 45.0


def test_invalid_duration_ignored(client, seeded_db):
    """
    Test invalid duration handling:
    - Negative duration (< 0)
    - Duration exceeding 10 minutes (> 600,000 ms)
    - Non-integer string
    All invalid values must be safely ignored and started_at falls back to server ended_at.
    """
    create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "HR",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Case 1: Duration over 10 minutes (e.g. 700000 ms)
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "My strength is quick problem solving.",
        "input_method": "voice",
        "speech_duration_ms": "700000",
        "long_pause_count": "2"
    })

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        ans = session_obj.answers[0]
        # Over 10 mins ignored -> started_at equals ended_at
        diff = (ans.ended_at - ans.started_at).total_seconds()
        assert diff == 0.0

    # Case 2: Negative duration
    res_q2 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q2)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "I handle stress by planning ahead.",
        "input_method": "voice",
        "speech_duration_ms": "-500",
        "long_pause_count": "0"
    })

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        ans2 = session_obj.answers[1]
        diff = (ans2.ended_at - ans2.started_at).total_seconds()
        assert diff == 0.0

    # Case 3: Non-integer string
    res_q3 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q3)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Final answer without crashing.",
        "input_method": "voice",
        "speech_duration_ms": "invalid_duration_abc",
        "long_pause_count": "0"
    })

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        ans3 = session_obj.answers[2]
        diff = (ans3.ended_at - ans3.started_at).total_seconds()
        assert diff == 0.0


def test_invalid_long_pause_count_ignored(client, seeded_db):
    """
    Test that invalid long_pause_count values (< 0, > 100, non-integer)
    fall back to 0.
    """
    create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "behavioral",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Case: long_pause_count = 150 (> 100)
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Behavioral response text.",
        "input_method": "voice",
        "speech_duration_ms": "20000",
        "long_pause_count": "150"
    })

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        ans = session_obj.answers[0]
        # Should fall back to 0
        assert ans.long_pause_count == 0


def test_standard_typed_input_defaults(client, seeded_db):
    """
    Verify that standard typed input (without voice parameters)
    defaults to input_method='typed', long_pause_count=0.
    """
    create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Purely typed answer from keyboard."
    })

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        ans = session_obj.answers[0]
        assert ans.input_method == "typed"
        assert ans.long_pause_count == 0
        assert ans.started_at == ans.ended_at


def test_unanswered_voice_submission_and_speech_analysis_exclusion(client, seeded_db):
    """
    Verify Stage 13 unanswered handling:
    - Submitting with is_unanswered=1 and empty transcript records UNANSWERED_TRANSCRIPT
      with input_method='voice', wpm=None, filler_count=None, long_pause_count=0.
    - Speech analysis helpers never treat UNANSWERED_TRANSCRIPT as real speech.
    - Normal empty submissions without is_unanswered=1 are still rejected.
    """
    assert is_unanswered_transcript(UNANSWERED_TRANSCRIPT) is True
    assert words_per_minute(UNANSWERED_TRANSCRIPT, 30000) is None
    assert count_fillers(UNANSWERED_TRANSCRIPT) == (0, {})

    create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Normal empty submit (no is_unanswered=1) must still be rejected
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    res_empty = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "",
        "input_method": "voice",
    })
    assert "Answer cannot be empty." in res_empty.get_data(as_text=True)

    # Unanswered timeout submit (is_unanswered=1) records sentinel and advances to Q2
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    res_unans = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "",
        "input_method": "voice",
        "speech_duration_ms": "30000",
        "long_pause_count": "3",
        "is_unanswered": "1",
    })
    assert res_unans.status_code == 302

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert len(session_obj.answers) == 1
        ans = session_obj.answers[0]
        assert ans.transcript == UNANSWERED_TRANSCRIPT
        assert ans.input_method == "voice"
        assert ans.words_per_minute is None
        assert ans.filler_count == 0
        assert ans.long_pause_count == 0
        assert ans.started_at == ans.ended_at


def test_all_unanswered_session_skips_gemini_and_shows_message(client, seeded_db):
    """
    If ALL answers in a session are unanswered, Gemini and improvement plan
    must be skipped and the report page shows a clear message instead of a score.
    """
    user_id = create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "HR",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    for _ in range(3):
        res_q = client.get(f"/interview/session/{session_id}")
        token = extract_csrf_token(res_q)
        client.post(f"/interview/session/{session_id}", data={
            "csrf_token": token,
            "transcript": "",
            "input_method": "voice",
            "is_unanswered": "1",
        })

    # Report page should render clearly with no score and no evaluation spinner
    res_report = client.get(f"/interview/report/{session_id}")
    assert res_report.status_code == 200
    html = res_report.get_data(as_text=True)
    assert "No spoken answers were captured" in html
    assert "overall-score-display" not in html
    assert "eval-progress-container" not in html

    # evaluate_and_save_session must skip calling Gemini API client
    mock_client = MagicMock()
    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        eval_res = evaluate_and_save_session(
            session_obj,
            api_key="test-key",
            client_override=mock_client,
        )
        assert eval_res["success"] is True
        assert eval_res["all_unanswered"] is True
        assert eval_res["session_overall_score"] is None
        assert mock_client.models.generate_content.call_count == 0
        assert session_obj.overall_score is None
        assert Score.query.count() == 0
        assert ImprovementPlanItem.query.filter_by(session_id=session_id).count() == 0
        assert SkillProfile.query.filter_by(user_id=user_id).count() == 0


def test_mixed_unanswered_session_scores_lowest_and_preserves_skill_profile(client, seeded_db):
    """
    If some answers are answered and one is unanswered:
    - Mocked Gemini batch evaluation scores the unanswered answer with lowest scores (1)
      without failing schema validation.
    - SkillProfile and adaptive weakest-dimension logic only aggregate real answered
      questions so unanswered questions do not distort the student's profile.
    """
    user_id = create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Answer Q1 and Q2 normally, Q3 unanswered
    real_answers = [
        "Polymorphism allows different classes to implement the same interface differently in Python and Java.",
        "A primary key uniquely identifies a row while a foreign key enforces referential integrity across tables.",
    ]
    for text in real_answers:
        res_q = client.get(f"/interview/session/{session_id}")
        token = extract_csrf_token(res_q)
        client.post(f"/interview/session/{session_id}", data={
            "csrf_token": token,
            "transcript": text,
            "input_method": "voice",
            "speech_duration_ms": "15000",
            "long_pause_count": "0",
        })

    res_q3 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q3)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "",
        "input_method": "voice",
        "is_unanswered": "1",
    })

    # Mock Gemini batch response: Q1 & Q2 strong (with clarity lowest among real scores = 6),
    # Q3 unanswered gets lowest content scores (1).
    mock_batch_payload = {
        "evaluations": [
            {
                "answer_number": 1,
                "relevance": 9,
                "clarity": 6,
                "completeness": 8,
                "technical_accuracy": 9,
                "communication": 8,
                "explanation_relevance": "Directly addressed polymorphism.",
                "explanation_clarity": "Could structure with an example first.",
                "explanation_completeness": "Good depth.",
                "explanation_technical_accuracy": "Accurate explanation.",
                "explanation_communication": "Clear phrasing.",
                "improvement_tip": "Show a short method overriding example.",
            },
            {
                "answer_number": 2,
                "relevance": 9,
                "clarity": 6,
                "completeness": 8,
                "technical_accuracy": 9,
                "communication": 8,
                "explanation_relevance": "Directly compared keys.",
                "explanation_clarity": "Could organize into two clear parts.",
                "explanation_completeness": "Covered integrity rules.",
                "explanation_technical_accuracy": "Correct relational concepts.",
                "explanation_communication": "Professional response.",
                "improvement_tip": "Mention composite primary keys briefly.",
            },
            {
                "answer_number": 3,
                "relevance": 1,
                "clarity": 1,
                "completeness": 1,
                "technical_accuracy": 1,
                "communication": 1,
                "explanation_relevance": "No answer was provided.",
                "explanation_clarity": "No answer was provided.",
                "explanation_completeness": "No answer was provided.",
                "explanation_technical_accuracy": "No answer was provided.",
                "explanation_communication": "No speech detected.",
                "improvement_tip": "Attempt to explain the core definition before pausing.",
            },
        ]
    }
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(mock_batch_payload)
    mock_client.models.generate_content.return_value = mock_resp

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        eval_res = evaluate_and_save_session(
            session_obj,
            api_key="test-key",
            client_override=mock_client,
        )
        assert eval_res["success"] is True
        assert mock_client.models.generate_content.call_count == 1
        assert len(session_obj.answers) == 3
        assert all(a.score is not None for a in session_obj.answers)

        # Unanswered answer got lowest score (1)
        unans_score = session_obj.answers[2].score
        assert unans_score.relevance == 1
        assert unans_score.communication == 1

        # SkillProfile must ONLY reflect the 2 real answers (count == 2, clarity == 6.0, relevance == 9.0)
        rel_profile = SkillProfile.query.filter_by(user_id=user_id, dimension="relevance").first()
        clar_profile = SkillProfile.query.filter_by(user_id=user_id, dimension="clarity").first()
        assert rel_profile.count == 2
        assert rel_profile.running_avg == 9.0
        assert clar_profile.count == 2
        assert clar_profile.running_avg == 6.0

        # Adaptive engine weakest dimension must be 'clarity' (6.0), unskewed by Q3's 1s
        has_history, _, ranked = get_student_profiles(user_id, "technical")
        assert has_history is True
        assert ranked[0][0] == "clarity"

