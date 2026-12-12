"""
Student Dashboard Integration & Unit Tests
=========================================
Tests for the student performance dashboard at /dashboard/:
  1. Access control: Anonymous users redirected to login; Admins redirected to /admin/; Students 200.
  2. Multi-tenant isolation: Students see only their own data.
  3. Empty states: Friendly welcome and start button for students with 0 completed sessions.
  4. Summary card calculations: Completed sessions, average overall score, best score, total answers.
  5. Timezone conversion (Asia/Kolkata): A session ended at 22:30 UTC correctly displays the next calendar day.
  6. Score history threshold: < 2 scored sessions omits line chart, shows guidance message and table.
  7. Score history line chart: >= 2 scored sessions includes canvas, aria-label, filters, max 50 items.
  8. Skill radar domain exclusion: Omits technical_accuracy if student has only HR/Behavioral sessions.
  9. Recent sessions statuses: Finished scored -> "View Report", Finished unscored -> "Evaluate now", In-progress -> "Continue".
 10. Voice speaking metrics: Average approximate pace (WPM), fillers per answer, speech note.
 11. XSS / script injection safety: JSON containing </script> and quotes safely serialized via tojson.
"""

from datetime import datetime, timezone, timedelta
import json
import pytest
from app.extensions import db
from app.models import (
    User,
    InterviewSession,
    Question,
    Answer,
    Score,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    utc_now,
)


def create_user(email="student@test.com", role="student", name="Test Student"):
    user = User(name=name, email=email, role=role)
    user.set_password("Password123")
    db.session.add(user)
    db.session.flush()
    if role == "student":
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
    db.session.commit()
    return user.id


def login_client(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def test_dashboard_access_control(client, app):
    """
    Test access control:
    - Anonymous redirected to /auth/login
    - Student gets 200
    - Admin redirected to /admin/
    """
    with app.app_context():
        student_id = create_user("student_ac@test.com", role="student")
        admin_id = create_user("admin_ac@test.com", role="admin")

    # 1. Anonymous
    res = client.get("/dashboard/")
    assert res.status_code == 302
    assert "/auth/login" in res.headers["Location"]

    # 2. Student
    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    assert b"Student Dashboard" in res.data or b"Dashboard" in res.data

    # 3. Admin
    login_client(client, admin_id)
    res = client.get("/dashboard/")
    assert res.status_code == 302
    assert "/admin" in res.headers["Location"]


def test_dashboard_multi_tenant_isolation(client, app):
    """
    A student must see only their own data.
    Student A should not see Student B's sessions or metrics.
    """
    with app.app_context():
        student_a_id = create_user("alice@test.com", role="student", name="Alice")
        student_b_id = create_user("bob@test.com", role="student", name="Bob")

        q = Question(
            text="Unique Question For Bob Only",
            type="technical",
            difficulty="easy",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        session_b = InterviewSession(
            user_id=student_b_id,
            interview_type="technical",
            mode="fixed",
            ended_at=utc_now(),
            overall_score=9.5,
        )
        session_b.set_question_ids([q.id])
        db.session.add(session_b)
        db.session.commit()

        ans_b = Answer(
            session_id=session_b.id,
            question_id=q.id,
            transcript="Bob's secret answer transcript",
            input_method="typed",
        )
        db.session.add(ans_b)
        db.session.commit()

    # Log in as Student A
    login_client(client, student_a_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # Student A sees 0 interviews completed
    assert "Bob's secret answer transcript" not in html
    assert "9.5" not in html


def test_dashboard_empty_state_when_zero_sessions(client, app):
    """
    When a student has 0 completed sessions, a friendly welcoming message
    and prominent 'Start Your First Interview' button must be displayed.
    """
    with app.app_context():
        student_id = create_user("newbie@test.com", role="student")

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert "Welcome to your AI Mock Interview Coach!" in html
    assert "Start Your First Interview" in html
    assert "No sessions recorded yet." in html


def test_dashboard_summary_cards_and_timezone_shift(client, app):
    """
    Verify:
    1. Summary cards calculations (interviews completed, average score, best score, total answers).
    2. Timezone conversion: A session ended at 22:30 UTC on 2026-10-15 must display as 16 Oct 2026 in Asia/Kolkata (+05:30).
    """
    with app.app_context():
        student_id = create_user("tz_student@test.com", role="student")

        q1 = Question(
            text="Tech Q1",
            type="technical",
            difficulty="medium",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        q2 = Question(
            text="Tech Q2",
            type="technical",
            difficulty="medium",
            dimension_tag="clarity",
            ideal_points="Points",
        )
        db.session.add_all([q1, q2])
        db.session.commit()

        # Session 1: Ended on Oct 15 at 22:30:00 UTC (which is Oct 16 04:00:00 AM IST in Asia/Kolkata)
        utc_dt = datetime(2026, 10, 15, 22, 30, 0, tzinfo=timezone.utc)
        s1 = InterviewSession(
            user_id=student_id,
            interview_type="technical",
            mode="adaptive",
            started_at=utc_dt - timedelta(minutes=15),
            ended_at=utc_dt,
            overall_score=7.0,
        )
        s1.set_question_ids([q1.id])
        db.session.add(s1)
        db.session.commit()

        a1 = Answer(session_id=s1.id, question_id=q1.id, transcript="Answer 1", input_method="typed")
        db.session.add(a1)
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
        db.session.commit()

        # Session 2: Finished on Oct 18, score 9.0
        s2 = InterviewSession(
            user_id=student_id,
            interview_type="technical",
            mode="fixed",
            started_at=datetime(2026, 10, 18, 10, 0, 0, tzinfo=timezone.utc),
            ended_at=datetime(2026, 10, 18, 10, 20, 0, tzinfo=timezone.utc),
            overall_score=9.0,
        )
        s2.set_question_ids([q2.id])
        db.session.add(s2)
        db.session.commit()

        a2 = Answer(session_id=s2.id, question_id=q2.id, transcript="Answer 2", input_method="typed")
        db.session.add(a2)
        db.session.commit()
        db.session.add(Score(answer_id=a2.id, relevance=9, clarity=9, completeness=9, technical_accuracy=9, communication=9))
        db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # Completed: 2, Avg score: 8.0, Best: 9.0, Total answers: 2
    assert "8.0" in html
    assert "9.0" in html

    # Timezone check: 22:30 UTC on Oct 15 must show "16 Oct 2026"
    assert "16 Oct 2026" in html


def test_dashboard_fewer_than_2_sessions_omits_line_chart(client, app):
    """
    If a student has fewer than 2 scored sessions:
    - has_score_history_chart is False
    - Line chart canvas is not rendered
    - Explanatory message is rendered
    - Accessible table alternative is rendered
    """
    with app.app_context():
        student_id = create_user("one_session@test.com", role="student")
        q = Question(
            text="Single Q",
            type="hr",
            difficulty="easy",
            dimension_tag="communication",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        s = InterviewSession(
            user_id=student_id,
            interview_type="hr",
            mode="fixed",
            started_at=utc_now(),
            ended_at=utc_now(),
            overall_score=8.5,
        )
        s.set_question_ids([q.id])
        db.session.add(s)
        db.session.commit()

        ans = Answer(session_id=s.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()
        db.session.add(Score(answer_id=ans.id, relevance=8, clarity=9, completeness=8, technical_accuracy=9, communication=9))
        db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert "Complete at least 2 scored interviews to view your score trend line." in html
    assert 'id="scoreHistoryChart"' not in html
    # Table alternative is still present
    assert "Score History Table" in html


def test_dashboard_two_or_more_sessions_renders_line_chart(client, app):
    """
    When >= 2 scored sessions exist:
    - Line chart canvas is rendered with aria-label
    - Category filter buttons are present
    """
    with app.app_context():
        student_id = create_user("chart_student@test.com", role="student")
        q = Question(
            text="Q",
            type="technical",
            difficulty="easy",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        for score_val in [6.5, 7.5]:
            s = InterviewSession(
                user_id=student_id,
                interview_type="technical",
                mode="adaptive",
                started_at=utc_now(),
                ended_at=utc_now(),
                overall_score=score_val,
            )
            s.set_question_ids([q.id])
            db.session.add(s)
            db.session.commit()

            ans = Answer(session_id=s.id, question_id=q.id, transcript="Ans", input_method="typed")
            db.session.add(ans)
            db.session.commit()
            db.session.add(Score(answer_id=ans.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
            db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert 'id="scoreHistoryChart"' in html
    assert 'aria-label="Score history line chart showing mock interview overall scores over time"' in html
    assert 'data-type="all"' in html
    assert 'data-type="technical"' in html


def test_dashboard_radar_omits_technical_for_hr_behavioral_only(client, app):
    """
    If a student has completed only HR and Behavioral sessions,
    the radar chart and skills breakdown omit technical_accuracy.
    """
    with app.app_context():
        student_id = create_user("hr_only_student@test.com", role="student")
        q_hr = Question(
            text="HR Q",
            type="hr",
            difficulty="easy",
            dimension_tag="communication",
            ideal_points="Points",
        )
        q_beh = Question(
            text="Beh Q",
            type="behavioral",
            difficulty="easy",
            dimension_tag="relevance",
            ideal_points="Points",
        )
        db.session.add_all([q_hr, q_beh])
        db.session.commit()

        s_hr = InterviewSession(
            user_id=student_id,
            interview_type="hr",
            mode="fixed",
            started_at=utc_now(),
            ended_at=utc_now(),
            overall_score=8.0,
        )
        s_hr.set_question_ids([q_hr.id])
        db.session.add(s_hr)
        db.session.commit()

        ans_hr = Answer(session_id=s_hr.id, question_id=q_hr.id, transcript="HR Ans", input_method="typed")
        db.session.add(ans_hr)
        db.session.commit()
        db.session.add(Score(answer_id=ans_hr.id, relevance=8, clarity=8, completeness=8, technical_accuracy=1, communication=8))
        db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # Note that technical accuracy is omitted for non-tech interviews
    assert "Technical accuracy is omitted because you have only completed HR or Behavioral interviews." in html

    # Parse chart JSON data source to verify technical_accuracy was not included in radar labels
    start_tag = '<script id="chart-data-source" type="application/json">'
    start_idx = html.find(start_tag) + len(start_tag)
    end_idx = html.find("</script>", start_idx)
    chart_data = json.loads(html[start_idx:end_idx])

    assert "Technical Accuracy" not in chart_data["radarLabels"]
    assert "Relevance" in chart_data["radarLabels"]


def test_dashboard_recent_sessions_statuses_and_links(client, app):
    """
    Test links in recent sessions table:
    - Finished & scored -> "View Report" (/interview/report/<id>)
    - Finished & unscored -> "Evaluate Now" (/interview/report/<id>)
    - In-progress -> "Continue" (/interview/<id>)
    """
    with app.app_context():
        student_id = create_user("sessions_status@test.com", role="student")
        q = Question(
            text="Sample Q",
            type="technical",
            difficulty="easy",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        # 1. Finished and scored
        s_scored = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=8.0)
        s_scored.set_question_ids([q.id])
        db.session.add(s_scored)
        db.session.commit()
        ans = Answer(session_id=s_scored.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()
        db.session.add(Score(answer_id=ans.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8))
        db.session.commit()

        # 2. Finished but unscored
        s_unscored = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=None)
        s_unscored.set_question_ids([q.id])
        db.session.add(s_unscored)
        db.session.commit()

        # 3. In-progress (ended_at is None)
        s_in_progress = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=None, overall_score=None)
        s_in_progress.set_question_ids([q.id])
        db.session.add(s_in_progress)
        db.session.commit()

        scored_id = s_scored.id
        unscored_id = s_unscored.id
        in_prog_id = s_in_progress.id

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert f"/interview/report/{scored_id}" in html
    assert "View Report" in html

    assert f"/interview/report/{unscored_id}" in html
    assert "Evaluate Now" in html

    assert f"/interview/session/{in_prog_id}" in html
    assert "Continue" in html


def test_dashboard_speaking_delivery_metrics(client, app):
    """
    Verify voice answers delivery metrics:
    - Average approximate pace (WPM)
    - Average fillers per voice answer
    - Note on browser speech recognition
    """
    with app.app_context():
        student_id = create_user("speaker@test.com", role="student")
        q1 = Question(
            text="Voice Q1",
            type="hr",
            difficulty="easy",
            dimension_tag="communication",
            ideal_points="Points 1",
        )
        q2 = Question(
            text="Voice Q2",
            type="hr",
            difficulty="easy",
            dimension_tag="clarity",
            ideal_points="Points 2",
        )
        db.session.add_all([q1, q2])
        db.session.commit()

        s = InterviewSession(user_id=student_id, interview_type="hr", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=7.5)
        s.set_question_ids([q1.id, q2.id])
        db.session.add(s)
        db.session.commit()

        ans1 = Answer(
            session_id=s.id,
            question_id=q1.id,
            transcript="I am an answer with enough words to meet the metric criteria.",
            input_method="voice",
            words_per_minute=130.0,
            filler_count=2,
        )
        ans2 = Answer(
            session_id=s.id,
            question_id=q2.id,
            transcript="Another voice answer that has speech metrics recorded.",
            input_method="voice",
            words_per_minute=140.0,
            filler_count=4,
        )
        db.session.add_all([ans1, ans2])
        db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # Average WPM = (130 + 140) / 2 = 135
    assert "135" in html
    assert "Approximate Pace" in html or "approximate pace" in html
    # Average fillers = (2 + 4) / 2 = 3.0
    assert "3.0" in html
    assert "Note: Spoken metrics depend on browser speech-to-text accuracy" in html


def test_dashboard_xss_safety_in_json(client, app):
    """
    Verify that sessions or items with malicious text containing </script> or quotes
    do not break JSON parsing and are safely rendered via tojson.
    """
    with app.app_context():
        student_id = create_user("safe_user@test.com", role="student")
        q = Question(
            text='Malicious Question </script><script>alert("xss")</script>',
            type="technical",
            difficulty="easy",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        s = InterviewSession(
            user_id=student_id,
            interview_type="technical",
            mode="fixed",
            started_at=utc_now(),
            ended_at=utc_now(),
            overall_score=8.0,
        )
        s.set_question_ids([q.id])
        db.session.add(s)
        db.session.commit()

        ans = Answer(session_id=s.id, question_id=q.id, transcript="Ans", input_method="typed")
        db.session.add(ans)
        db.session.commit()
        db.session.add(Score(answer_id=ans.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8))
        db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # Raw '</script><script>' must NOT be directly closing the script tag
    assert "</script><script>alert" not in html

    # Safe JSON parse check
    start_tag = '<script id="chart-data-source" type="application/json">'
    start_idx = html.find(start_tag) + len(start_tag)
    end_idx = html.find("</script>", start_idx)
    raw_json = html[start_idx:end_idx]
    # json.loads must succeed cleanly
    parsed = json.loads(raw_json)
    assert isinstance(parsed, dict)


def test_dashboard_limit_50_sessions_in_chart(client, app):
    """
    Verify that the chart payload is capped at the 50 most recent scored sessions.
    """
    with app.app_context():
        student_id = create_user("active_fifty@test.com", role="student")
        q = Question(
            text="Base Q",
            type="technical",
            difficulty="easy",
            dimension_tag="technical_accuracy",
            ideal_points="Points",
        )
        db.session.add(q)
        db.session.commit()

        base_time = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        for i in range(55):
            s = InterviewSession(
                user_id=student_id,
                interview_type="technical",
                mode="fixed",
                started_at=base_time + timedelta(days=i),
                ended_at=base_time + timedelta(days=i, minutes=20),
                overall_score=7.0 + (i % 3) * 0.5,
            )
            s.set_question_ids([q.id])
            db.session.add(s)
            db.session.commit()

            ans = Answer(session_id=s.id, question_id=q.id, transcript=f"Ans {i}", input_method="typed")
            db.session.add(ans)
            db.session.commit()
            db.session.add(Score(answer_id=ans.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
            db.session.commit()

    login_client(client, student_id)
    res = client.get("/dashboard/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    start_tag = '<script id="chart-data-source" type="application/json">'
    start_idx = html.find(start_tag) + len(start_tag)
    end_idx = html.find("</script>", start_idx)
    raw_json = html[start_idx:end_idx]
    parsed = json.loads(raw_json)

    # Must be capped at exactly 50
    assert len(parsed["scoreHistory"]) == 50


def test_student_progress_charts_empty_and_populated(client, app):
    """Phase 7: Student progress page shows empty state first, then inline SVG trend + difficulty."""
    from app.models import SkillProfile
    with app.app_context():
        student_id = create_user("prog_student@test.com", role="student")

    login_client(client, student_id)
    empty_res = client.get("/dashboard/progress")
    assert empty_res.status_code == 200
    assert "No Completed Interviews Yet" in empty_res.get_data(as_text=True)

    with app.app_context():
        q = Question(text="Hard Q", type="technical", difficulty="hard", dimension_tag="technical_accuracy", ideal_points="p1")
        db.session.add(q)
        db.session.flush()
        s = InterviewSession(user_id=student_id, interview_type="technical", mode="adaptive", started_at=utc_now(), ended_at=utc_now(), overall_score=8.2)
        s.set_question_ids([q.id])
        db.session.add(s)
        db.session.flush()
        a = Answer(session_id=s.id, question_id=q.id, transcript="Detailed hard answer.", input_method="typed")
        db.session.add(a)
        db.session.commit()
        db.session.add(SkillProfile(user_id=student_id, dimension="technical_accuracy", running_avg=8.2, count=1))
        db.session.commit()

    pop_res = client.get("/dashboard/progress")
    assert pop_res.status_code == 200
    html = pop_res.get_data(as_text=True)
    assert "<svg" in html
    assert "8.2/10" in html
    assert "Hard" in html


def test_admin_batch_progress_access_control_and_empty_state(client, app):
    """Phase 7: Students get 403 on /admin/batches/progress; admins see empty state or SVG chart."""
    with app.app_context():
        student_id = create_user("bp_student@test.com", role="student")
        admin_id = create_user("bp_admin@test.com", role="admin")

    login_client(client, student_id)
    assert client.get("/admin/batches/progress").status_code == 403

    login_client(client, admin_id)
    res = client.get("/admin/batches/progress")
    assert res.status_code == 200
    assert "No Scored Sessions for This Selection" in res.get_data(as_text=True)
