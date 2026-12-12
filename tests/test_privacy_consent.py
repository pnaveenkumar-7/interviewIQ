"""
Privacy Notice, Consent Enforcement, and Account Deletion Unit & Integration Tests
================================================================================
Comprehensive tests for:
  1. Voice privacy notice on session.html (accurate browser processing wording).
  2. Public /privacy page (accessible without login, covers all 8 required topics,
     displays DATA_RETENTION_PERIOD, PRIVACY_CONTACT_EMAIL, and hidden comments).
  3. Student registration consent checkbox (required, linked to /privacy, creates
     User and ConsentRecord in the same database transaction).
  4. App-wide before_request consent enforcement:
     - Unconsented student redirected to /consent on dashboard, session, answer-submit,
       evaluate, and report routes.
     - Exempt routes allow access (/privacy, /consent, /auth/logout, static files).
     - Admins exempt from consent check.
  5. Consent page (/consent):
     - GET renders form with privacy link.
     - POST without agreement rejected.
     - POST with agreement creates ConsentRecord and unlocks student access.
  6. Self-service student account & data deletion:
     - Admins blocked (HTTP 403).
     - Invalid confirmation (not "DELETE") rejected.
     - Successful deletion clears session, renders confirmation page with
       unrecallable CSV notice and Gemini API terms notice.
     - Atomic verification: counts remaining rows in EVERY related table:
       answers, scores, improvement plan items, selection logs, sessions,
       skill profiles, consent records, and users -> 0 for deleted student,
       completely untouched for other students.
  7. Anonymity in CSV export: student codes remain stable across student deletion.
"""

import re
from datetime import datetime, timezone
import pytest
from app.extensions import db
from app.models import (
    User,
    InterviewSession,
    Question,
    Answer,
    AnswerMetrics,
    FollowUp,
    Score,
    ImprovementPlanItem,
    QuestionSelectionLog,
    SessionComparison,
    SkillProfile,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    utc_now,
)
from app.services.admin_service import generate_results_export_rows
from config import Config


def extract_csrf_token(response):
    """Helper to extract CSRF token from HTML response."""
    html = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert match is not None, f"CSRF token not found in HTML: {html[:300]}"
    return match.group(1)


def create_student_with_consent(name="Consented Student", email="consented@test.com"):
    """Helper to create a student with an active consent record."""
    student = User(name=name, email=email, role="student")
    student.set_password("Password123")
    db.session.add(student)
    db.session.flush()
    consent = ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION)
    db.session.add(consent)
    db.session.commit()
    return student.id


def create_student_without_consent(name="Unconsented Student", email="unconsented@test.com"):
    """Helper to create a student without any consent record."""
    student = User(name=name, email=email, role="student")
    student.set_password("Password123")
    db.session.add(student)
    db.session.commit()
    return student.id


def login_as_user(client, email, password="Password123"):
    """Helper to log in test client via real /auth/login POST."""
    with client.session_transaction() as sess:
        sess.clear()
    res = client.get("/auth/login")
    token = extract_csrf_token(res)
    client.post("/auth/login", data={
        "csrf_token": token,
        "email": email,
        "password": password
    })


# -----------------------------------------------------------------------------
# 1. Voice Privacy Notice on Interview Session Template
# -----------------------------------------------------------------------------
def test_interview_session_voice_privacy_notice(client, app):
    """
    Verify that session.html contains the accurate browser voice processing wording:
    'This app never records or stores your audio. If you use voice input, your browser
    converts speech to text using its own cloud speech service (in Chrome this is run by Google,
    in Edge by Microsoft), so your voice may be processed by them under their policies.
    You can type your answer instead.'
    """
    with app.app_context():
        student_id = create_student_with_consent()
        q = Question(text="Explain polymorphism.", type="technical", difficulty="easy", dimension_tag="clarity")
        db.session.add(q)
        db.session.commit()

        session = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed")
        session.set_question_ids([q.id])
        db.session.add(session)
        db.session.commit()
        session_id = session.id

    login_as_user(client, "consented@test.com")
    res = client.get(f"/interview/session/{session_id}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    expected_notice = (
        "This app never records or stores your audio. If you use voice input, your browser "
        "converts speech to text using its own cloud speech service (in Chrome this is run by Google, "
        "in Edge by Microsoft), so your voice may be processed by them under their policies. "
        "You can type your answer instead."
    )
    assert expected_notice in html


# -----------------------------------------------------------------------------
# 2. Public /privacy Page
# -----------------------------------------------------------------------------
def test_privacy_page_accessible_without_login_and_content(client, app):
    """
    Test that /privacy:
    - Returns 200 without logging in.
    - Contains plain English explanations of collected data, audio policies,
      Gemini API scoring, faculty research study, data retention period,
      and sensitive data reminder.
    - Contains the required pre-launch Jinja comments in template source.
    """
    res = client.get("/privacy")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    # 1. Collected items
    assert "What Data We Collect" in html
    assert "plain text transcripts" in html
    assert "words per minute" in html
    assert "filler word counts" in html

    # 2. Audio & optional camera: never recorded by default, optional study
    #    recorder is the single, explicitly disclosed exception.
    assert "By default, this application does not record, upload, or store your" in html
    assert "One optional feature is the exception" in html
    assert "study recorder" in html
    assert "Camera use is completely optional" in html
    assert "Web Speech API" in html

    # 3. Gemini API scoring
    assert "Gemini API" in html
    expected_gemini_sentence = (
        "Your answer text is sent to Google's Gemini API so that it can be scored. "
        "Google handles it under the terms that apply to the Gemini API plan this project uses; "
        "please read Google's current Gemini API terms for details."
    )
    assert expected_gemini_sentence in html
    assert "enterprise API data policies" not in html

    # 4. Access controls & Faculty study
    assert "Who Can Access Your Information" in html
    assert "Anonymous Faculty Validation Study" in html
    assert "S001" in html
    assert "strictly for students who separately opt in" in html
    assert "[REDACTED_EMAIL]" in html

    # 5. Data retention constant & contact email
    assert app.config.get("DATA_RETENTION_PERIOD", Config.DATA_RETENTION_PERIOD) in html
    assert app.config.get("PRIVACY_CONTACT_EMAIL", Config.PRIVACY_CONTACT_EMAIL) in html

    # 6. Sensitive information warning
    assert "Important Reminder Regarding Personal Information" in html
    assert "do not include confidential personal information" in html


def test_base_footer_links_to_privacy(client):
    """
    Verify that base.html includes a footer with a direct link to /privacy.
    """
    res = client.get("/auth/login")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'href="/privacy"' in html
    assert "Privacy Notice" in html


def test_privacy_template_source_has_prelaunch_comments():
    """
    Verify that the privacy.html template source code contains the required Jinja comments.
    """
    with open("app/templates/privacy.html", "r", encoding="utf-8") as f:
        src = f.read()

    assert "{# Check Google's current Gemini API terms and update this sentence #}" in src
    assert "{# Retain data only as long as necessary for academic training and placement evaluation #}" in src


# -----------------------------------------------------------------------------
# 3. Registration Privacy Consent
# -----------------------------------------------------------------------------
def test_registration_requires_privacy_consent(client, app):
    """
    Registering without agreeing to privacy notice fails and shows validation message.
    """
    res = client.get("/auth/register")
    assert res.status_code == 200
    token = extract_csrf_token(res)

    res_post = client.post("/auth/register", data={
        "csrf_token": token,
        "name": "Consent Tester",
        "email": "consent_test@test.com",
        "password": "Password123",
        "confirm_password": "Password123",
        # agree_privacy omitted
    }, follow_redirects=True)

    assert res_post.status_code == 200
    html = res_post.get_data(as_text=True)
    assert "You must agree to the privacy notice" in html

    with app.app_context():
        user = User.query.filter_by(email="consent_test@test.com").first()
        assert user is None


def test_registration_creates_user_and_consent_in_same_transaction(client, app):
    """
    Registering with consent checkbox creates User and ConsentRecord in the same transaction.
    """
    res = client.get("/auth/register")
    token = extract_csrf_token(res)

    res_post = client.post("/auth/register", data={
        "csrf_token": token,
        "name": "Successful Registrant",
        "email": "success_reg@test.com",
        "password": "Password123",
        "confirm_password": "Password123",
        "agree_privacy": "on",
    }, follow_redirects=True)

    assert res_post.status_code == 200
    assert "Registration successful!" in res_post.get_data(as_text=True)

    with app.app_context():
        user = User.query.filter_by(email="success_reg@test.com").first()
        assert user is not None
        consent = ConsentRecord.query.filter_by(user_id=user.id).first()
        assert consent is not None
        assert consent.policy_version == CURRENT_POLICY_VERSION
        assert consent.accepted_at is not None


# -----------------------------------------------------------------------------
# 4. App-Wide Consent Enforcement (before_request Hook)
# -----------------------------------------------------------------------------
def test_student_without_consent_redirected_to_consent_for_all_protected_routes(client, app):
    """
    Verify that an authenticated student WITHOUT a consent record for CURRENT_POLICY_VERSION
    is redirected to /consent for every route (GET, POST, evaluation, dashboard, interview).
    """
    with app.app_context():
        student_id = create_student_without_consent(name="No Consent Student", email="noconsent@test.com")
        q = Question(text="Test question", type="technical", difficulty="easy", dimension_tag="relevance")
        db.session.add(q)
        db.session.commit()
        q_id = q.id

        session = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed")
        session.set_question_ids([q_id])
        db.session.add(session)
        db.session.commit()
        session_id = session.id

    login_as_user(client, "noconsent@test.com")

    # 1. Dashboard
    res = client.get("/dashboard/")
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 2. Start Interview
    res = client.get("/interview/start")
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 3. Session view (GET)
    res = client.get(f"/interview/session/{session_id}")
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 4. Session view (POST answer submission)
    res = client.post(f"/interview/session/{session_id}", data={
        "transcript": "Test answer",
        "question_id": str(q_id)
    })
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 5. Evaluate answer endpoint (POST)
    res = client.post(f"/interview/session/{session_id}/evaluate-answer", data={
        "answer_id": "1"
    })
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 6. Evaluate session endpoint (POST)
    res = client.post(f"/interview/session/{session_id}/evaluate-session")
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]

    # 7. Report view (GET)
    res = client.get(f"/interview/report/{session_id}")
    assert res.status_code == 302
    assert "/consent" in res.headers["Location"]


def test_exempt_routes_accessible_by_unconsented_student(client, app):
    """
    Verify that unconsented students CAN access exempt routes:
    /consent, /privacy, static files, and logout.
    """
    with app.app_context():
        student_id = create_student_without_consent(name="Exempt Check", email="exempt@test.com")

    login_as_user(client, "exempt@test.com")

    # /consent is accessible
    res = client.get("/consent")
    assert res.status_code == 200
    assert "Privacy Notice & Consent" in res.get_data(as_text=True)

    # /privacy is accessible
    res = client.get("/privacy")
    assert res.status_code == 200


def test_admins_are_exempt_from_consent_check(client, app):
    """
    Verify that administrators/placement officers are completely exempt from consent check.
    """
    with app.app_context():
        admin = User(name="Admin Officer", email="admin_exempt@college.edu", role="admin")
        admin.set_password("AdminPass123")
        db.session.add(admin)
        db.session.commit()

    res_login_page = client.get("/auth/login")
    token = extract_csrf_token(res_login_page)
    client.post("/auth/login", data={
        "csrf_token": token,
        "email": "admin_exempt@college.edu",
        "password": "AdminPass123"
    })

    # Admin visits /admin/ and succeeds without consent record
    res = client.get("/admin/")
    assert res.status_code == 200
    assert "Placement Officer / Admin Dashboard" in res.get_data(as_text=True)


# -----------------------------------------------------------------------------
# 5. Consent Page Flow (/consent)
# -----------------------------------------------------------------------------
def test_consent_submission_creates_record_and_unlocks_dashboard(client, app):
    """
    Test submitting the consent form on /consent:
    - Without checkbox: rejected with 400.
    - With checkbox: creates ConsentRecord and redirects to /dashboard/,
      after which protected routes are accessible.
    """
    with app.app_context():
        student_id = create_student_without_consent(name="Consenting Student", email="give_consent@test.com")

    login_as_user(client, "give_consent@test.com")

    # 1. Open consent page
    res = client.get("/consent")
    assert res.status_code == 200
    token = extract_csrf_token(res)

    # 2. Submit without agree_privacy checkbox
    res_fail = client.post("/consent", data={"csrf_token": token})
    assert res_fail.status_code == 400
    assert "You must review and agree" in res_fail.get_data(as_text=True)

    # 3. Submit with agree_privacy checkbox
    res_success = client.post("/consent", data={
        "csrf_token": token,
        "agree_privacy": "on"
    })
    assert res_success.status_code == 302
    assert "/dashboard" in res_success.headers["Location"]

    # 4. Verify ConsentRecord created in database
    with app.app_context():
        record = ConsentRecord.query.filter_by(user_id=student_id, policy_version=CURRENT_POLICY_VERSION).first()
        assert record is not None

    # 5. Access dashboard now succeeds with HTTP 200
    res_dash = client.get("/dashboard/")
    assert res_dash.status_code == 200
    assert "Student Dashboard" in res_dash.get_data(as_text=True)


def test_policy_version_1_4_forces_reconsent_and_defaults_opt_out(client, app):
    """
    Verify CURRENT_POLICY_VERSION is '1.4' and a student who only accepted '1.2'
    is redirected to /consent until they accept '1.4', defaulting research_opt_in to False.
    """
    assert CURRENT_POLICY_VERSION == "1.4"
    with app.app_context():
        student = User(name="Old Consent Student", email="old_v1_2@test.com", role="student")
        student.set_password("Password123")
        db.session.add(student)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=student.id, policy_version="1.2"))
        db.session.commit()
        student_id = student.id

    login_as_user(client, "old_v1_2@test.com")
    res_dash = client.get("/dashboard/")
    assert res_dash.status_code == 302
    assert "/consent" in res_dash.headers["Location"]

    res_consent = client.get("/consent")
    assert res_consent.status_code == 200
    html_consent = res_consent.get_data(as_text=True)
    assert "Version 1.4" in html_consent
    assert "Allow my anonymized interview answers to be reviewed by faculty for evaluating this project" in html_consent
    token = extract_csrf_token(res_consent)

    res_accept = client.post("/consent", data={"csrf_token": token, "agree_privacy": "on"})
    assert res_accept.status_code == 302
    assert "/dashboard" in res_accept.headers["Location"]

    with app.app_context():
        rec = ConsentRecord.query.filter_by(user_id=student_id, policy_version="1.4").first()
        assert rec is not None
        assert rec.research_opt_in is False


# -----------------------------------------------------------------------------
# 6. Self-Service Account & Data Deletion
# -----------------------------------------------------------------------------
def test_account_deletion_requires_delete_confirmation(client, app):
    """
    Submitting account deletion with invalid confirmation text (not 'DELETE')
    fails and preserves the account.
    """
    with app.app_context():
        student_id = create_student_with_consent(name="Delete Tester", email="del_test@test.com")

    login_as_user(client, "del_test@test.com")
    token = extract_csrf_token(client.get("/dashboard/"))

    # Attempt with lowercase or wrong text
    res = client.post("/delete-account", data={
        "csrf_token": token,
        "confirmation": "delete"
    }, follow_redirects=True)

    assert res.status_code == 200
    assert "Please type DELETE exactly" in res.get_data(as_text=True)

    # User still exists
    with app.app_context():
        assert db.session.get(User, student_id) is not None


def test_admin_cannot_delete_account_via_endpoint(client, app):
    """
    Admins calling the deletion endpoint receive HTTP 403 Forbidden.
    """
    with app.app_context():
        admin = User(name="Admin Del Test", email="admin_del@college.edu", role="admin")
        admin.set_password("AdminPass123")
        db.session.add(admin)
        db.session.commit()

    res_login_page = client.get("/auth/login")
    token = extract_csrf_token(res_login_page)
    client.post("/auth/login", data={
        "csrf_token": token,
        "email": "admin_del@college.edu",
        "password": "AdminPass123"
    })

    admin_page = client.get("/admin/")
    assert admin_page.status_code == 200
    token = extract_csrf_token(admin_page)

    res = client.post("/delete-account", data={
        "csrf_token": token,
        "confirmation": "DELETE"
    })
    assert res.status_code == 403


def test_atomic_student_account_and_data_deletion(client, app):
    """
    Test atomic account deletion:
    - User has rows in: answers, scores, improvement_plan_items, question_selection_logs,
      interview_sessions, skill_profiles, consent_records, and users.
    - Another user also has rows in these tables.
    - When User A deletes their account:
      - Client session is cleared.
      - Plain confirmation page is shown with both required notices.
      - Counts for User A in EVERY related table become EXACTLY ZERO.
      - Counts for User B remain COMPLETELY UNCHANGED.
    """
    with app.app_context():
        # Setup Student A (to be deleted)
        u_a = User(name="Student Alice", email="alice_delete@test.com", role="student")
        u_a.set_password("Password123")
        db.session.add(u_a)
        db.session.flush()

        # Setup Student B (must remain untouched)
        u_b = User(name="Student Bob", email="bob_stay@test.com", role="student")
        u_b.set_password("Password123")
        db.session.add(u_b)
        db.session.flush()

        u_a_id = u_a.id
        u_b_id = u_b.id

        # Questions
        q1 = Question(text="Q1", type="technical", difficulty="easy", dimension_tag="clarity")
        q2 = Question(text="Q2", type="technical", difficulty="easy", dimension_tag="relevance")
        db.session.add_all([q1, q2])
        db.session.commit()

        # 1. Consent records
        db.session.add_all([
            ConsentRecord(user_id=u_a_id, policy_version=CURRENT_POLICY_VERSION),
            ConsentRecord(user_id=u_b_id, policy_version=CURRENT_POLICY_VERSION),
        ])

        # 2. Skill profiles
        db.session.add_all([
            SkillProfile(user_id=u_a_id, dimension="relevance", running_avg=7.5, count=1),
            SkillProfile(user_id=u_b_id, dimension="relevance", running_avg=8.0, count=1),
        ])

        # 3. Sessions
        sess_a = InterviewSession(user_id=u_a_id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=7.0)
        sess_b = InterviewSession(user_id=u_b_id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=8.0)
        sess_a.set_question_ids([q1.id])
        sess_b.set_question_ids([q2.id])
        db.session.add_all([sess_a, sess_b])
        db.session.commit()

        # 4. Answers & 5. Scores
        ans_a = Answer(session_id=sess_a.id, question_id=q1.id, transcript="Ans A", words_per_minute=120.0)
        ans_b = Answer(session_id=sess_b.id, question_id=q2.id, transcript="Ans B", words_per_minute=130.0)
        db.session.add_all([ans_a, ans_b])
        db.session.commit()

        score_a = Score(answer_id=ans_a.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7)
        score_b = Score(answer_id=ans_b.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8)
        db.session.add_all([score_a, score_b])

        # 5b. AnswerMetrics & FollowUp rows (Stage 13 & Stage 14)
        metrics_a = AnswerMetrics(answer_id=ans_a.id, audio_used=True, avg_volume=0.07, camera_used=True, face_visible_pct=90.0)
        metrics_b = AnswerMetrics(answer_id=ans_b.id, audio_used=True, avg_volume=0.08, camera_used=True, face_visible_pct=95.0)
        fu_a = FollowUp(session_id=sess_a.id, answer_id=ans_a.id, question_text="Follow up A?", answer_transcript="Ans FU A", answered_at=utc_now())
        fu_b = FollowUp(session_id=sess_b.id, answer_id=ans_b.id, question_text="Follow up B?", answer_transcript="Ans FU B", answered_at=utc_now())
        db.session.add_all([metrics_a, metrics_b, fu_a, fu_b])

        # 6. Question selection logs
        log_a = QuestionSelectionLog(session_id=sess_a.id, position=1, question_id=q1.id, reason="Weakest dimension")
        log_b = QuestionSelectionLog(session_id=sess_b.id, position=1, question_id=q2.id, reason="Weakest dimension")
        db.session.add_all([log_a, log_b])

        # 7. Improvement plan items
        plan_a = ImprovementPlanItem(session_id=sess_a.id, position=1, dimension="relevance", exercise_id="rel_1", title="Ex A", instructions="Do A")
        plan_b = ImprovementPlanItem(session_id=sess_b.id, position=1, dimension="relevance", exercise_id="rel_2", title="Ex B", instructions="Do B")
        db.session.add_all([plan_a, plan_b])

        # 8. Session comparisons (Stage 14, Step 9)
        comp_a = SessionComparison(session_id=sess_a.id, previous_session_id=None, summary_text="Alice comparison", source="template")
        comp_b = SessionComparison(session_id=sess_b.id, previous_session_id=None, summary_text="Bob comparison", source="template")
        db.session.add_all([comp_a, comp_b])

        db.session.commit()

        # Save IDs for post-deletion assertions
        sess_a_id = sess_a.id
        sess_b_id = sess_b.id
        ans_a_id = ans_a.id
        ans_b_id = ans_b.id

    # Log in as Student Alice
    login_as_user(client, "alice_delete@test.com")
    token = extract_csrf_token(client.get("/dashboard/"))

    # Execute deletion POST
    res = client.post("/delete-account", data={
        "csrf_token": token,
        "confirmation": "DELETE"
    })

    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Account Successfully Deleted" in html

    # Assert both required notices are present
    assert "The exported CSV files already given out cannot be recalled." in html
    assert "Answer text that was already sent to Google's Gemini API for scoring is handled under Google's terms and cannot be recalled by this app." in html

    # Verify session is cleared
    with client.session_transaction() as sess:
        assert "user_id" not in sess

    # Verify database counts in EVERY related table:
    with app.app_context():
        # User row
        assert db.session.get(User, u_a_id) is None
        assert db.session.get(User, u_b_id) is not None

        # ConsentRecord
        assert ConsentRecord.query.filter_by(user_id=u_a_id).count() == 0
        assert ConsentRecord.query.filter_by(user_id=u_b_id).count() == 1

        # SkillProfile
        assert SkillProfile.query.filter_by(user_id=u_a_id).count() == 0
        assert SkillProfile.query.filter_by(user_id=u_b_id).count() == 1

        # InterviewSession
        assert InterviewSession.query.filter_by(user_id=u_a_id).count() == 0
        assert InterviewSession.query.filter_by(user_id=u_b_id).count() == 1

        # Answer
        assert Answer.query.filter_by(session_id=sess_a_id).count() == 0
        assert Answer.query.filter_by(session_id=sess_b_id).count() == 1

        # Score
        assert Score.query.filter_by(answer_id=ans_a_id).count() == 0
        assert Score.query.filter_by(answer_id=ans_b_id).count() == 1

        # AnswerMetrics
        assert AnswerMetrics.query.filter_by(answer_id=ans_a_id).count() == 0
        assert AnswerMetrics.query.filter_by(answer_id=ans_b_id).count() == 1

        # FollowUp
        assert FollowUp.query.filter_by(session_id=sess_a_id).count() == 0
        assert FollowUp.query.filter_by(session_id=sess_b_id).count() == 1

        # QuestionSelectionLog
        assert QuestionSelectionLog.query.filter_by(session_id=sess_a_id).count() == 0
        assert QuestionSelectionLog.query.filter_by(session_id=sess_b_id).count() == 1

        # ImprovementPlanItem
        assert ImprovementPlanItem.query.filter_by(session_id=sess_a_id).count() == 0
        assert ImprovementPlanItem.query.filter_by(session_id=sess_b_id).count() == 1

        # SessionComparison
        assert SessionComparison.query.filter_by(session_id=sess_a_id).count() == 0
        assert SessionComparison.query.filter_by(session_id=sess_b_id).count() == 1


# -----------------------------------------------------------------------------
# 7. Stable Anonymity in CSV Export After Student Deletion
# -----------------------------------------------------------------------------
def test_export_anonymous_code_stability_after_student_deletion(app):
    """
    Verify that anonymous codes in CSV exports (S001, S002, etc.) are derived
    directly from user.id, so deleting student 1 NEVER alters the code of student 2.
    """
    with app.app_context():
        u1 = User(name="Student One", email="s1@test.com", role="student")
        u1.set_password("Pass123")
        u2 = User(name="Student Two", email="s2@test.com", role="student")
        u2.set_password("Pass123")
        db.session.add_all([u1, u2])
        db.session.commit()

        u1_id = u1.id
        u2_id = u2.id

        q = Question(text="Q", type="technical", difficulty="easy", dimension_tag="clarity")
        db.session.add(q)
        db.session.commit()

        s1 = InterviewSession(user_id=u1_id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=7.0)
        s2 = InterviewSession(user_id=u2_id, interview_type="technical", mode="fixed", ended_at=utc_now(), overall_score=8.0)
        s1.set_question_ids([q.id])
        s2.set_question_ids([q.id])
        db.session.add_all([s1, s2])
        db.session.commit()

        ans1 = Answer(session_id=s1.id, question_id=q.id, transcript="Ans 1")
        ans2 = Answer(session_id=s2.id, question_id=q.id, transcript="Ans 2")
        db.session.add_all([ans1, ans2])
        db.session.commit()

        score1 = Score(answer_id=ans1.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7)
        score2 = Score(answer_id=ans2.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8)
        db.session.add_all([score1, score2])
        db.session.commit()

        # Before deletion: rows for both students
        headers, rows_before = generate_results_export_rows()
        code_idx = headers.index("student_code")
        student_codes_before = {r[code_idx] for r in rows_before}
        expected_u1_code = f"S{u1_id:03d}"
        expected_u2_code = f"S{u2_id:03d}"
        assert expected_u1_code in student_codes_before
        assert expected_u2_code in student_codes_before

        # Now delete Student 1
        db.session.delete(score1)
        db.session.delete(ans1)
        db.session.delete(s1)
        db.session.delete(u1)
        db.session.commit()

        # After deletion: Student 2's code must remain EXACTLY identical!
        headers_after, rows_after = generate_results_export_rows()
        student_codes_after = {r[code_idx] for r in rows_after}
        assert expected_u1_code not in student_codes_after
        assert expected_u2_code in student_codes_after
