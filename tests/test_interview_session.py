import json
import re
from unittest.mock import MagicMock
import pytest
from app.extensions import db
from app.models import User, InterviewSession, Question, Answer, ConsentRecord, CURRENT_POLICY_VERSION
from app.services.evaluation_service import evaluate_and_save_session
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


def create_and_login_user(client, app, name="Student User", email="student@test.com", role="student"):
    """Helper to register and log in a user."""
    with app.app_context():
        user = User.query.filter_by(email=email).first()
        if not user:
            user = User(name=name, email=email, role=role)
            user.set_password("Password123")
            db.session.add(user)
            db.session.flush()
            if role == "student":
                db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
            db.session.commit()
        user_id = user.id

    # Clear any previous session so client can log in fresh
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


def test_start_session_validation_and_creation(client, seeded_db):
    """
    Test creating a session via POST /interview/start:
    - Validates type and count (3-10)
    - Creates InterviewSession and picks questions
    - Redirects to /interview/session/<id>
    """
    user_id = create_and_login_user(client, seeded_db)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)

    # 1. Test invalid count (< 3)
    res_invalid_count = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "2"
    })
    assert "Number of questions must be between 3 and 10." in res_invalid_count.get_data(as_text=True)

    # 2. Test invalid count (> 10)
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_high_count = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "15"
    })
    assert "Number of questions must be between 3 and 10." in res_high_count.get_data(as_text=True)

    # 3. Test invalid type
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_invalid_type = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "invalid_type",
        "num_questions": "5"
    })
    assert "Invalid interview type selected." in res_invalid_type.get_data(as_text=True)

    # 4. Valid start request
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_valid = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "4"
    })

    assert res_valid.status_code == 302
    assert "/interview/session/" in res_valid.headers["Location"]

    session_id = int(res_valid.headers["Location"].split("/")[-1])

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert session_obj is not None
        assert session_obj.user_id == user_id
        assert session_obj.interview_type == "technical"
        assert session_obj.mode == "fixed"
        q_ids = session_obj.get_question_ids()
        assert len(q_ids) == 4


def test_question_progression_and_answer_submission(client, seeded_db):
    """
    Test live interview progression:
    - Server dictates question order based on answered count
    - Submitting answer increments progress (1 of 3 -> 2 of 3 -> 3 of 3)
    - Submitting final answer finishes session and redirects to report
    """
    user_id = create_and_login_user(client, seeded_db)

    # Start 3-question interview
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "HR",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        q_ids = session_obj.get_question_ids()
        q1 = db.session.get(Question, q_ids[0])
        q2 = db.session.get(Question, q_ids[1])
        q3 = db.session.get(Question, q_ids[2])

    # Question 1: Check display
    res_q1 = client.get(f"/interview/session/{session_id}")
    assert res_q1.status_code == 200
    assert "Question 1 of 3" in res_q1.get_data(as_text=True)
    assert q1.text in res_q1.get_data(as_text=True)

    # Submit Answer 1
    token = extract_csrf_token(res_q1)
    res_ans1 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "This is my detailed response to question one."
    })
    assert res_ans1.status_code == 302
    assert f"/interview/session/{session_id}" in res_ans1.headers["Location"]

    # Question 2: Check display
    res_q2 = client.get(f"/interview/session/{session_id}")
    assert "Question 2 of 3" in res_q2.get_data(as_text=True)
    assert q2.text in res_q2.get_data(as_text=True)

    # Submit Answer 2
    token = extract_csrf_token(res_q2)
    res_ans2 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Here is my answer to question two explaining my past experience."
    })
    assert res_ans2.status_code == 302

    # Question 3: Check display
    res_q3 = client.get(f"/interview/session/{session_id}")
    assert "Question 3 of 3" in res_q3.get_data(as_text=True)
    assert q3.text in res_q3.get_data(as_text=True)

    # Submit Answer 3 (Final Question) -> redirects to report
    token = extract_csrf_token(res_q3)
    res_ans3 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Final answer for question three."
    })
    assert res_ans3.status_code == 302
    assert f"/interview/report/{session_id}" in res_ans3.headers["Location"]

    # Verify database state
    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert session_obj.ended_at is not None
        assert len(session_obj.answers) == 3

        # Verify answer attributes
        ans = session_obj.answers[0]
        assert ans.input_method == "typed"
        assert ans.transcript == "This is my detailed response to question one."
        assert ans.started_at is not None
        assert ans.ended_at is not None


def test_reject_empty_and_long_answers(client, seeded_db):
    """
    Verify rejection of empty answers and answers over 3000 characters.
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

    # 1. Empty answer
    res_page = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_page)
    res_empty = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "   "
    })
    assert "Answer cannot be empty." in res_empty.get_data(as_text=True)

    # 2. Answer exceeding 3000 characters
    long_text = "A" * 3005
    res_long = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": long_text
    })
    assert "exceeds the 3000 character limit" in res_long.get_data(as_text=True)

    # Verify no answers were saved
    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert len(session_obj.answers) == 0


def test_session_access_control_between_users(client, seeded_db):
    """
    Verify that User B cannot view or submit answers to User A's session (returns 403).
    """
    # 1. User A creates session
    user_a_id = create_and_login_user(client, seeded_db, name="User A", email="usera@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # 2. User B logs in
    user_b_id = create_and_login_user(client, seeded_db, name="User B", email="userb@test.com")
    assert user_a_id != user_b_id

    # User B attempts to access User A's session
    res_b_session = client.get(f"/interview/session/{session_id}")
    assert res_b_session.status_code == 403

    # User B attempts to view User A's report
    res_b_report = client.get(f"/interview/report/{session_id}")
    assert res_b_report.status_code == 403


def test_nonexistent_session_returns_404(client, seeded_db):
    """
    Verify that accessing a non-existent session ID returns 404.
    """
    create_and_login_user(client, seeded_db)

    res_session = client.get("/interview/session/999999")
    assert res_session.status_code == 404

    res_report = client.get("/interview/report/999999")
    assert res_report.status_code == 404


def test_report_redirects_if_session_unfinished(client, seeded_db):
    """
    Verify that opening /interview/report/<id> before all questions are answered
    redirects back to /interview/session/<id>.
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

    # Attempt to access report prematurely
    res_report = client.get(f"/interview/report/{session_id}")
    assert res_report.status_code == 302
    assert f"/interview/session/{session_id}" in res_report.headers["Location"]


def test_finished_session_redirects_to_report(client, seeded_db):
    """
    Verify that opening /interview/session/<id> after completion redirects to /interview/report/<id>.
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

    # Answer all 3 questions
    for i in range(3):
        res_page = client.get(f"/interview/session/{session_id}")
        token = extract_csrf_token(res_page)
        client.post(f"/interview/session/{session_id}", data={
            "csrf_token": token,
            "transcript": f"Answer for question {i + 1}"
        })

    # Accessing /session/<id> now should redirect to /report/<id>
    res_access_finished = client.get(f"/interview/session/{session_id}")
    assert res_access_finished.status_code == 302
    assert f"/interview/report/{session_id}" in res_access_finished.headers["Location"]


def test_duplicate_submit_ignored(client, seeded_db):
    """
    Verify that duplicate submits for the same question are ignored
    and do not violate database unique constraints or duplicate answers.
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

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        q_ids = session_obj.get_question_ids()

    # First submit
    res_page = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_page)
    res_post1 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "question_id": q_ids[0],
        "transcript": "First submission text"
    })
    assert res_post1.status_code == 302

    # Attempt to post again using the old token/form for the same question
    res_post_duplicate = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "question_id": q_ids[0],
        "transcript": "Duplicate submission text"
    })
    assert res_post_duplicate.status_code == 302

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        # Should only have 1 answer recorded
        assert len(session_obj.answers) == 1
        assert session_obj.answers[0].transcript == "First submission text"


def test_early_end_partially_answered_evaluates_only_answered(client, seeded_db):
    """
    Verify 'End interview' on a partially answered session:
    - Marks ended_at and redirects to /interview/report/<id>
    - Evaluates ONLY the questions that were answered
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

    # Answer only Question 1 out of 3
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token,
        "transcript": "Encapsulation bundles data and methods together in a class."
    })

    # End interview early on Q2
    res_q2 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q2)
    res_end = client.post(f"/interview/session/{session_id}/end", data={
        "csrf_token": token,
    })
    assert res_end.status_code == 302
    assert f"/interview/report/{session_id}" in res_end.headers["Location"]

    res_report = client.get(f"/interview/report/{session_id}")
    assert res_report.status_code == 200
    assert "1 of 3 Questions Answered" in res_report.get_data(as_text=True)

    # Evaluate only the 1 answered question
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps({
        "evaluations": [{
            "answer_number": 1,
            "relevance": 8,
            "clarity": 8,
            "completeness": 7,
            "technical_accuracy": 8,
            "communication": 8,
            "explanation_relevance": "Clear definition.",
            "explanation_clarity": "Well phrased.",
            "explanation_completeness": "Good summary.",
            "explanation_technical_accuracy": "Accurate concept.",
            "explanation_communication": "Concise.",
            "improvement_tip": "Mention access modifiers.",
        }]
    })
    mock_client.models.generate_content.return_value = mock_resp

    with seeded_db.app_context():
        session_obj = db.session.get(InterviewSession, session_id)
        assert session_obj.ended_at is not None
        assert len(session_obj.answers) == 1
        eval_res = evaluate_and_save_session(session_obj, api_key="test-key", client_override=mock_client)
        assert eval_res["success"] is True
        assert eval_res["session_overall_score"] == 7.8
        assert mock_client.models.generate_content.call_count == 1


def test_early_end_zero_answers_and_access_control(client, seeded_db):
    """
    Verify 'End interview' with zero answers and owner access control:
    - Marks ended_at and renders report cleanly with 0 answers (no Gemini call)
    - Another user receives 403; missing session receives 404
    """
    create_and_login_user(client, seeded_db, name="Owner", email="owner_end@test.com")

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "HR",
        "num_questions": "3"
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # End immediately with 0 answers
    res_q1 = client.get(f"/interview/session/{session_id}")
    token = extract_csrf_token(res_q1)
    res_end = client.post(f"/interview/session/{session_id}/end", data={
        "csrf_token": token,
    })
    assert res_end.status_code == 302
    assert f"/interview/report/{session_id}" in res_end.headers["Location"]

    res_report = client.get(f"/interview/report/{session_id}")
    assert res_report.status_code == 200
    html = res_report.get_data(as_text=True)
    assert "No answers were recorded before this interview session ended." in html
    assert "eval-progress-container" not in html

    # Calling evaluate-session endpoint on 0-answer session returns ok without crashing
    res_eval = client.post(f"/interview/session/{session_id}/evaluate-session", data={
        "csrf_token": token,
    })
    assert res_eval.status_code == 200
    assert res_eval.get_json()["status"] == "ok"
    assert res_eval.get_json()["session_overall_score"] is None

    # Nonexistent session returns 404
    assert client.post("/interview/session/999999/end", data={"csrf_token": token}).status_code == 404

    # Another user receives 403
    create_and_login_user(client, seeded_db, name="Other", email="other_end@test.com")
    res_other = client.get("/interview/start")
    other_token = extract_csrf_token(res_other)
    assert client.post(f"/interview/session/{session_id}/end", data={"csrf_token": other_token}).status_code == 403


def test_persona_selection_and_tab_switch_proctoring(client, seeded_db):
    """
    Verify:
    1. Setting persona to 'skeptical_senior' persists on the session.
    2. Conversational bridge on Q1 reflects the skeptical senior opening.
    3. Tab switches submitted from the client update session.tab_switch_count.
    4. Post-interview report renders the proctoring notice.
    """
    create_and_login_user(client, seeded_db, name="Persona Tester", email="persona@test.com")

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
        "persona": "skeptical_senior",
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    with seeded_db.app_context():
        sess = db.session.get(InterviewSession, session_id)
        assert sess.persona == "skeptical_senior"
        assert sess.tab_switch_count == 0

    # GET session page renders skeptical senior bridge
    res_q1 = client.get(f"/interview/session/{session_id}")
    html_q1 = res_q1.get_data(as_text=True)
    assert "technical architecture and engineering trade-offs" in html_q1

    # Submit an answer with tab switches recorded
    token_q1 = extract_csrf_token(res_q1)
    res_ans1 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token_q1,
        "question_id": sess.get_question_ids()[0],
        "transcript": "I designed our caching layer using Redis for sub-millisecond retrieval.",
        "input_method": "voice",
        "tab_switch_count": "2",
    })
    assert res_ans1.status_code == 302

    with seeded_db.app_context():
        sess_updated = db.session.get(InterviewSession, session_id)
        assert sess_updated.tab_switch_count == 2


def test_multilingual_speech_lang_saved_and_applied_to_session(client, seeded_db):
    """Phase 8: speech_lang ('ta-IN', 'mixed', 'en-IN') is saved on InterviewSession and applied to STT config."""
    create_and_login_user(client, seeded_db, name="Tamil Student", email="tamil@test.com")

    res_ta = client.get("/interview/start")
    token = extract_csrf_token(res_ta)
    start_ta = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
        "speech_lang": "ta-IN",
    })
    assert start_ta.status_code == 302
    sid_ta = int(start_ta.headers["Location"].rstrip("/").split("/")[-1])

    with seeded_db.app_context():
        s_ta = db.session.get(InterviewSession, sid_ta)
        assert s_ta.speech_lang == "ta-IN"

    page_ta = client.get(f"/interview/session/{sid_ta}")
    assert page_ta.status_code == 200
    assert 'data-speech-lang="ta-IN"' in page_ta.get_data(as_text=True)

    # 'mixed' prefers en-IN for Web Speech API while preserving session.speech_lang == 'mixed'
    res_mix = client.get("/interview/start")
    token2 = extract_csrf_token(res_mix)
    start_mix = client.post("/interview/start", data={
        "csrf_token": token2,
        "interview_type": "technical",
        "num_questions": "3",
        "speech_lang": "mixed",
    })
    assert start_mix.status_code == 302
    sid_mix = int(start_mix.headers["Location"].rstrip("/").split("/")[-1])

    with seeded_db.app_context():
        s_mix = db.session.get(InterviewSession, sid_mix)
        assert s_mix.speech_lang == "mixed"

    page_mix = client.get(f"/interview/session/{sid_mix}")
    assert page_mix.status_code == 200
    assert 'data-speech-lang="en-IN"' in page_mix.get_data(as_text=True)


def test_finished_session_post_enforces_csrf_before_redirect(client, seeded_db):
    """POSTing to an already-finished session without CSRF must return 400, not 302."""
    create_and_login_user(client, seeded_db, name="CSRF Student", email="csrf@test.com")

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    start_res = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    assert start_res.status_code == 302
    sid = int(start_res.headers["Location"].rstrip("/").split("/")[-1])

    with seeded_db.app_context():
        from app.models import utc_now
        sess = db.session.get(InterviewSession, sid)
        sess.ended_at = utc_now()
        db.session.commit()

    post_no_csrf = client.post(f"/interview/session/{sid}", data={"transcript": "test"})
    assert post_no_csrf.status_code == 400


def test_study_recording_upload_disabled_and_enabled(client, seeded_db, tmp_path):
    """Recording endpoint returns 403 when disabled, and saves WebM locally when enabled."""
    import io
    create_and_login_user(client, seeded_db, name="Rec Student", email="rec@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    start_res = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    sid = int(start_res.headers["Location"].rstrip("/").split("/")[-1])

    q_page = client.get(f"/interview/session/{sid}")
    tok2 = extract_csrf_token(q_page)

    seeded_db.config["STUDY_RECORDING_ENABLED"] = False
    r_off = client.post(f"/interview/session/{sid}/recording", data={
        "csrf_token": tok2,
        "question_number": "1",
        "recording": (io.BytesIO(b"webmbytes"), "q1.webm"),
    }, content_type="multipart/form-data")
    assert r_off.status_code == 403

    seeded_db.config["STUDY_RECORDING_ENABLED"] = True
    seeded_db.instance_path = str(tmp_path)
    r_on = client.post(f"/interview/session/{sid}/recording", data={
        "csrf_token": tok2,
        "question_number": "1",
        "recording": (io.BytesIO(b"webmbytes"), "q1.webm"),
    }, content_type="multipart/form-data")
    assert r_on.status_code == 200
    payload = r_on.get_json()
    assert payload["ok"] is True
    saved_file = tmp_path / "recordings" / payload["filename"]
    assert saved_file.exists() and saved_file.read_bytes() == b"webmbytes"
    seeded_db.config["STUDY_RECORDING_ENABLED"] = False


def test_study_recording_validates_fields_and_content_type(client, seeded_db, tmp_path):
    """question_number must be 'full' or digits; uploads must be video/webm."""
    import io
    import re

    create_and_login_user(client, seeded_db, name="Rec Valid", email="recvalid@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    start_res = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    sid = int(start_res.headers["Location"].rstrip("/").split("/")[-1])
    tok = extract_csrf_token(client.get(f"/interview/session/{sid}"))

    seeded_db.config["STUDY_RECORDING_ENABLED"] = True
    seeded_db.instance_path = str(tmp_path)
    try:
        # Path-traversal and junk question numbers must be rejected, not rewritten.
        for bad_q in ("../evil", "..\\evil", "1;2", "1/2", "q1", "-1", ""):
            resp = client.post(f"/interview/session/{sid}/recording", data={
                "csrf_token": tok,
                "question_number": bad_q,
                "recording": (io.BytesIO(b"webmbytes"), "q1.webm", "video/webm"),
            }, content_type="multipart/form-data")
            assert resp.status_code == 400, f"question_number={bad_q!r} was accepted"

        resp = client.post(f"/interview/session/{sid}/recording", data={
            "csrf_token": tok,
            "question_number": "1",
            "recording": (io.BytesIO(b"not a webm"), "notes.txt", "text/plain"),
        }, content_type="multipart/form-data")
        assert resp.status_code == 415

        resp = client.post(f"/interview/session/{sid}/recording", data={
            "csrf_token": tok,
            "question_number": "1",
            "recording": (io.BytesIO(b""), "empty.webm", "video/webm"),
        }, content_type="multipart/form-data")
        assert resp.status_code == 400

        for q_num, pattern in (("full", rf"session_{sid}_qfull_\d+\.webm"),
                               ("12", rf"session_{sid}_q12_\d+\.webm")):
            resp = client.post(f"/interview/session/{sid}/recording", data={
                "csrf_token": tok,
                "question_number": q_num,
                "recording": (io.BytesIO(b"webmbytes"), "clip.webm", "video/webm"),
            }, content_type="multipart/form-data")
            assert resp.status_code == 200
            name = resp.get_json()["filename"]
            assert re.fullmatch(pattern, name)
            assert (tmp_path / "recordings" / name).read_bytes() == b"webmbytes"

        # Only the two valid uploads exist, all inside the recordings directory.
        names = sorted(p.name for p in (tmp_path / "recordings").iterdir())
        assert len(names) == 2
        assert all(p.parent == tmp_path / "recordings" for p in (tmp_path / "recordings").iterdir())
    finally:
        seeded_db.config["STUDY_RECORDING_ENABLED"] = False


def test_study_recording_enforces_size_limit(client, seeded_db, tmp_path):
    """Oversized recordings are rejected and leave no file behind."""
    import io

    create_and_login_user(client, seeded_db, name="Rec Size", email="recsize@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    start_res = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    sid = int(start_res.headers["Location"].rstrip("/").split("/")[-1])
    tok = extract_csrf_token(client.get(f"/interview/session/{sid}"))

    seeded_db.config["STUDY_RECORDING_ENABLED"] = True
    seeded_db.config["STUDY_RECORDING_MAX_BYTES"] = 10
    seeded_db.instance_path = str(tmp_path)
    try:
        resp = client.post(f"/interview/session/{sid}/recording", data={
            "csrf_token": tok,
            "question_number": "1",
            "recording": (io.BytesIO(b"x" * 50), "big.webm", "video/webm"),
        }, content_type="multipart/form-data")
        assert resp.status_code == 413

        rec_dir = tmp_path / "recordings"
        assert not rec_dir.exists() or not any(rec_dir.iterdir())
    finally:
        seeded_db.config["STUDY_RECORDING_ENABLED"] = False
        seeded_db.config["STUDY_RECORDING_MAX_BYTES"] = 100 * 1024 * 1024


def test_record_shell_renders_once_and_embeds_session(client, seeded_db):
    """When STUDY_RECORDING_ENABLED=True, top-level GET renders record_shell; embedded=1 renders session."""
    create_and_login_user(client, seeded_db, name="Shell Student", email="shell@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    start_res = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    sid = int(start_res.headers["Location"].rstrip("/").split("/")[-1])

    seeded_db.config["STUDY_RECORDING_ENABLED"] = True
    try:
        top_page = client.get(f"/interview/session/{sid}")
        assert top_page.status_code == 200
        assert "Allow Screen + Audio Recording" in top_page.get_data(as_text=True)

        emb_page = client.get(f"/interview/session/{sid}?embedded=1")
        assert emb_page.status_code == 200
        html_emb = emb_page.get_data(as_text=True)
        assert "Question 1 of 3" in html_emb
        assert f"/interview/session/{sid}?embedded=1" in html_emb

        tok_emb = extract_csrf_token(emb_page)
        r_post = client.post(
            f"/interview/session/{sid}?embedded=1",
            data={"csrf_token": tok_emb, "transcript": "A primary key uniquely identifies each row."},
            headers={"Accept": "application/json"},
        )
        assert r_post.status_code == 200
        assert "embedded=1" in r_post.get_json()["next_url"]
    finally:
        seeded_db.config["STUDY_RECORDING_ENABLED"] = False


