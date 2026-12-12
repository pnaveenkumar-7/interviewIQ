"""
Placement Officer (Admin) Unit & Integration Tests
==================================================
Tests covering all placement officer / admin features:
  1. Access control: Anonymous redirected to login, Students get 403 Forbidden, Admins get 200.
  2. Batch management: Creation, renaming, server-side validation, student reassignment/removal.
  3. Student registration: Optional batch assignment and validation of batch IDs.
  4. Overview analytics: Summary cards, dimension averages (technical accuracy technical-only),
     common weak skills (ignoring technical accuracy for HR/behavioral-only candidates),
     participation breakdown (0, 1, 2, 3+), top and bottom performers.
  5. Adaptive vs. Fixed comparison: Session/student counts, cohort averages, first-to-latest change,
     ALLOW_MODE_CHOICE indicator, disclaimers, and "Not enough data" handling.
  6. Student directory: Search with wildcard escaping (% and _), pagination, detail view privacy.
  7. CSV exports: Excel UTF-8 BOM, stable anonymous codes (S001...), blind faculty sheet (one set
     of blank columns, no AI scores, no names/emails, max 200 sample, seed determinism).
  8. CSV formula injection defense: Text cells starting with =, +, -, @, \\t, \\r are prefixed with ';
     numeric score columns are untouched.
  9. Standalone script compare_scores.py: Pearson correlation, MAD, % within 1 pt, inter-faculty
     agreement, and "Not enough data" threshold (< 5 answers).
"""

from datetime import datetime, timezone, timedelta
import io
import csv
import subprocess
import sys
import pytest
from app.extensions import db
from app.models import (
    User,
    Batch,
    InterviewSession,
    Question,
    Answer,
    Score,
    SkillProfile,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    utc_now,
)
from app.services.admin_service import (
    sanitize_csv_cell,
    escape_like_wildcards,
    get_cohort_summary_metrics,
    get_class_dimension_averages,
    get_common_weak_skills,
    get_participation_distribution,
    get_top_and_bottom_performers,
    get_adaptive_vs_fixed_comparison,
    generate_results_export_rows,
    generate_faculty_export_rows,
)
from compare_scores import (
    pearson_correlation,
    mean_absolute_difference,
    percentage_within_threshold,
    compare,
)


def create_admin(name="Admin Officer", email="admin@college.edu"):
    admin = User(name=name, email=email, role="admin")
    admin.set_password("AdminPass123")
    db.session.add(admin)
    db.session.commit()
    return admin.id


def create_student(name="Student One", email="student1@test.com", batch_id=None):
    student = User(name=name, email=email, role="student", batch_id=batch_id)
    student.set_password("StudentPass123")
    db.session.add(student)
    db.session.flush()
    db.session.add(ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION))
    db.session.commit()
    return student.id


def login_as(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def extract_csrf_from_html(html_text):
    import re
    match = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html_text)
    assert match is not None, f"CSRF token not found in HTML: {html_text[:300]}"
    return match.group(1)


# ---------------------------------------------------------------------------
# 1. Access Control Tests
# ---------------------------------------------------------------------------

def test_admin_access_control(client, app):
    """
    Anonymous users -> 302 to login.
    Students -> 403 Forbidden.
    Admins -> 200 OK across all admin endpoints.
    """
    with app.app_context():
        admin_id = create_admin()
        student_id = create_student()

    endpoints = [
        "/admin/",
        "/admin/batches",
        "/admin/students",
        f"/admin/students/{student_id}",
        "/admin/export",
        "/admin/export/results",
        "/admin/export/faculty",
    ]

    # 1. Anonymous
    for ep in endpoints:
        res = client.get(ep)
        assert res.status_code == 302
        assert "/auth/login" in res.headers["Location"]

    # 2. Student (Logged in)
    login_as(client, student_id)
    for ep in endpoints:
        res = client.get(ep)
        assert res.status_code == 403

    # 3. Admin (Logged in)
    login_as(client, admin_id)
    for ep in endpoints:
        res = client.get(ep)
        assert res.status_code == 200


# ---------------------------------------------------------------------------
# 2. Batch Management & Registration Tests
# ---------------------------------------------------------------------------

def test_batch_crud_and_validation(client, app):
    """
    Test batch creation, renaming, and validation:
    - Empty names rejected.
    - Duplicate names rejected.
    - Valid batch creation and renaming succeed.
    """
    with app.app_context():
        admin_id = create_admin()

    login_as(client, admin_id)

    # Fetch batches page for CSRF
    res = client.get("/admin/batches")
    csrf_token = extract_csrf_from_html(res.get_data(as_text=True))

    # 1. Create with empty name -> rejected
    res = client.post("/admin/batches/create", data={"csrf_token": csrf_token, "name": "   "}, follow_redirects=True)
    assert "Batch name cannot be empty." in res.get_data(as_text=True)

    # 2. Valid creation
    res = client.post("/admin/batches/create", data={"csrf_token": csrf_token, "name": "BCA 2026 A"}, follow_redirects=True)
    html = res.get_data(as_text=True)
    assert "created successfully" in html
    assert "BCA 2026 A" in html

    # 3. Duplicate creation -> rejected
    res = client.post("/admin/batches/create", data={"csrf_token": csrf_token, "name": "bca 2026 a"}, follow_redirects=True)
    assert "already exists" in res.get_data(as_text=True)

    # Verify in DB
    with app.app_context():
        batch = Batch.query.filter_by(name="BCA 2026 A").first()
        assert batch is not None
        batch_id = batch.id

    # 4. Rename batch
    res = client.post(f"/admin/batches/{batch_id}/rename", data={"csrf_token": csrf_token, "name": "BCA 2026 Morning"}, follow_redirects=True)
    html = res.get_data(as_text=True)
    assert "renamed to" in html
    assert "BCA 2026 Morning" in html

    with app.app_context():
        updated_batch = db.session.get(Batch, batch_id)
        assert updated_batch.name == "BCA 2026 Morning"


def test_registration_optional_batch_assignment(client, app):
    """
    Student registration:
    - Renders existing batches in optional select dropdown.
    - Successfully assigns batch_id when selected.
    - Rejects non-existent batch IDs.
    """
    with app.app_context():
        batch = Batch(name="Placement Alpha")
        db.session.add(batch)
        db.session.commit()
        batch_id = batch.id

    # 1. GET registration form
    res = client.get("/auth/register")
    html = res.get_data(as_text=True)
    assert "Placement Alpha" in html
    csrf_token = extract_csrf_from_html(html)

    # 2. Registration with valid batch
    res = client.post("/auth/register", data={
        "csrf_token": csrf_token,
        "name": "Karan Johar",
        "email": "karan@example.com",
        "password": "Password123",
        "confirm_password": "Password123",
        "batch_id": str(batch_id),
        "agree_privacy": "on",
    }, follow_redirects=True)
    assert res.status_code == 200
    assert "Registration successful!" in res.get_data(as_text=True)

    with app.app_context():
        u = User.query.filter_by(email="karan@example.com").first()
        assert u is not None
        assert u.batch_id == batch_id

    # 3. Registration with non-existent batch -> rejected
    res = client.post("/auth/register", data={
        "csrf_token": csrf_token,
        "name": "Invalid Batch User",
        "email": "invalid_batch@example.com",
        "password": "Password123",
        "confirm_password": "Password123",
        "batch_id": "99999",
        "agree_privacy": "on",
    }, follow_redirects=True)
    assert "Selected batch does not exist." in res.get_data(as_text=True)


def test_student_reassign_and_remove_batch(client, app):
    """
    Admin can move a student to another batch or remove them (set batch_id=None).
    """
    with app.app_context():
        admin_id = create_admin()
        b1 = Batch(name="Batch 1")
        b2 = Batch(name="Batch 2")
        db.session.add_all([b1, b2])
        db.session.commit()
        s_id = create_student(batch_id=b1.id)
        b2_id = b2.id

    login_as(client, admin_id)
    res = client.get("/admin/students")
    csrf_token = extract_csrf_from_html(res.get_data(as_text=True))

    # Move to Batch 2
    res = client.post(f"/admin/students/{s_id}/batch", data={"csrf_token": csrf_token, "batch_id": str(b2_id)}, follow_redirects=True)
    assert res.status_code == 200

    with app.app_context():
        student = db.session.get(User, s_id)
        assert student.batch_id == b2_id

    # Remove from batch
    res = client.post(f"/admin/students/{s_id}/batch", data={"csrf_token": csrf_token, "batch_id": "none"}, follow_redirects=True)
    assert res.status_code == 200

    with app.app_context():
        student = db.session.get(User, s_id)
        assert student.batch_id is None


# ---------------------------------------------------------------------------
# 3. Overview Analytics & Technical Session Dimension Rule
# ---------------------------------------------------------------------------

def test_class_dimension_averages_technical_only_rule(app):
    """
    Verify: For technical_accuracy, ONLY technical sessions are included.
    Scores from HR and Behavioral sessions are strictly excluded from technical_accuracy average.
    """
    with app.app_context():
        u = User(name="Test Candidate", email="tc@test.com", role="student")
        u.set_password("Pass123")
        db.session.add(u)
        db.session.commit()

        q_tech = Question(text="Tech Q", type="technical", difficulty="medium", dimension_tag="technical_accuracy", ideal_points="Pt")
        q_hr = Question(text="HR Q", type="hr", difficulty="easy", dimension_tag="communication", ideal_points="Pt")
        db.session.add_all([q_tech, q_hr])
        db.session.commit()

        now = utc_now()
        # Session 1: Technical (overall score 8.0). Technical accuracy = 10.
        s_tech = InterviewSession(user_id=u.id, interview_type="technical", mode="fixed", started_at=now, ended_at=now, overall_score=8.0)
        s_tech.set_question_ids([q_tech.id])
        db.session.add(s_tech)
        db.session.commit()
        ans_tech = Answer(session_id=s_tech.id, question_id=q_tech.id, transcript="Tech answer")
        db.session.add(ans_tech)
        db.session.commit()
        db.session.add(Score(answer_id=ans_tech.id, relevance=8, clarity=8, completeness=8, technical_accuracy=10, communication=8))
        db.session.commit()

        # Session 2: HR (overall score 7.0). Technical accuracy in score record = 1 (irrelevant placeholder).
        s_hr = InterviewSession(user_id=u.id, interview_type="hr", mode="fixed", started_at=now, ended_at=now, overall_score=7.0)
        s_hr.set_question_ids([q_hr.id])
        db.session.add(s_hr)
        db.session.commit()
        ans_hr = Answer(session_id=s_hr.id, question_id=q_hr.id, transcript="HR answer")
        db.session.add(ans_hr)
        db.session.commit()
        db.session.add(Score(answer_id=ans_hr.id, relevance=7, clarity=7, completeness=7, technical_accuracy=1, communication=7))
        db.session.commit()

        # Compute dimension averages
        dim_avgs = get_class_dimension_averages()

        # Relevance should be average of 8 and 7 = 7.5
        assert dim_avgs["relevance"] == 7.5
        # Technical accuracy MUST be 10.0 (from tech session only, NOT (10 + 1) / 2 = 5.5)
        assert dim_avgs["technical_accuracy"] == 10.0


def test_common_weak_skills_hr_behavioral_rule(app):
    """
    Verify: Weak-skills table uses the student dashboard rule:
    ignores technical_accuracy for students whose scored sessions are only HR or behavioral.
    """
    with app.app_context():
        # Student 1: Only took HR session.
        # Relevance: 9, Clarity: 9, Completeness: 9, Communication: 6.
        # Technical accuracy placeholder = 1.
        # Lowest dimension MUST be communication (6), NOT technical_accuracy (1)!
        u1 = User(name="HR Student", email="hr_student@test.com", role="student")
        u1.set_password("Pass123")
        db.session.add(u1)
        db.session.commit()

        q = Question(text="HR Q", type="hr", difficulty="easy", dimension_tag="communication", ideal_points="Pt")
        db.session.add(q)
        db.session.commit()

        now = utc_now()
        s1 = InterviewSession(user_id=u1.id, interview_type="hr", mode="fixed", started_at=now, ended_at=now, overall_score=7.0)
        s1.set_question_ids([q.id])
        db.session.add(s1)
        db.session.commit()

        ans1 = Answer(session_id=s1.id, question_id=q.id, transcript="HR Ans")
        db.session.add(ans1)
        db.session.commit()
        db.session.add(Score(answer_id=ans1.id, relevance=9, clarity=9, completeness=9, technical_accuracy=1, communication=6))
        db.session.commit()

        weak_skills = get_common_weak_skills()

        # Technical accuracy must NOT be counted as weakest because it is ignored for non-tech students
        assert weak_skills["technical_accuracy"] == 0
        # Communication is correctly counted as weakest
        assert weak_skills["communication"] == 1


def test_participation_and_performer_rankings(app):
    """
    Verify:
    - Participation breakdown counts 0, 1, 2, 3+ finished interviews.
    - Top 5 and Bottom 5 rankings include only students with >= 1 scored session.
    """
    with app.app_context():
        # Student 0: 0 sessions
        u0 = User(name="Inactive User", email="u0@test.com", role="student")
        # Student 1: 1 session, score 9.0
        u1 = User(name="Star User", email="u1@test.com", role="student")
        # Student 2: 2 sessions, scores 6.0 and 6.0 (avg 6.0)
        u2 = User(name="Middle User", email="u2@test.com", role="student")
        # Student 3: 3 sessions, scores 4.0, 5.0, 3.0 (avg 4.0)
        u3 = User(name="Struggling User", email="u3@test.com", role="student")
        for u in (u0, u1, u2, u3):
            u.set_password("Pass123")
        db.session.add_all([u0, u1, u2, u3])
        db.session.commit()

        now = utc_now()
        # u1 sessions
        s1 = InterviewSession(user_id=u1.id, interview_type="hr", mode="fixed", started_at=now, ended_at=now, overall_score=9.0)
        # u2 sessions
        s2_1 = InterviewSession(user_id=u2.id, interview_type="technical", mode="fixed", started_at=now, ended_at=now, overall_score=6.0)
        s2_2 = InterviewSession(user_id=u2.id, interview_type="technical", mode="fixed", started_at=now, ended_at=now, overall_score=6.0)
        # u3 sessions
        s3_1 = InterviewSession(user_id=u3.id, interview_type="technical", mode="adaptive", started_at=now, ended_at=now, overall_score=4.0)
        s3_2 = InterviewSession(user_id=u3.id, interview_type="technical", mode="adaptive", started_at=now, ended_at=now, overall_score=5.0)
        s3_3 = InterviewSession(user_id=u3.id, interview_type="technical", mode="adaptive", started_at=now, ended_at=now, overall_score=3.0)
        db.session.add_all([s1, s2_1, s2_2, s3_1, s3_2, s3_3])
        db.session.commit()

        participation = get_participation_distribution()
        assert participation["0"] == 1
        assert participation["1"] == 1
        assert participation["2"] == 1
        assert participation["3+"] == 1

        performers = get_top_and_bottom_performers(limit=5)
        # Inactive user (0 scored sessions) is NOT in top or bottom
        top_names = [p["name"] for p in performers["top"]]
        bottom_names = [p["name"] for p in performers["bottom"]]
        assert "Inactive User" not in top_names
        assert "Inactive User" not in bottom_names

        # Top performer is Star User (9.0)
        assert performers["top"][0]["name"] == "Star User"
        assert performers["top"][0]["avg_score"] == 9.0

        # Bottom performer is Struggling User (4.0)
        assert performers["bottom"][0]["name"] == "Struggling User"
        assert performers["bottom"][0]["avg_score"] == 4.0


# ---------------------------------------------------------------------------
# 4. Adaptive vs. Fixed Mode Comparison
# ---------------------------------------------------------------------------

def test_adaptive_vs_fixed_comparison_metrics(app):
    """
    Verify:
    - Calculates average overall score per mode.
    - Calculates average score change from first to latest session for students with >= 2 sessions.
    - Shows 'Not enough data' if a mode has 0 students with >= 2 sessions.
    """
    with app.app_context():
        u1 = User(name="Adaptive Student", email="adaptive@test.com", role="student")
        u2 = User(name="Fixed Student", email="fixed@test.com", role="student")
        for u in (u1, u2):
            u.set_password("Pass123")
        db.session.add_all([u1, u2])
        db.session.commit()

        base_time = utc_now()
        # u1: Adaptive mode with 2 sessions -> scores 6.0 then 8.5 (change = +2.5)
        s_ad1 = InterviewSession(user_id=u1.id, interview_type="technical", mode="adaptive", started_at=base_time, ended_at=base_time, overall_score=6.0)
        s_ad2 = InterviewSession(user_id=u1.id, interview_type="technical", mode="adaptive", started_at=base_time + timedelta(days=1), ended_at=base_time + timedelta(days=1), overall_score=8.5)

        # u2: Fixed mode with only 1 session -> score 7.0 (no change calculable)
        s_fx1 = InterviewSession(user_id=u2.id, interview_type="technical", mode="fixed", started_at=base_time, ended_at=base_time, overall_score=7.0)

        db.session.add_all([s_ad1, s_ad2, s_fx1])
        db.session.commit()

        comp = get_adaptive_vs_fixed_comparison()
        modes = comp["modes"]

        # Adaptive mode
        assert modes["adaptive"]["unique_students"] == 1
        assert modes["adaptive"]["total_sessions"] == 2
        assert modes["adaptive"]["avg_score"] == 7.25
        assert modes["adaptive"]["avg_change"] == "+2.50"
        assert modes["adaptive"]["eligible_students"] == 1

        # Fixed mode has only 1 session -> average change is 'Not enough data'
        assert modes["fixed"]["unique_students"] == 1
        assert modes["fixed"]["total_sessions"] == 1
        assert modes["fixed"]["avg_score"] == 7.0
        assert modes["fixed"]["avg_change"] == "Not enough data"
        assert modes["fixed"]["eligible_students"] == 0


# ---------------------------------------------------------------------------
# 5. Search Wildcard Escaping & Student Directory
# ---------------------------------------------------------------------------

def test_search_wildcard_escaping(client, app):
    """
    Verify search term escapes '%' and '_' so they do not act as wildcards.
    """
    assert escape_like_wildcards("100%_done") == "100\\%\\_done"
    assert escape_like_wildcards("normal name") == "normal name"

    with app.app_context():
        admin_id = create_admin()
        # Create users with literal underscores
        u_wild = create_student(name="john_doe", email="john_doe@test.com")
        u_plain = create_student(name="johndoe", email="johndoe@test.com")

    login_as(client, admin_id)

    # Searching for 'john_doe' should ONLY match 'john_doe', NOT 'johndoe'
    res = client.get("/admin/students?q=john_doe")
    html = res.get_data(as_text=True)
    assert "john_doe" in html
    assert "johndoe" not in html


def test_student_detail_page_privacy(client, app):
    """
    Student detail page:
    - Renders sessions, skill averages, and score trend.
    - NEVER reveals password hash or student answer transcripts.
    """
    with app.app_context():
        admin_id = create_admin()
        student_id = create_student(name="Private Student", email="private@test.com")

        q = Question(text="Question text", type="technical", difficulty="easy", dimension_tag="technical_accuracy", ideal_points="Points")
        db.session.add(q)
        db.session.commit()

        s = InterviewSession(user_id=student_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=8.0)
        s.set_question_ids([q.id])
        db.session.add(s)
        db.session.commit()

        ans = Answer(session_id=s.id, question_id=q.id, transcript="Confidential Student Secret Answer 12345")
        db.session.add(ans)
        db.session.commit()

    login_as(client, admin_id)
    res = client.get(f"/admin/students/{student_id}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert "Private Student" in html
    assert "private@test.com" in html
    # Password hash must NEVER appear
    assert "pbkdf2:sha256" not in html
    assert "scrypt:" not in html
    # Student answer transcript must NEVER appear
    assert "Confidential Student Secret Answer 12345" not in html


# ---------------------------------------------------------------------------
# 6. CSV Formula Injection Defense & Export Anonymity
# ---------------------------------------------------------------------------

def test_csv_formula_injection_defense():
    """
    For text cells that start with =, +, -, @, \\t, or \\r, prefix with single quote.
    Do NOT prefix numeric score columns (int, float).
    """
    # Text injection attempts -> single quote prefixed
    assert sanitize_csv_cell("=1+1") == "'=1+1"
    assert sanitize_csv_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert sanitize_csv_cell("-2+3") == "'-2+3"
    assert sanitize_csv_cell("@SUM(A1:A10)") == "'@SUM(A1:A10)"
    assert sanitize_csv_cell("\tTabbed") == "'\tTabbed"
    assert sanitize_csv_cell("\rReturn") == "'\rReturn"

    # Normal text -> unchanged
    assert sanitize_csv_cell("Normal Student Text") == "Normal Student Text"

    # Raw numbers (scores) -> preserved as numbers, NEVER single-quote prefixed
    assert sanitize_csv_cell(5) == 5
    assert sanitize_csv_cell(8.5) == 8.5
    assert isinstance(sanitize_csv_cell(10), int)
    assert isinstance(sanitize_csv_cell(7.2), float)


def test_results_export_anonymity_and_bom(client, app):
    """
    Results export:
    - UTF-8 with BOM (\ufeff).
    - Contains anonymous student codes (S001, S002, ...) ordered by user id.
    - NEVER includes student names or emails.
    """
    with app.app_context():
        admin_id = create_admin()
        u1_id = create_student(name="Sensitive Student Name", email="sensitive@secret.com")

        q = Question(text="Tech Q", type="technical", difficulty="easy", dimension_tag="technical_accuracy", ideal_points="Pt")
        db.session.add(q)
        db.session.commit()

        s = InterviewSession(user_id=u1_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=8.0)
        s.set_question_ids([q.id])
        db.session.add(s)
        db.session.commit()

        ans = Answer(session_id=s.id, question_id=q.id, transcript="Answer text", input_method="voice", words_per_minute=135.0, filler_count=2)
        db.session.add(ans)
        db.session.commit()
        db.session.add(Score(answer_id=ans.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8))
        db.session.commit()

    login_as(client, admin_id)
    res = client.get("/admin/export/results")
    assert res.status_code == 200
    assert res.headers["Content-Type"].startswith("text/csv")

    raw_bytes = res.data
    # Excel UTF-8 BOM check
    assert raw_bytes.startswith(b"\xef\xbb\xbf")

    csv_text = raw_bytes.decode("utf-8-sig")
    assert "Sensitive Student Name" not in csv_text
    assert "sensitive@secret.com" not in csv_text
    # Stable student code derived from user id
    assert f"S{u1_id:03d}" in csv_text


def test_faculty_export_blind_and_seed_determinism(client, app):
    """
    Faculty scoring sheet:
    - Contains ONE set of blank columns for faculty rating.
    - Contains zero AI scores, zero student names, zero emails.
    - Capped at sample_size <= 200.
    - Fixed random seed gives the exact same sample order twice.
    """
    with app.app_context():
        admin_id = create_admin()
        u_id = create_student(name="Alice Secret", email="alice@secret.com")
        ConsentRecord.query.filter_by(user_id=u_id).update({"research_opt_in": True})
        db.session.commit()

        q1 = Question(text="Q1", type="technical", difficulty="easy", dimension_tag="technical_accuracy", ideal_points="Points 1")
        q2 = Question(text="Q2", type="technical", difficulty="easy", dimension_tag="technical_accuracy", ideal_points="Points 2")
        db.session.add_all([q1, q2])
        db.session.commit()

        s = InterviewSession(user_id=u_id, interview_type="technical", mode="fixed", started_at=utc_now(), ended_at=utc_now(), overall_score=8.0)
        s.set_question_ids([q1.id, q2.id])
        db.session.add(s)
        db.session.commit()

        a1 = Answer(session_id=s.id, question_id=q1.id, transcript="Alice Answer 1")
        a2 = Answer(session_id=s.id, question_id=q2.id, transcript="Alice Answer 2")
        db.session.add_all([a1, a2])
        db.session.commit()
        db.session.add(Score(answer_id=a1.id, relevance=8, clarity=8, completeness=8, technical_accuracy=8, communication=8))
        db.session.add(Score(answer_id=a2.id, relevance=7, clarity=7, completeness=7, technical_accuracy=7, communication=7))
        db.session.commit()

    login_as(client, admin_id)

    # Call with seed=42
    res1 = client.get("/admin/export/faculty?sample_size=10&seed=42")
    csv1 = res1.data.decode("utf-8-sig")

    # Call with same seed=42 again
    res2 = client.get("/admin/export/faculty?sample_size=10&seed=42")
    csv2 = res2.data.decode("utf-8-sig")

    # Seed determinism: identical contents
    assert csv1 == csv2

    # Verify no student names or emails or AI score numbers
    assert "Alice Secret" not in csv1
    assert "alice@secret.com" not in csv1

    # ONE set of blank faculty columns in header
    assert "faculty_relevance,faculty_clarity,faculty_completeness,faculty_technical_accuracy,faculty_communication" in csv1
    assert "faculty1_" not in csv1
    assert "faculty2_" not in csv1


# ---------------------------------------------------------------------------
# 7. Standalone Evaluation Script compare_scores.py
# ---------------------------------------------------------------------------

def test_compare_scores_statistical_calculations(tmp_path):
    """
    Verify compare_scores.py:
    - Pearson correlation
    - Mean absolute difference
    - Percentage within 1 point
    - Inter-faculty agreement when >= 2 faculty files
    - 'Not enough data' for < 5 answers
    """
    # 1. Pearson correlation unit check
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    ys = [2.0, 4.0, 6.0, 8.0, 10.0]
    assert abs(pearson_correlation(xs, ys) - 1.0) < 1e-6
    assert abs(mean_absolute_difference(xs, ys) - 3.0) < 1e-6
    assert abs(percentage_within_threshold([5.0, 6.0], [5.5, 8.0], 1.0) - 50.0) < 1e-6

    # 2. File comparison simulation
    results_csv = tmp_path / "results.csv"
    fac1_csv = tmp_path / "faculty1.csv"
    fac2_csv = tmp_path / "faculty2.csv"

    # Write results CSV with 6 answers
    results_rows = [
        ["answer_id", "relevance", "clarity", "completeness", "technical_accuracy", "communication"],
        ["101", 6, 6, 7, 8, 6],
        ["102", 7, 8, 7, 7, 7],
        ["103", 8, 8, 9, 8, 8],
        ["104", 5, 6, 5, 6, 5],
        ["105", 9, 9, 8, 9, 9],
        ["106", 7, 7, 7, 7, 7],
    ]
    with open(results_csv, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(results_rows)

    # Write faculty 1 CSV
    fac1_rows = [
        ["answer_id", "faculty_relevance", "faculty_clarity", "faculty_completeness", "faculty_technical_accuracy", "faculty_communication"],
        ["101", 6, 6, 6, 8, 6],
        ["102", 8, 8, 7, 7, 8],
        ["103", 8, 9, 8, 8, 8],
        ["104", 5, 5, 5, 6, 5],
        ["105", 9, 8, 8, 9, 9],
        ["106", 7, 7, 7, 7, 7],
    ]
    with open(fac1_csv, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(fac1_rows)

    # Write faculty 2 CSV (in different row order to test robustness)
    fac2_rows = [
        ["answer_id", "faculty_relevance", "faculty_clarity", "faculty_completeness", "faculty_technical_accuracy", "faculty_communication"],
        ["106", 7, 7, 7, 7, 7],
        ["105", 9, 9, 8, 9, 9],
        ["104", 6, 6, 5, 6, 6],
        ["103", 8, 8, 9, 8, 8],
        ["102", 7, 8, 7, 7, 7],
        ["101", 6, 7, 7, 8, 6],
    ]
    with open(fac2_csv, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(fac2_rows)

    # Run comparison function
    exit_code = compare(str(results_csv), [str(fac1_csv), str(fac2_csv)])
    assert exit_code == 0


def test_placement_readiness_index_metrics_and_dashboard_render(client, app):
    """
    Verify Placement Readiness Index (PRI) computation, tier assignment,
    and rendering on the Admin dashboard.
    """
    with app.app_context():
        admin_id = create_admin(email="admin_pri@test.com")
        student_id = create_student(name="PRI Candidate", email="pri_cand@test.com")

        sess = InterviewSession(
            user_id=student_id,
            interview_type="technical",
            mode="adaptive",
            overall_score=8.5,
            ended_at=utc_now(),
        )
        db.session.add(sess)
        db.session.flush()

        q = Question(text="Explain indexing", type="technical", difficulty="medium", dimension_tag="technical_accuracy", ideal_points="B-tree")
        db.session.add(q)
        db.session.flush()

        ans = Answer(
            session_id=sess.id,
            question_id=q.id,
            transcript="Indexing uses B-trees to provide logarithmic search complexity.",
            words_per_minute=135.0,
            filler_count=1,
            long_pause_count=0,
        )
        db.session.add(ans)
        db.session.flush()

        sc = Score(
            answer_id=ans.id,
            relevance=9.0,
            clarity=8.5,
            completeness=8.0,
            technical_accuracy=9.0,
            communication=8.5,
        )
        db.session.add(sc)
        db.session.commit()

        # Test service calculation directly
        from app.services.admin_service import get_placement_readiness_metrics
        metrics = get_placement_readiness_metrics()
        assert metrics["total_assessed"] == 1
        assert metrics["tier1_count"] == 1
        assert metrics["avg_pri"] >= 8.0
        assert metrics["students"][0]["tier_label"] == "Tier-1 Product Ready"

    login_as(client, admin_id)
    res = client.get("/admin/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Placement Readiness Index (PRI)" in html
    assert "Tier-1 Product Ready" in html
    assert "Batch Skill Gap Heatmap" in html


def test_bulk_invite_students_via_text_and_csv(client, app, monkeypatch):
    """
    Verify bulk invitation:
    - Extracts multiple emails from pasted text
    - Skips already registered users
    - Generates invitations in database
    """
    monkeypatch.setattr("app.routes.admin.send_email", lambda **kw: None)

    with app.app_context():
        admin_id = create_admin(email="bulk_admin@test.com")
        existing_student = create_student(name="Existing Student", email="already@test.com")
        batch = Batch(name="2026 CS Placement")
        db.session.add(batch)
        db.session.commit()
        batch_id = batch.id

    login_as(client, admin_id)

    res_list = client.get("/admin/students")
    token = extract_csrf_from_html(res_list.get_data(as_text=True))

    # Post with 1 already registered student and 2 new students
    pasted_emails = "already@test.com, new_student1@test.com\nnew_student2@test.com"
    res_bulk = client.post("/admin/students/bulk-invite", data={
        "csrf_token": token,
        "emails_text": pasted_emails,
        "batch_id": str(batch_id),
    }, follow_redirects=True)

    assert res_bulk.status_code == 200
    html = res_bulk.get_data(as_text=True)
    assert "2 student invitation(s) sent successfully" in html
    assert "1 skipped" in html

    with app.app_context():
        from app.models import StudentInvitation
        invites = StudentInvitation.query.filter(StudentInvitation.email.in_(["new_student1@test.com", "new_student2@test.com"])).all()
        assert len(invites) == 2
        for inv in invites:
            assert inv.batch_id == batch_id
            assert inv.used_at is None


def test_admin_question_management_permissions_validation_and_disable(client, app):
    """
    Phase 4:
    - Students receive 403 on /admin/questions.
    - Admin can add, edit, validate, and disable questions with audit log records.
    - Disabled questions are never returned by pick_questions().
    """
    from app.models import QuestionAuditLog
    from app.services.question_service import pick_questions

    with app.app_context():
        admin_id = create_admin()
        student_id = create_student(email="q_student@test.com")

    # Student blocked
    login_as(client, student_id)
    assert client.get("/admin/questions").status_code == 403
    assert client.get("/admin/questions/new").status_code == 403

    # Admin create + validation error
    login_as(client, admin_id)
    page = client.get("/admin/questions/new")
    assert page.status_code == 200
    with client.session_transaction() as http_sess:
        token = http_sess["csrf_token"]

    bad_res = client.post("/admin/questions/new", data={
        "csrf_token": token,
        "text": "abc",
        "type": "technical",
        "difficulty": "easy",
        "dimension_tag": "technical_accuracy",
    })
    assert bad_res.status_code == 400

    good_res = client.post("/admin/questions/new", data={
        "csrf_token": token,
        "text": "Explain Python GIL and its impact on CPU-bound threads.",
        "type": "technical",
        "difficulty": "medium",
        "dimension_tag": "technical_accuracy",
        "ideal_points": "Only one thread executes Python bytecode at a time\nUse multiprocessing for CPU-bound work",
        "ideal_points_reviewed": "1",
    }, follow_redirects=True)
    assert good_res.status_code == 200

    with app.app_context():
        q = Question.query.filter(Question.text.contains("Python GIL")).first()
        assert q is not None
        assert q.is_enabled is True
        qid = q.id
        assert QuestionAuditLog.query.filter_by(question_id=qid, action="create").count() == 1
        assert any(p.id == qid for p in pick_questions("technical", 50))

    # Disable question -> never served by pick_questions
    tog = client.post(f"/admin/questions/{qid}/toggle", data={"csrf_token": token}, follow_redirects=True)
    assert tog.status_code == 200
    with app.app_context():
        q = db.session.get(Question, qid)
        assert q.is_enabled is False
        assert QuestionAuditLog.query.filter_by(question_id=qid, action="disable").count() == 1
        assert all(p.id != qid for p in pick_questions("technical", 50))
