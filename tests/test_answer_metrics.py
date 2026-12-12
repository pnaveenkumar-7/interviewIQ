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
    AnswerMetrics,
    FollowUp,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    utc_now,
)
from app.services.admin_service import (
    generate_results_export_rows,
    generate_faculty_export_rows,
)
from app.services.evaluation_service import evaluate_and_save_session
from app.services.speech_analysis import parse_answer_metrics_json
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


def create_and_login_user(client, app, name="Metrics Student", email="metrics@test.com", role="student"):
    """Helper to create and log in a user."""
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

    with client.session_transaction() as sess:
        sess.clear()

    res = client.get("/auth/login")
    token = extract_csrf_token(res)
    client.post("/auth/login", data={
        "csrf_token": token,
        "email": email,
        "password": "Password123",
    })
    return user_id


def test_parse_answer_metrics_json_validation():
    """Unit test strict range, type, finite, and size validation for metrics JSON."""
    assert parse_answer_metrics_json(None) is None
    assert parse_answer_metrics_json("") is None
    assert parse_answer_metrics_json("{not valid json") is None
    assert parse_answer_metrics_json("[1, 2, 3]") is None
    assert parse_answer_metrics_json("x" * 2049) is None

    # Out-of-range / bool / NaN-like values silently nulled
    cleaned = parse_answer_metrics_json(json.dumps({
        "audio_used": True,
        "avg_volume": 0.12,
        "volume_variation": -0.5,         # invalid (< 0) -> None
        "longest_pause_sec": True,        # bool -> None
        "speaking_time_ratio": 0.72,
        "camera_used": True,
        "face_visible_pct": 95.0,
        "eye_contact_pct": 140.0,         # invalid (> 100) -> None
        "head_steadiness": "88",          # string -> None
        "smile_pct": 25.0,
    }))
    assert cleaned["audio_used"] is True
    assert cleaned["avg_volume"] == 0.12
    assert cleaned["volume_variation"] is None
    assert cleaned["longest_pause_sec"] is None
    assert cleaned["speaking_time_ratio"] == 0.72
    assert cleaned["camera_used"] is True
    assert cleaned["face_visible_pct"] == 95.0
    assert cleaned["eye_contact_pct"] is None
    assert cleaned["head_steadiness"] is None
    assert cleaned["smile_pct"] == 25.0


def test_metrics_stored_via_both_submission_paths_and_malformed_ignored(client, app, seeded_db):
    """
    Verify:
    - Valid audio+camera metrics submitted via standard form POST and fetch-style POST both save.
    - Camera-denied (audio-only) metrics save cleanly with camera_used=False.
    - Malformed metrics_json never rejects the answer.
    - Unanswered answers never store AnswerMetrics even if metrics_json is sent.
    """
    create_and_login_user(client, app)

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "4",
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    # Q1: Standard form POST with full audio + camera metrics
    res_q1 = client.get(f"/interview/session/{session_id}")
    token1 = extract_csrf_token(res_q1)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token1,
        "transcript": "Polymorphism lets subclasses override parent methods cleanly.",
        "input_method": "voice",
        "speech_duration_ms": "12000",
        "metrics_json": json.dumps({
            "audio_used": True,
            "avg_volume": 0.08,
            "volume_variation": 0.03,
            "longest_pause_sec": 1.2,
            "speaking_time_ratio": 0.75,
            "camera_used": True,
            "face_visible_pct": 92.5,
            "eye_contact_pct": 42.0,
            "head_steadiness": 84.0,
            "smile_pct": 30.0,
        }),
    })

    # Q2: Fetch-style urlencoded POST with camera-denied (audio-only)
    res_q2 = client.get(f"/interview/session/{session_id}")
    token2 = extract_csrf_token(res_q2)
    from urllib.parse import urlencode
    fetch_body = urlencode({
        "csrf_token": token2,
        "transcript": "Inheritance promotes code reuse across related classes.",
        "input_method": "voice",
        "speech_duration_ms": "10000",
        "metrics_json": json.dumps({
            "audio_used": True,
            "avg_volume": 0.06,
            "volume_variation": 0.02,
            "longest_pause_sec": 0.9,
            "speaking_time_ratio": 0.80,
            "camera_used": False,
            "face_visible_pct": None,
            "eye_contact_pct": None,
            "head_steadiness": None,
            "smile_pct": None,
        }),
    })
    res_post2 = client.post(
        f"/interview/session/{session_id}",
        data=fetch_body,
        content_type="application/x-www-form-urlencoded",
    )
    assert res_post2.status_code == 302

    # Q3: Malformed metrics_json still saves Answer cleanly without error
    res_q3 = client.get(f"/interview/session/{session_id}")
    token3 = extract_csrf_token(res_q3)
    res_post3 = client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token3,
        "transcript": "Encapsulation hides internal state behind public methods.",
        "input_method": "voice",
        "metrics_json": "{corrupted json payload",
    })
    assert res_post3.status_code == 302

    # Q4: Unanswered answer must NOT save AnswerMetrics even if metrics_json supplied
    res_q4 = client.get(f"/interview/session/{session_id}")
    token4 = extract_csrf_token(res_q4)
    client.post(f"/interview/session/{session_id}", data={
        "csrf_token": token4,
        "transcript": "",
        "input_method": "voice",
        "is_unanswered": "1",
        "metrics_json": json.dumps({"audio_used": True, "avg_volume": 0.05}),
    })

    with app.app_context():
        sess = db.session.get(InterviewSession, session_id)
        assert len(sess.answers) == 4
        m1, m2, m3, m4 = [a.metrics for a in sess.answers]
        assert m1 is not None and m1.camera_used is True and m1.eye_contact_pct == 42.0
        assert m2 is not None and m2.audio_used is True and m2.camera_used is False
        assert m3 is None
        assert m4 is None

    # Report renders Delivery and Non-verbal card, low eye-contact tip, and non-scored disclaimer
    res_rep = client.get(f"/interview/report/{session_id}")
    assert res_rep.status_code == 200
    html = res_rep.get_data(as_text=True)
    assert "Delivery &amp; Camera Estimates" in html
    assert "feedback only and never affect scores" in html
    assert "Estimated eye contact averaged 42.0%" in html
    assert "Camera: not recorded" in html


def test_report_friendly_message_when_camera_absent(client, app, seeded_db):
    """When only audio metrics exist (no camera), report renders friendly camera-absent message."""
    create_and_login_user(client, app, email="nocam_report@test.com")

    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "HR",
        "num_questions": "3",
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    for i in range(3):
        res_q = client.get(f"/interview/session/{session_id}")
        tok = extract_csrf_token(res_q)
        client.post(f"/interview/session/{session_id}", data={
            "csrf_token": tok,
            "transcript": f"Spoken HR response number {i + 1} with steady clear tone.",
            "input_method": "voice",
            "speech_duration_ms": "10000",
            "metrics_json": json.dumps({
                "audio_used": True,
                "avg_volume": 0.07,
                "volume_variation": 0.005,  # triggers flat volume tip
                "longest_pause_sec": 1.0,
                "speaking_time_ratio": 0.7,
                "camera_used": False,
            }),
        })

    res_rep = client.get(f"/interview/report/{session_id}")
    assert res_rep.status_code == 200
    html = res_rep.get_data(as_text=True)
    assert "Delivery &amp; Camera Estimates" in html
    assert "Camera data is not available for this session" in html
    assert "volume variation was relatively flat" in html


def test_metrics_do_not_affect_gemini_prompt_or_scores(app, seeded_db):
    """Gemini prompt text and session overall_score remain identical regardless of AnswerMetrics."""
    with app.app_context():
        u = User(name="Score Check", email="score_iso@test.com", role="student")
        u.set_password("Password123")
        db.session.add(u)
        db.session.flush()

        q = Question.query.filter_by(type="technical").first()
        s_plain = InterviewSession(user_id=u.id, interview_type="technical", mode="fixed", ended_at=utc_now())
        s_with_metrics = InterviewSession(user_id=u.id, interview_type="technical", mode="fixed", ended_at=utc_now())
        s_plain.set_question_ids([q.id])
        s_with_metrics.set_question_ids([q.id])
        db.session.add_all([s_plain, s_with_metrics])
        db.session.flush()

        a_plain = Answer(session_id=s_plain.id, question_id=q.id, transcript="Lists are mutable while tuples are immutable.", input_method="voice")
        a_metrics = Answer(session_id=s_with_metrics.id, question_id=q.id, transcript="Lists are mutable while tuples are immutable.", input_method="voice")
        db.session.add_all([a_plain, a_metrics])
        db.session.flush()

        db.session.add(AnswerMetrics(
            answer_id=a_metrics.id,
            audio_used=True,
            avg_volume=0.01,
            volume_variation=0.001,
            longest_pause_sec=12.0,
            speaking_time_ratio=0.1,
            camera_used=True,
            face_visible_pct=10.0,
            eye_contact_pct=5.0,
            head_steadiness=10.0,
            smile_pct=0.0,
        ))
        db.session.commit()

        prompts = []

        def fake_gen(model, contents, config):
            prompts.append(contents)
            resp = MagicMock()
            resp.text = json.dumps({
                "evaluations": [{
                    "answer_number": 1,
                    "relevance": 8,
                    "clarity": 8,
                    "completeness": 8,
                    "technical_accuracy": 8,
                    "communication": 8,
                    "explanation_relevance": "Good",
                    "explanation_clarity": "Clear",
                    "explanation_completeness": "Complete",
                    "explanation_technical_accuracy": "Accurate",
                    "explanation_communication": "Clear",
                    "improvement_tip": "Add example.",
                }]
            })
            return resp

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = fake_gen

        r1 = evaluate_and_save_session(s_plain, api_key="test-key", client_override=mock_client)
        r2 = evaluate_and_save_session(s_with_metrics, api_key="test-key", client_override=mock_client)

        assert prompts[0] == prompts[1]
        assert r1["session_overall_score"] == r2["session_overall_score"] == 8.0


def test_camera_debug_overlay_only_rendered_in_debug_mode(client, app, seeded_db):
    """Dev-only debug overlay must never appear when DEBUG and CAMERA_DEBUG are False."""
    create_and_login_user(client, app, email="dbg_check@test.com")
    res = client.get("/interview/start")
    token = extract_csrf_token(res)
    res_start = client.post("/interview/start", data={
        "csrf_token": token,
        "interview_type": "technical",
        "num_questions": "3",
    })
    session_id = int(res_start.headers["Location"].split("/")[-1])

    app.config["DEBUG"] = False
    app.config["CAMERA_DEBUG"] = False
    html_prod = client.get(f"/interview/session/{session_id}").get_data(as_text=True)
    assert "camera-debug-overlay" not in html_prod

    app.config["CAMERA_DEBUG"] = True
    html_dev = client.get(f"/interview/session/{session_id}").get_data(as_text=True)
    assert "camera-debug-overlay" in html_dev
    app.config["CAMERA_DEBUG"] = False


def test_admin_student_detail_and_exports_work_with_followups_and_metrics(client, app, seeded_db):
    """Confirm admin student detail view and both CSV exports work with FollowUp and AnswerMetrics rows."""
    student_id = create_and_login_user(client, app, name="Export Student", email="exp_stu@test.com")

    with app.app_context():
        ConsentRecord.query.filter_by(user_id=student_id).update({"research_opt_in": True})
        q = Question.query.filter_by(type="technical").first()
        sess = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=8.0)
        sess.set_question_ids([q.id])
        db.session.add(sess)
        db.session.flush()

        ans = Answer(session_id=sess.id, question_id=q.id, transcript="Detailed technical explanation.", input_method="voice", words_per_minute=130.0)
        db.session.add(ans)
        db.session.flush()

        db.session.add(AnswerMetrics(answer_id=ans.id, audio_used=True, avg_volume=0.07, camera_used=True, face_visible_pct=95.0, eye_contact_pct=80.0))
        db.session.add(FollowUp(session_id=sess.id, answer_id=ans.id, question_text="Can you expand?", answer_transcript="Yes with an index.", answered_at=utc_now()))
        from app.models import Score
        db.session.add(Score(answer_id=ans.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8))
        db.session.commit()

        res_hdr, res_rows = generate_results_export_rows()
        assert len(res_rows) >= 1
        fac_hdr, fac_rows = generate_faculty_export_rows()
        assert len(fac_rows) >= 1

    # Log in as admin and open student detail page
    create_and_login_user(client, app, name="Admin Checker", email="admin_chk@test.com", role="admin")
    res_detail = client.get(f"/admin/students/{student_id}")
    assert res_detail.status_code == 200
    assert "Export Student" in res_detail.get_data(as_text=True)
