import csv
import io
import json
import math
import re
import sqlite3
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import (
    Answer,
    AnswerMetrics,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    FollowUp,
    InterviewSession,
    Question,
    Score,
    User,
    utc_now,
)
from app.services.admin_service import (
    FACULTY_NA_MARKER,
    generate_faculty_export_rows,
    generate_followup_export_rows,
    get_adaptive_vs_fixed_comparison,
    redact_transcript_pii,
)
from compare_scores import (
    analyze_faculty_agreement,
    build_study_markdown,
    compare,
    read_faculty_csv,
    read_results_csv,
    summarize_followup_sheets,
)


def _extract_csrf(resp):
    html = resp.get_data(as_text=True)
    m = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert m is not None, "CSRF token not found"
    return m.group(1)


def _login(client, email, password="Password123"):
    with client.session_transaction() as sess:
        sess.clear()
    res = client.get("/auth/login")
    tok = _extract_csrf(res)
    client.post(
        "/auth/login",
        data={"csrf_token": tok, "email": email, "password": password},
    )


def _create_user(name, email, role="student", consented=True, research_opt_in=False):
    u = User(name=name, email=email, role=role)
    u.set_password("Password123")
    db.session.add(u)
    db.session.flush()
    if role == "student" and consented:
        rec = ConsentRecord(
            user_id=u.id,
            policy_version=CURRENT_POLICY_VERSION,
            research_opt_in=research_opt_in,
            research_opt_in_at=utc_now() if research_opt_in else None,
            research_policy_version=CURRENT_POLICY_VERSION if research_opt_in else None,
        )
        db.session.add(rec)
    db.session.commit()
    return u


def _seed_question(q_type="technical", text="Explain indexing."):
    q = Question(
        text=text,
        type=q_type,
        difficulty="medium",
        dimension_tag="relevance",
        source="bank",
        ideal_points="Explain lookup tree and write trade-off.",
    )
    db.session.add(q)
    db.session.commit()
    return q


def _add_completed_answer(
    user_id,
    interview_type="technical",
    mode="adaptive",
    transcript="B-tree index speeds up lookups cleanly.",
    q_text=None,
    ai_scores=None,
    with_metrics=False,
    followup_question=None,
    followup_answer=None,
):
    q = _seed_question(
        q_type=interview_type.lower() if interview_type.lower() != "hr" else "HR",
        text=q_text or f"{interview_type} Q for user {user_id}",
    )
    sess = InterviewSession(
        user_id=user_id,
        interview_type=interview_type,
        mode=mode,
        started_at=utc_now() - timedelta(minutes=6),
        ended_at=utc_now(),
        overall_score=8.0,
    )
    sess.set_question_ids([q.id])
    db.session.add(sess)
    db.session.flush()

    ans = Answer(
        session_id=sess.id,
        question_id=q.id,
        transcript=transcript,
        input_method="voice",
        words_per_minute=142.0,
        filler_count=2,
    )
    db.session.add(ans)
    db.session.flush()

    sc_vals = ai_scores or {
        "relevance": 9,
        "clarity": 8,
        "completeness": 8,
        "technical_accuracy": 9,
        "communication": 7,
    }
    db.session.add(
        Score(
            answer_id=ans.id,
            relevance=sc_vals["relevance"],
            clarity=sc_vals["clarity"],
            completeness=sc_vals["completeness"],
            technical_accuracy=sc_vals["technical_accuracy"],
            communication=sc_vals["communication"],
            explanation="Clear response.",
            improvement_tip="Give one example.",
        )
    )

    if with_metrics:
        db.session.add(
            AnswerMetrics(
                answer_id=ans.id,
                audio_used=True,
                avg_volume=0.45,
                volume_variation=0.14,
                longest_pause_sec=1.9,
                speaking_time_ratio=0.77,
                camera_used=True,
                face_visible_pct=96.0,
                eye_contact_pct=83.0,
                head_steadiness=91.0,
                smile_pct=34.0,
            )
        )

    fu = None
    if followup_question:
        fu = FollowUp(
            session_id=sess.id,
            answer_id=ans.id,
            question_text=followup_question,
            answer_transcript=followup_answer,
            answered_at=utc_now() if followup_answer else None,
        )
        db.session.add(fu)

    db.session.commit()
    return sess, ans, fu


# ---------------------------------------------------------------------------
# Part A: Research Opt-In Consent, Unchecked Default, Withdrawal, Deletion
# ---------------------------------------------------------------------------

def test_research_opt_in_default_false_and_optional_during_registration_and_consent(client, app):
    # 1. Registration page renders separate optional checkbox, unchecked by default
    reg_page = client.get("/auth/register")
    assert reg_page.status_code == 200
    reg_html = reg_page.get_data(as_text=True)
    assert 'name="research_opt_in"' in reg_html
    assert "Allow my anonymized interview answers to be reviewed by faculty for evaluating this project" in reg_html
    assert "audio, video, and camera data are never shared" in reg_html.lower()
    assert 'name="research_opt_in" required' not in reg_html

    # Register WITHOUT checking research_opt_in -> succeeds and allows starting interview
    tok = _extract_csrf(reg_page)
    res = client.post(
        "/auth/register",
        data={
            "csrf_token": tok,
            "name": "Opt Out Student",
            "email": "optout_reg@test.com",
            "password": "Password123",
            "confirm_password": "Password123",
            "agree_privacy": "on",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "Registration successful!" in res.get_data(as_text=True)

    with app.app_context():
        u = User.query.filter_by(email="optout_reg@test.com").first()
        rec = ConsentRecord.query.filter_by(user_id=u.id, policy_version=CURRENT_POLICY_VERSION).first()
        assert rec is not None
        assert rec.research_opt_in is False
        assert rec.research_opt_in_at is None

    _login(client, "optout_reg@test.com")
    dash = client.get("/dashboard/")
    assert dash.status_code == 200
    assert "Not Opted In" in dash.get_data(as_text=True)
    assert client.get("/interview/start").status_code == 200

    # 2. Register WITH research_opt_in checked -> persists timestamp & version
    with client.session_transaction() as s:
        s.clear()
    reg2 = client.get("/auth/register")
    tok2 = _extract_csrf(reg2)
    client.post(
        "/auth/register",
        data={
            "csrf_token": tok2,
            "name": "Opt In Student",
            "email": "optin_reg@test.com",
            "password": "Password123",
            "confirm_password": "Password123",
            "agree_privacy": "on",
            "research_opt_in": "on",
        },
    )
    with app.app_context():
        u2 = User.query.filter_by(email="optin_reg@test.com").first()
        rec2 = ConsentRecord.query.filter_by(user_id=u2.id, policy_version=CURRENT_POLICY_VERSION).first()
        assert rec2.research_opt_in is True
        assert rec2.research_opt_in_at is not None
        assert rec2.research_policy_version == CURRENT_POLICY_VERSION


def test_sqlite_schema_upgrade_adds_research_columns_default_false(tmp_path):
    """Simulate an older SQLite DB without research_* columns; create_app safely upgrades it."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, email VARCHAR(120) UNIQUE NOT NULL, password_hash VARCHAR(255) NOT NULL, role VARCHAR(20) NOT NULL, batch_id INTEGER, created_at DATETIME)"
    )
    conn.execute(
        "CREATE TABLE consent_records (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, policy_version VARCHAR(20) NOT NULL, accepted_at DATETIME)"
    )
    conn.execute(
        "INSERT INTO users (id, name, email, password_hash, role) VALUES (1, 'Legacy User', 'legacy@test.com', 'hash', 'student')"
    )
    conn.execute(
        "INSERT INTO consent_records (id, user_id, policy_version) VALUES (1, 1, '1.1')"
    )
    conn.commit()
    conn.close()

    from app import create_app

    upgraded_app = create_app(
        test_config={
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
        }
    )
    with upgraded_app.app_context():
        rec = ConsentRecord.query.filter_by(user_id=1).first()
        assert rec is not None
        assert rec.research_opt_in is False
        assert rec.research_opt_in_at is None
        assert rec.research_policy_version is None


def test_dashboard_withdraw_and_reopt_in_immediately_controls_exports(client, app):
    with app.app_context():
        admin = _create_user("Admin Study", "admin_study@test.com", role="admin", consented=False)
        student = _create_user(
            "Toggle Student",
            "toggle@test.com",
            role="student",
            consented=True,
            research_opt_in=True,
        )
        _, ans, fu = _add_completed_answer(
            student.id,
            interview_type="technical",
            transcript="Polymorphism lets objects share one interface.",
            followup_question="Can you give a Python example of polymorphism?",
        )
        student_id = student.id
        ans_id = ans.id
        fu_id = fu.id

        # Initially opted in -> included in both exports
        _, fac_rows = generate_faculty_export_rows()
        _, fu_rows = generate_followup_export_rows()
        assert any(r[0] == ans_id for r in fac_rows)
        assert any(r[0] == fu_id for r in fu_rows)

    # Student withdraws on dashboard
    _login(client, "toggle@test.com")
    dash = client.get("/dashboard/")
    assert "Opted In" in dash.get_data(as_text=True)
    tok = _extract_csrf(dash)

    res_withdraw = client.post(
        "/privacy/research-consent",
        data={"csrf_token": tok, "research_action": "withdraw"},
        follow_redirects=True,
    )
    assert res_withdraw.status_code == 200
    assert "withdrawn from the evaluation study" in res_withdraw.get_data(as_text=True)
    assert "Not Opted In" in res_withdraw.get_data(as_text=True)

    with app.app_context():
        rec = ConsentRecord.query.filter_by(user_id=student_id).first()
        assert rec.research_opt_in is False
        assert rec.research_withdrawn_at is not None
        _, fac_rows_after = generate_faculty_export_rows()
        _, fu_rows_after = generate_followup_export_rows()
        assert fac_rows_after == []
        assert fu_rows_after == []

    # Re-opt-in immediately brings student back into exports
    dash2 = client.get("/dashboard/")
    tok2 = _extract_csrf(dash2)
    res_optin = client.post(
        "/privacy/research-consent",
        data={"csrf_token": tok2, "research_action": "opt_in"},
        follow_redirects=True,
    )
    assert res_optin.status_code == 200
    assert "Opted In" in res_optin.get_data(as_text=True)

    with app.app_context():
        _, fac_rows_back = generate_faculty_export_rows()
        _, fu_rows_back = generate_followup_export_rows()
        assert len(fac_rows_back) == 1
        assert len(fu_rows_back) == 1


# ---------------------------------------------------------------------------
# Part B: Blind Faculty & Follow-Up Exports, Redaction, Privacy & Deletion
# ---------------------------------------------------------------------------

def test_redact_transcript_pii_masks_emails_phones_ids_and_preserves_tech_terms():
    sample = (
        "Contact me at john.doe@college.edu or +91 98765 43210, my roll number is 23BCA104 "
        "and USN23CS015. We build UTF-8 APIs with HTML5, Python3, and O(log n) lookup."
    )
    redacted = redact_transcript_pii(sample)
    assert "john.doe@college.edu" not in redacted
    assert "98765 43210" not in redacted
    assert "23BCA104" not in redacted
    assert "USN23CS015" not in redacted
    assert "[REDACTED_EMAIL]" in redacted
    assert "[REDACTED_PHONE]" in redacted
    assert "[REDACTED_ID]" in redacted
    # Tech tokens preserved
    assert "UTF-8" in redacted
    assert "HTML5" in redacted
    assert "Python3" in redacted


def test_blind_faculty_export_excludes_non_opted_in_pii_scores_metrics_and_marks_na(client, app):
    with app.app_context():
        admin = _create_user("Admin Exporter", "admin_exp@test.com", role="admin", consented=False)
        opted_stu = _create_user(
            "Opted Confidential Name",
            "opted_secret@college.edu",
            role="student",
            consented=True,
            research_opt_in=True,
        )
        non_opted_stu = _create_user(
            "Hidden Student",
            "hidden_secret@college.edu",
            role="student",
            consented=True,
            research_opt_in=False,
        )

        # Opted student answers across Technical, HR, Behavioral (with PII + metrics + distinctive scores)
        _, a_tech, fu_tech = _add_completed_answer(
            opted_stu.id,
            interview_type="technical",
            transcript="UniqueTechAnswer email me@test.com phone 9876543210 reg 23BCA209.",
            ai_scores={"relevance": 9, "clarity": 9, "completeness": 9, "technical_accuracy": 9, "communication": 9},
            with_metrics=True,
            followup_question="How does B-tree splitting affect write latency?",
        )
        _, a_hr, _ = _add_completed_answer(
            opted_stu.id,
            interview_type="HR",
            transcript="UniqueHRAnswer teamwork story with CSS3.",
            with_metrics=True,
        )
        _, a_beh, _ = _add_completed_answer(
            opted_stu.id,
            interview_type="behavioral",
            transcript="UniqueBehavioralAnswer STAR example.",
            with_metrics=True,
        )
        # Non-opted student answer + follow-up MUST NOT appear anywhere
        _add_completed_answer(
            non_opted_stu.id,
            interview_type="technical",
            transcript="NON_OPTED_SECRET_TRANSCRIPT_DO_NOT_EXPORT",
            followup_question="NON_OPTED_FOLLOWUP_DO_NOT_EXPORT?",
        )
        opted_code = f"S{opted_stu.id:03d}"

    _login(client, "admin_exp@test.com")
    res_fac = client.get("/admin/export/faculty?sample_size=20&seed=42")
    assert res_fac.status_code == 200
    csv_fac = res_fac.data.decode("utf-8-sig")

    # Privacy checks: non-opted student, names, emails, metrics, AI scores absent
    assert "NON_OPTED_SECRET_TRANSCRIPT_DO_NOT_EXPORT" not in csv_fac
    assert "Opted Confidential Name" not in csv_fac
    assert "opted_secret@college.edu" not in csv_fac
    assert "me@test.com" not in csv_fac
    assert "9876543210" not in csv_fac
    assert "23BCA209" not in csv_fac
    assert "[REDACTED_EMAIL]" in csv_fac
    assert "[REDACTED_PHONE]" in csv_fac
    assert "[REDACTED_ID]" in csv_fac
    assert "83.0" not in csv_fac  # camera eye_contact_pct must never leak
    assert "142.0" not in csv_fac  # voice wpm must never leak
    assert opted_code in csv_fac

    rows_fac = list(csv.DictReader(io.StringIO(csv_fac)))
    assert len(rows_fac) == 3
    by_type = {r["interview_type"].lower(): r for r in rows_fac}
    # technical_accuracy is blank on Technical and 'N/A' on HR & Behavioral
    assert by_type["technical"]["faculty_technical_accuracy"] == ""
    assert by_type["technical"]["faculty_relevance"] == ""
    assert by_type["hr"]["faculty_technical_accuracy"] == FACULTY_NA_MARKER
    assert by_type["behavioral"]["faculty_technical_accuracy"] == FACULTY_NA_MARKER
    assert by_type["hr"]["faculty_relevance"] == ""

    # Check Follow-up blind export
    res_fu = client.get("/admin/export/followups?sample_size=20&seed=42")
    assert res_fu.status_code == 200
    csv_fu = res_fu.data.decode("utf-8-sig")
    assert "NON_OPTED_FOLLOWUP_DO_NOT_EXPORT" not in csv_fu
    assert "How does B-tree splitting affect write latency?" in csv_fu
    assert "[REDACTED_EMAIL]" in csv_fu  # parent excerpt is also redacted
    rows_fu = list(csv.DictReader(io.StringIO(csv_fu)))
    assert len(rows_fu) == 1
    assert rows_fu[0]["student_code"] == opted_code
    assert rows_fu[0]["relevance_rating_1_to_5"] == ""


def test_balanced_reproducible_sampling_and_account_deletion_removes_from_exports(client, app):
    with app.app_context():
        s1 = _create_user("Sample S1", "samp1@test.com", consented=True, research_opt_in=True)
        s2 = _create_user("Sample S2", "samp2@test.com", consented=True, research_opt_in=True)

        for idx in range(4):
            _add_completed_answer(s1.id, interview_type="technical", transcript=f"Tech ans {idx}", followup_question=f"Tech FU {idx}?")
            _add_completed_answer(s1.id, interview_type="HR", transcript=f"HR ans {idx}")
            _add_completed_answer(s2.id, interview_type="behavioral", transcript=f"Beh ans {idx}")

        # Balanced sample of size 6 with fixed seed=42 picks 2 from each type deterministically
        hdr1, r1 = generate_faculty_export_rows(sample_size=6, seed=42, balanced=True)
        hdr2, r2 = generate_faculty_export_rows(sample_size=6, seed=42, balanced=True)
        assert r1 == r2
        assert len(r1) == 6
        type_idx = hdr1.index("interview_type")
        counts = {}
        for row in r1:
            t = row[type_idx].lower()
            counts[t] = counts.get(t, 0) + 1
        assert counts == {"technical": 2, "hr": 2, "behavioral": 2}
        s1_code = f"S{s1.id:03d}"
        s2_code = f"S{s2.id:03d}"

    # Now Student S1 deletes their own account -> must immediately vanish from future exports
    _login(client, "samp1@test.com")
    tok = _extract_csrf(client.get("/dashboard/"))
    del_res = client.post("/delete-account", data={"csrf_token": tok, "confirmation": "DELETE"})
    assert del_res.status_code == 200

    with app.app_context():
        _, fac_after = generate_faculty_export_rows(sample_size=50, seed=42, balanced=True)
        _, fu_after = generate_followup_export_rows(sample_size=50, seed=42, balanced=True)
        assert all(row[1] == s2_code and row[1] != s1_code for row in fac_after)
        assert len(fac_after) == 4
        assert fu_after == []  # only s1 had followups


# ---------------------------------------------------------------------------
# Part C: compare_scores.py Analysis Script (1 vs 3 Raters, Invalid Cells, Follow-ups, Modes)
# ---------------------------------------------------------------------------

def test_compare_scores_one_vs_three_raters_missing_invalid_cells_and_outputs(app, tmp_path):
    results_csv = tmp_path / "results.csv"
    fac1_csv = tmp_path / "faculty1.csv"
    fac2_csv = tmp_path / "faculty2.csv"
    fac3_csv = tmp_path / "faculty3.csv"
    fu_csv = tmp_path / "followups.csv"
    out_dir = tmp_path / "results_out"

    # Synthetic AI results: 4 Technical + 1 HR row
    # Notice HR row has technical_accuracy=9 in results CSV, which MUST be ignored for HR!
    results_rows = [
        ["answer_id", "interview_type", "relevance", "clarity", "completeness", "technical_accuracy", "communication"],
        ["1", "technical", 2, 4, 5, 2, 4],
        ["2", "technical", 4, 5, 6, 4, 6],
        ["3", "technical", 6, 6, 7, 6, 8],
        ["4", "technical", 8, 8, 9, 8, 8],
        ["5", "HR", 10, 9, 8, 9, 10],
    ]
    with open(results_csv, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(results_rows)

    # Faculty 1: exact linear relationship on relevance (AI=2,4,6,8,10 vs Fac1=3,5,7,9,9),
    # plus invalid/out-of-range cells ("bad", "15", "0") and "N/A" on HR technical_accuracy
    fac1_rows = [
        ["answer_id", "interview_type", "faculty_relevance", "faculty_clarity", "faculty_completeness", "faculty_technical_accuracy", "faculty_communication"],
        ["1", "technical", 3, 4, 5, 2, 4],
        ["2", "technical", 5, "bad", 6, 4, 6],  # 1 invalid cell
        ["3", "technical", 7, 6, 7, "15", 8],   # 1 out-of-range cell (>10)
        ["4", "technical", 9, 8, "", "0", 8],   # 1 blank + 1 out-of-range cell (<1)
        ["5", "HR", 9, 9, 8, "N/A", 10],
    ]
    fac2_rows = [
        ["answer_id", "interview_type", "faculty_relevance", "faculty_clarity", "faculty_completeness", "faculty_technical_accuracy", "faculty_communication"],
        ["1", "technical", 3, 4, 4, 3, 4],
        ["2", "technical", 5, 5, 6, 5, 6],
        ["3", "technical", 7, 7, 7, 7, 8],
        ["4", "technical", 9, 8, 8, 8, 8],
        ["5", "HR", 9, 8, 9, "N/A", 9],
    ]
    fac3_rows = [
        ["answer_id", "interview_type", "faculty_relevance", "faculty_clarity", "faculty_completeness", "faculty_technical_accuracy", "faculty_communication"],
        ["1", "technical", 3, 5, 5, 2, 5],
        ["2", "technical", 5, 6, 6, 4, 5],
        ["3", "technical", 7, 6, 8, 6, 7],
        ["4", "technical", 9, 9, 9, 8, 9],
        ["5", "HR", 9, 9, 8, "N/A", 10],
    ]
    for path, rows in ((fac1_csv, fac1_rows), (fac2_csv, fac2_rows), (fac3_csv, fac3_rows)):
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(rows)

    # Synthetic follow-up relevance ratings: valid = [4, 5, 2, 4], invalid = ["9", "bad"], 1 blank
    fu_rows = [
        ["followup_id", "relevance_rating_1_to_5"],
        ["10", "4"],
        ["11", "5"],
        ["12", "2"],
        ["13", "4"],
        ["14", "9"],     # invalid out of 1-5
        ["15", "bad"],   # invalid text
        ["16", ""],      # unrated blank
    ]
    with open(fu_csv, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(fu_rows)

    ai_data = read_results_csv(str(results_csv))
    # 1 rater check
    f1_scores, f1_invalid = read_faculty_csv(str(fac1_csv))
    assert f1_invalid == 3  # "bad", "15", "0"
    one_rater = analyze_faculty_agreement(ai_data, [{"scores": f1_scores, "invalid_cells": f1_invalid, "path": str(fac1_csv)}])
    by_metric_1 = {r["metric"]: r for r in one_rater["rows"]}
    # Relevance: AI=[2,4,6,8,10], Fac1=[3,5,7,9,9] -> MAD = (1+1+1+1+1)/5 = 1.0, within 1 pt = 100%
    assert by_metric_1["relevance"]["n"] == 5
    assert math.isclose(by_metric_1["relevance"]["ai_vs_fac_mad"], 1.0, rel_tol=1e-6)
    assert math.isclose(by_metric_1["relevance"]["ai_vs_fac_within_1pt_pct"], 100.0, rel_tol=1e-6)
    # Technical accuracy skips HR row and skipped invalid rows (3 and 4) -> N = 2 (answers 1 & 2 exact match -> MAD=0)
    assert by_metric_1["technical_accuracy"]["n"] == 2
    assert math.isclose(by_metric_1["technical_accuracy"]["ai_vs_fac_mad"], 0.0, rel_tol=1e-6)
    assert by_metric_1["relevance"]["inter_fac_r"] is None  # only 1 rater

    # Seed Adaptive + Fixed DB sessions to verify get_adaptive_vs_fixed_comparison dimension averages
    with app.app_context():
        s_ad = _create_user("Mode Ad", "mode_ad@test.com")
        s_fx = _create_user("Mode Fx", "mode_fx@test.com")
        _add_completed_answer(s_ad.id, interview_type="technical", mode="adaptive", ai_scores={"relevance": 8, "clarity": 8, "completeness": 8, "technical_accuracy": 8, "communication": 8})
        _add_completed_answer(s_fx.id, interview_type="HR", mode="fixed", ai_scores={"relevance": 6, "clarity": 6, "completeness": 6, "technical_accuracy": 2, "communication": 6})
        mode_cmp = get_adaptive_vs_fixed_comparison()
        assert mode_cmp["modes"]["adaptive"]["total_sessions"] == 1
        assert mode_cmp["modes"]["adaptive"]["dimension_averages"]["technical_accuracy"] == 8.0
        assert mode_cmp["modes"]["fixed"]["dimension_averages"]["technical_accuracy"] is None  # HR excluded
        assert mode_cmp["modes"]["fixed"]["dimension_averages"]["relevance"] == 6.0

    # 3 raters + follow-ups + full file outputs
    exit_code = compare(
        str(results_csv),
        [str(fac1_csv), str(fac2_csv), str(fac3_csv)],
        followup_files=[str(fu_csv)],
        out_dir=str(out_dir),
        include_db=False,
        mode_summary=mode_cmp["modes"],
    )
    assert exit_code == 0

    # Enforce rejecting > MAX_FACULTY_SHEETS (10) faculty sheets cleanly
    assert compare(str(results_csv), [str(fac1_csv)] * 11) == 1

    # Verify follow-up math directly: ratings=[4,5,2,4], mean=3.75, skipped=2
    fu_sum = summarize_followup_sheets([str(fu_csv)])
    assert fu_sum["n_ratings"] == 4
    assert fu_sum["skipped_invalid"] == 2
    assert math.isclose(fu_sum["mean_rating"], 3.75, rel_tol=1e-6)
    assert fu_sum["distribution"][4]["count"] == 2
    assert math.isclose(fu_sum["distribution"][4]["pct"], 50.0, rel_tol=1e-6)

    # Verify Markdown & CSV outputs exist and contain required notes & metrics
    md_path = out_dir / "study_results.md"
    assert md_path.is_file()
    md_text = md_path.read_text(encoding="utf-8")
    assert "Sample Sizes at a Glance" in md_text
    assert "How to Read This Report" in md_text
    assert "Overall (Active Mean)" in md_text
    assert "No statistical significance" in md_text
    assert "3.75" in md_text

    assert (out_dir / "dimension_agreement.csv").is_file()
    assert (out_dir / "followup_relevance_summary.csv").is_file()
    assert (out_dir / "adaptive_vs_fixed_summary.csv").is_file()
