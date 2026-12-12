import logging
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from app.extensions import db
from app.models import (
    Answer,
    AnswerMetrics,
    ConsentRecord,
    CURRENT_POLICY_VERSION,
    InterviewSession,
    Question,
    Score,
    SessionComparison,
    User,
    utc_now,
)
from app.services.comparison_service import (
    build_comparison_facts,
    generate_session_comparison,
    render_template_comparison,
    validate_narration_output,
)
from app.services.evaluation_service import evaluate_and_save_session
from app.services.speech_analysis import UNANSWERED_TRANSCRIPT


def _create_student(name, email):
    user = User(name=name, email=email, role="student")
    user.set_password("Password123")
    db.session.add(user)
    db.session.flush()
    db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
    db.session.commit()
    return user


def _login_client(client, email):
    res = client.get("/auth/login")
    html = res.get_data(as_text=True)
    match = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', html)
    assert match is not None
    client.post(
        "/auth/login",
        data={
            "csrf_token": match.group(1),
            "email": email,
            "password": "Password123",
        },
    )


def _create_question(q_type="technical", text="Explain indexing in SQL databases."):
    q = Question(
        text=text,
        type=q_type,
        difficulty="medium",
        dimension_tag="relevance",
        source="bank",
        ideal_points="Explain core concept clearly.",
    )
    db.session.add(q)
    db.session.commit()
    return q


def _create_scored_session(
    user_id,
    interview_type="Technical",
    ended_offset_days=0,
    overall_score=7.0,
    answer_specs=None,
):
    """
    Helper to create a finished scored session with answers, scores, and optional AnswerMetrics.
    answer_specs: list of dicts with keys:
      transcript, input_method, wpm, filler_count,
      relevance, clarity, completeness, technical_accuracy, communication,
      audio_used, speaking_time_ratio, longest_pause_sec,
      camera_used, eye_contact_pct, head_steadiness, face_visible_pct, smile_pct
    """
    base_time = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc) + timedelta(days=ended_offset_days)
    sess = InterviewSession(
        user_id=user_id,
        interview_type=interview_type,
        mode="fixed",
        started_at=base_time - timedelta(minutes=10),
        ended_at=base_time,
        overall_score=overall_score,
    )
    db.session.add(sess)
    db.session.flush()

    q_ids = []
    for idx, spec in enumerate(answer_specs or []):
        q = _create_question(
            q_type=interview_type.lower() if interview_type.lower() != "hr" else "HR",
            text=f"{interview_type} Question {ended_offset_days}-{idx}-{sess.id}",
        )
        q_ids.append(q.id)

        transcript = spec.get("transcript", "Structured answer explaining core concepts clearly with concrete examples.")
        ans = Answer(
            session_id=sess.id,
            question_id=q.id,
            transcript=transcript,
            input_method=spec.get("input_method", "voice"),
            words_per_minute=spec.get("wpm", 120.0),
            filler_count=spec.get("filler_count", 1),
            long_pause_count=spec.get("long_pause_count", 0),
        )
        db.session.add(ans)
        db.session.flush()

        sc = Score(
            answer_id=ans.id,
            relevance=spec.get("relevance", 7),
            clarity=spec.get("clarity", 7),
            completeness=spec.get("completeness", 7),
            technical_accuracy=spec.get("technical_accuracy", 7),
            communication=spec.get("communication", 7),
            explanation="Solid structured answer.",
            improvement_tip="Add one more concrete example.",
        )
        db.session.add(sc)

        if spec.get("include_metrics", False):
            metrics = AnswerMetrics(
                answer_id=ans.id,
                audio_used=bool(spec.get("audio_used", False)),
                avg_volume=spec.get("avg_volume", 0.35 if spec.get("audio_used") else None),
                volume_variation=spec.get("volume_variation", 0.12 if spec.get("audio_used") else None),
                longest_pause_sec=spec.get("longest_pause_sec"),
                speaking_time_ratio=spec.get("speaking_time_ratio"),
                camera_used=bool(spec.get("camera_used", False)),
                face_visible_pct=spec.get("face_visible_pct"),
                eye_contact_pct=spec.get("eye_contact_pct"),
                head_steadiness=spec.get("head_steadiness"),
                smile_pct=spec.get("smile_pct"),
            )
            db.session.add(metrics)

    sess.set_question_ids(q_ids)
    db.session.commit()
    return sess


def test_facts_hr_and_behavioral_exclude_technical_accuracy_while_technical_includes_it(app):
    with app.app_context():
        student = _create_student("Dim Tester", "dims@test.com")

        # HR: 4 dimensions (no technical_accuracy)
        hr1 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=6.0,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "technical_accuracy": 1, "communication": 6}],
        )
        hr2 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=2,
            overall_score=7.5,
            answer_specs=[{"relevance": 8, "clarity": 7, "completeness": 8, "technical_accuracy": 10, "communication": 7}],
        )
        hr_facts = build_comparison_facts(hr2, app_config=app.config)
        assert hr_facts["eligible"] is True
        assert hr_facts["interview_type"] == "HR"
        assert hr_facts["previous_session_id"] == hr1.id
        assert [d["name"] for d in hr_facts["dimensions"]] == [
            "relevance",
            "clarity",
            "completeness",
            "communication",
        ]

        # Behavioral: 4 dimensions (no technical_accuracy)
        b1 = _create_scored_session(
            student.id,
            interview_type="Behavioral",
            ended_offset_days=3,
            overall_score=6.2,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "technical_accuracy": 2, "communication": 7}],
        )
        b2 = _create_scored_session(
            student.id,
            interview_type="Behavioral",
            ended_offset_days=4,
            overall_score=7.0,
            answer_specs=[{"relevance": 7, "clarity": 7, "completeness": 7, "technical_accuracy": 9, "communication": 7}],
        )
        b_facts = build_comparison_facts(b2, app_config=app.config)
        assert b_facts["eligible"] is True
        assert b_facts["interview_type"] == "Behavioral"
        assert b_facts["previous_session_id"] == b1.id
        assert [d["name"] for d in b_facts["dimensions"]] == [
            "relevance",
            "clarity",
            "completeness",
            "communication",
        ]

        # Technical: all 5 dimensions
        t1 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=5,
            overall_score=6.0,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "technical_accuracy": 5, "communication": 7}],
        )
        t2 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=6,
            overall_score=8.0,
            answer_specs=[{"relevance": 8, "clarity": 8, "completeness": 8, "technical_accuracy": 9, "communication": 7}],
        )
        t_facts = build_comparison_facts(t2, app_config=app.config)
        assert t_facts["eligible"] is True
        assert t_facts["previous_session_id"] == t1.id
        assert [d["name"] for d in t_facts["dimensions"]] == [
            "relevance",
            "clarity",
            "completeness",
            "technical_accuracy",
            "communication",
        ]
        assert t_facts["biggest_improvement"]["name"] == "technical_accuracy"


def test_first_interview_and_different_type_ignored(app):
    with app.app_context():
        student = _create_student("First Interviewer", "first@test.com")
        hr_sess = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=7.2,
            answer_specs=[{"relevance": 7, "clarity": 7, "completeness": 7, "communication": 8}],
        )
        facts_hr = build_comparison_facts(hr_sess, app_config=app.config)
        assert facts_hr["eligible"] is False
        assert facts_hr["reason"] == "no_previous_session"
        assert facts_hr["message"] == "Complete another HR interview to see how you are progressing."

        # Now finish a Technical session: HR session must NOT be matched as previous
        tech_sess = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=2,
            overall_score=7.8,
            answer_specs=[{"relevance": 8, "clarity": 8, "completeness": 8, "technical_accuracy": 8, "communication": 7}],
        )
        facts_tech = build_comparison_facts(tech_sess, app_config=app.config)
        assert facts_tech["eligible"] is False
        assert facts_tech["message"] == "Complete another Technical interview to see how you are progressing."


def test_privacy_isolation_across_students_same_interview_type(client, app):
    with app.app_context():
        student_a = _create_student("Student A", "student_a_comp@test.com")
        student_b = _create_student("Student B", "student_b_comp@test.com")

        # Student B completes a same-type (Technical) session BEFORE Student A's first Technical session
        sess_b1 = _create_scored_session(
            student_b.id,
            interview_type="Technical",
            ended_offset_days=1,
            overall_score=9.8,
            answer_specs=[{"relevance": 10, "clarity": 10, "completeness": 10, "technical_accuracy": 9, "communication": 10}],
        )
        sess_a1 = _create_scored_session(
            student_a.id,
            interview_type="Technical",
            ended_offset_days=2,
            overall_score=6.4,
            answer_specs=[{"relevance": 6, "clarity": 7, "completeness": 6, "technical_accuracy": 6, "communication": 7}],
        )

        # Student A's lookup must NOT pull Student B's earlier same-type session
        facts_a1_auto = build_comparison_facts(sess_a1, app_config=app.config)
        assert facts_a1_auto["eligible"] is False
        assert facts_a1_auto["reason"] == "no_previous_session"
        assert build_comparison_facts(sess_a1, previous_session=sess_b1, app_config=app.config)["eligible"] is False
        assert generate_session_comparison(sess_a1, app_config=app.config) is None

        # Student B then finishes a second Technical session (score 9.2), followed by Student A's second (score 7.6)
        sess_b2 = _create_scored_session(
            student_b.id,
            interview_type="Technical",
            ended_offset_days=3,
            overall_score=9.2,
            answer_specs=[{"relevance": 9, "clarity": 9, "completeness": 9, "technical_accuracy": 9, "communication": 10}],
        )
        sess_a2 = _create_scored_session(
            student_a.id,
            interview_type="Technical",
            ended_offset_days=4,
            overall_score=7.6,
            answer_specs=[{"relevance": 8, "clarity": 8, "completeness": 7, "technical_accuracy": 8, "communication": 7}],
        )

        # Each student's second session matches ONLY their own previous session
        facts_a2 = build_comparison_facts(sess_a2, app_config=app.config)
        assert facts_a2["eligible"] is True
        assert facts_a2["previous_session_id"] == sess_a1.id

        facts_b2 = build_comparison_facts(sess_b2, app_config=app.config)
        assert facts_b2["eligible"] is True
        assert facts_b2["previous_session_id"] == sess_b1.id

        sess_a1_id = sess_a1.id
        sess_a2_id = sess_a2.id

    # Verify Student A's report pages never use or reveal Student B's scores/sessions
    _login_client(client, "student_a_comp@test.com")
    res_a1 = client.get(f"/interview/report/{sess_a1_id}")
    assert res_a1.status_code == 200
    card_a1 = res_a1.get_data(as_text=True).split('id="session-comparison-card"', 1)[1].split("Progress Since Your Last Interview", 1)[0]
    assert "Complete another Technical interview to see how you are progressing." in card_a1
    assert "9.8" not in card_a1

    res_a2 = client.get(f"/interview/report/{sess_a2_id}")
    assert res_a2.status_code == 200
    card_a2 = res_a2.get_data(as_text=True).split('id="session-comparison-card"', 1)[1].split("Progress Since Your Last Interview", 1)[0]
    assert "6.4 to 7.6" in card_a2
    assert "9.8" not in card_a2
    assert "9.2" not in card_a2


def test_unanswered_sessions_are_skipped_cleanly(app):
    with app.app_context():
        student = _create_student("Unanswered Skipper", "unanswered@test.com")

        valid_prev = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=6.5,
            answer_specs=[{"relevance": 6, "clarity": 7, "completeness": 6, "communication": 7}],
        )
        all_unanswered = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=2,
            overall_score=1.0,
            answer_specs=[
                {
                    "transcript": UNANSWERED_TRANSCRIPT,
                    "input_method": "voice",
                    "wpm": None,
                    "filler_count": 0,
                    "relevance": 1,
                    "clarity": 1,
                    "completeness": 1,
                    "communication": 1,
                }
            ],
        )
        valid_curr = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=3,
            overall_score=7.5,
            answer_specs=[{"relevance": 8, "clarity": 7, "completeness": 8, "communication": 7}],
        )

        # All-unanswered session itself is ineligible
        assert build_comparison_facts(all_unanswered, app_config=app.config)["eligible"] is False
        # Subsequent valid session skips the all-unanswered session and compares against valid_prev
        facts = build_comparison_facts(valid_curr, app_config=app.config)
        assert facts["eligible"] is True
        assert facts["previous_session_id"] == valid_prev.id


def test_missing_camera_in_one_session_excludes_camera_but_keeps_voice_and_scores(app):
    with app.app_context():
        student = _create_student("Mic Only Student", "miconly@test.com")

        s1 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=1,
            overall_score=6.4,
            answer_specs=[
                {
                    "wpm": 110.0,
                    "filler_count": 3,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.65,
                    "longest_pause_sec": 3.4,
                    "camera_used": True,
                    "face_visible_pct": 95.0,
                    "eye_contact_pct": 74.0,
                    "head_steadiness": 88.0,
                }
            ],
        )
        s2 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=2,
            overall_score=7.6,
            answer_specs=[
                {
                    "wpm": 128.0,
                    "filler_count": 1,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.78,
                    "longest_pause_sec": 1.6,
                    "camera_used": False,
                    "eye_contact_pct": None,
                    "head_steadiness": None,
                }
            ],
        )

        facts = build_comparison_facts(s2, previous_session=s1, app_config=app.config)
        assert facts["eligible"] is True
        assert facts["has_voice_delivery"] is True
        assert facts["has_camera_delivery"] is False
        assert "eye_contact_pct" not in facts["delivery"]
        assert "head_steadiness" not in facts["delivery"]
        assert "wpm" in facts["delivery"]
        assert facts["delivery"]["wpm"]["previous"] == "110"
        assert facts["delivery"]["wpm"]["current"] == "128"

        summary = render_template_comparison(facts)
        assert "eye contact" not in summary.lower()
        assert "head steadiness" not in summary.lower()
        assert "words per minute" in summary.lower()


def test_fair_per_answer_averages_and_noise_threshold_wording(app):
    with app.app_context():
        student = _create_student("Fair Avg Student", "fairavg@test.com")

        # Previous session: 1 real answer with 4 fillers, 3.0s pause, score 7.0
        s1 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=7.0,
            answer_specs=[
                {
                    "wpm": 122.0,
                    "filler_count": 4,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "communication": 7,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.70,
                    "longest_pause_sec": 3.0,
                }
            ],
        )
        # Current session: 4 real answers + 1 unanswered.
        # Real answers have 1 filler each (total 4 fillers, same raw total as s1,
        # but per-answer average is 1 vs 4 -> fair comparison!).
        # Overall score delta is +0.2 (< 0.5 noise threshold) -> "about the same".
        s2 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=2,
            overall_score=7.2,
            answer_specs=[
                {
                    "wpm": 124.0,
                    "filler_count": 1,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "communication": 7,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.72,
                    "longest_pause_sec": 1.2,
                },
                {
                    "wpm": 124.0,
                    "filler_count": 1,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "communication": 7,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.72,
                    "longest_pause_sec": 1.4,
                },
                {
                    "wpm": 124.0,
                    "filler_count": 1,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "communication": 7,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.72,
                    "longest_pause_sec": 1.4,
                },
                {
                    "wpm": 124.0,
                    "filler_count": 1,
                    "relevance": 7,
                    "clarity": 7,
                    "completeness": 7,
                    "communication": 7,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.72,
                    "longest_pause_sec": 1.6,
                },
                {
                    "transcript": UNANSWERED_TRANSCRIPT,
                    "wpm": None,
                    "filler_count": 0,
                    "relevance": 1,
                    "clarity": 1,
                    "completeness": 1,
                    "communication": 1,
                    "include_metrics": True,
                    "audio_used": True,
                    "speaking_time_ratio": 0.0,
                    "longest_pause_sec": 9.9,
                },
            ],
        )

        facts = build_comparison_facts(s2, previous_session=s1, app_config=app.config)
        assert facts["previous_answered_count"] == "1"
        assert facts["current_answered_count"] == "4"
        assert facts["overall_score"]["status"] == "about the same"
        assert facts["delivery"]["avg_fillers_per_answer"]["previous"] == "4"
        assert facts["delivery"]["avg_fillers_per_answer"]["current"] == "1"
        assert facts["delivery"]["avg_fillers_per_answer"]["status"] == "declined"
        # Average longest pause of the 4 real answers is (1.2 + 1.4 + 1.4 + 1.6)/4 = 1.4 (unanswered 9.9 excluded)
        assert facts["delivery"]["longest_pause_sec"]["current"] == "1.4"

        summary = render_template_comparison(facts)
        assert "about the same" in summary.lower()
        assert "1 vs 4 answered questions" in summary

        # Verify template wording explicitly frames fillers & pauses per answered question / average
        fillers_facts = dict(facts)
        fillers_facts["delivery"] = {"avg_fillers_per_answer": facts["delivery"]["avg_fillers_per_answer"]}
        fillers_summary = render_template_comparison(fillers_facts)
        assert "average filler words per answered question moved from 4 to 1." in fillers_summary.lower()

        pause_facts = dict(facts)
        pause_facts["delivery"] = {"longest_pause_sec": facts["delivery"]["longest_pause_sec"]}
        pause_summary = render_template_comparison(pause_facts)
        assert "average longest pause went from 3.0s to 1.4s." in pause_summary.lower()


def test_narration_validation_rejects_bad_outputs_and_accepts_grounded_output(app):
    with app.app_context():
        student = _create_student("Validator Student", "validator@test.com")
        s1 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=1,
            overall_score=6.0,
            answer_specs=[
                {
                    "wpm": 115.0,
                    "filler_count": 3,
                    "relevance": 6,
                    "clarity": 6,
                    "completeness": 6,
                    "technical_accuracy": 5,
                    "communication": 7,
                }
            ],
        )
        s2 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=2,
            overall_score=7.5,
            answer_specs=[
                {
                    "wpm": 130.0,
                    "filler_count": 1,
                    "relevance": 8,
                    "clarity": 7,
                    "completeness": 8,
                    "technical_accuracy": 8,
                    "communication": 7,
                }
            ],
        )
        facts = build_comparison_facts(s2, previous_session=s1, app_config=app.config)
        assert facts["has_camera_delivery"] is False
        assert facts["has_voice_delivery"] is True

        # Pre-formatted display strings: 1 decimal for scores, whole integers for counts & WPM
        assert re.match(r"^\d+\.\d$", facts["overall_score"]["previous"])
        assert re.match(r"^\d+\.\d$", facts["overall_score"]["current"])
        for d in facts["dimensions"]:
            assert re.match(r"^\d+\.\d$", d["previous"])
            assert re.match(r"^\d+\.\d$", d["current"])
        assert re.match(r"^\d+$", facts["previous_answered_count"])
        assert re.match(r"^\d+$", facts["current_answered_count"])
        assert re.match(r"^\d+$", facts["delivery"]["wpm"]["current"])
        assert re.match(r"^\d+$", facts["delivery"]["avg_fillers_per_answer"]["current"])

        # Every number emitted by the deterministic template is inside allowed_numbers
        tmpl_text = render_template_comparison(facts)
        tmpl_nums = set(re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", tmpl_text))
        assert tmpl_nums <= set(facts["allowed_numbers"])

        # Rounding/formatting mismatch variant is rejected
        bad_round = {
            "summary": "Your Technical interview score rose from 6.0 to 7.50 out of 10 across one question."
        }
        assert validate_narration_output(bad_round, facts, app.config)[2] == "invented_number:7.50"

        # 1. Missing / non-dict / non-string / empty
        assert validate_narration_output(None, facts, app.config)[0] is False
        assert validate_narration_output({}, facts, app.config)[2] == "missing_summary_key"
        assert validate_narration_output({"summary": 123}, facts, app.config)[2] == "non_string_summary"
        assert validate_narration_output({"summary": "   "}, facts, app.config)[2] == "empty_summary"

        # 2. Word count bounds
        assert validate_narration_output({"summary": "Too short summary."}, facts, app.config)[2] == "word_count_out_of_range"
        long_text = " ".join(["word"] * 120)
        assert validate_narration_output({"summary": long_text}, facts, app.config)[2] == "word_count_out_of_range"

        # 3. Invented number rejected
        bad_num = {
            "summary": "Your Technical interview score rose from 6.0 to 9.9 out of 10 with great progress across dimensions."
        }
        ok, _, reason = validate_narration_output(bad_num, facts, app.config)
        assert ok is False
        assert reason == "invented_number:9.9"

        # 4. Unbacked camera claim rejected when camera absent
        bad_cam = {
            "summary": "Your overall score rose from 6.0 to 7.5 out of 10 and your eye contact improved steadily."
        }
        assert validate_narration_output(bad_cam, facts, app.config)[2] == "unbacked_camera_claim"

        # 5. Disallowed role/instruction marker rejected
        bad_prompt = {
            "summary": "As an AI, your overall score rose from 6.0 to 7.5 out of 10 in Technical."
        }
        assert validate_narration_output(bad_prompt, facts, app.config)[2] == "disallowed_instruction_or_role_text"

        # 6. Unbacked voice claim rejected when no voice delivery exists
        typed_facts = dict(facts)
        typed_facts["has_voice_delivery"] = False
        bad_voice = {
            "summary": "Your overall score rose from 6.0 to 7.5 out of 10 and your words per minute jumped cleanly."
        }
        assert validate_narration_output(bad_voice, typed_facts, app.config)[2] == "unbacked_voice_claim"

        # 7. Valid grounded summary passes
        valid_out = {
            "summary": (
                f"Compared with your Technical session on {facts['previous_session_date']}, "
                "your overall score rose from 6.0 to 7.5 out of 10. "
                "Technical accuracy showed the biggest gain from 5.0 to 8.0, while communication stayed about the same at 7.0."
            )
        }
        ok, cleaned, reason = validate_narration_output(valid_out, facts, app.config)
        assert ok is True
        assert reason == "ok"
        assert "7.5" in cleaned


def test_narration_enabled_success_logs_timing_and_preserves_scores(app, caplog):
    with app.app_context():
        app.config["COMPARISON_NARRATION_ENABLED"] = True
        student = _create_student("LLM Student", "llm@test.com")
        s1 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=6.0,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "communication": 6}],
        )
        s2 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=2,
            overall_score=7.5,
            answer_specs=[{"relevance": 8, "clarity": 7, "completeness": 8, "communication": 7}],
        )
        facts = build_comparison_facts(s2, previous_session=s1, app_config=app.config)

        mock_avail = MagicMock(return_value={"available": True})
        mock_gen = MagicMock(
            return_value={
                "success": True,
                "data": {
                    "summary": (
                        f"Compared with your HR session on {facts['previous_session_date']}, "
                        "your overall score rose from 6.0 to 7.5 out of 10 with stronger relevance from 6.0 to 8.0."
                    )
                },
            }
        )

        with caplog.at_level(logging.INFO, logger="app.services.comparison_service"):
            comp = generate_session_comparison(
                s2,
                allow_narration=True,
                app_config=app.config,
                availability_fn=mock_avail,
                generate_fn=mock_gen,
            )

        assert comp is not None
        assert comp.source == "local_model"
        assert comp.previous_session_id == s1.id
        assert "7.5" in comp.summary_text
        mock_avail.assert_called_once()
        mock_gen.assert_called_once()
        assert any("Comparison narration step took" in rec.message for rec in caplog.records)
        # Overall score untouched
        assert db.session.get(InterviewSession, s2.id).overall_score == 7.5


def test_narration_falls_back_to_template_when_ollama_down_or_throws(app):
    with app.app_context():
        app.config["COMPARISON_NARRATION_ENABLED"] = True
        student = _create_student("Fallback Student", "fallback@test.com")
        s1 = _create_scored_session(
            student.id,
            interview_type="Behavioral",
            ended_offset_days=1,
            overall_score=6.0,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "communication": 6}],
        )
        s2 = _create_scored_session(
            student.id,
            interview_type="Behavioral",
            ended_offset_days=2,
            overall_score=7.2,
            answer_specs=[{"relevance": 7, "clarity": 7, "completeness": 7, "communication": 8}],
        )
        s3 = _create_scored_session(
            student.id,
            interview_type="Behavioral",
            ended_offset_days=3,
            overall_score=8.0,
            answer_specs=[{"relevance": 8, "clarity": 8, "completeness": 8, "communication": 8}],
        )

        # Case 1: Ollama unavailable
        comp_down = generate_session_comparison(
            s2,
            allow_narration=True,
            app_config=app.config,
            availability_fn=lambda **kwargs: {"available": False},
            generate_fn=MagicMock(),
        )
        assert comp_down is not None
        assert comp_down.source == "template"
        assert "6.0 to 7.2" in comp_down.summary_text

        # Case 2: LLM raises exception
        def _boom(**kwargs):
            raise RuntimeError("Ollama timed out")

        comp_err = generate_session_comparison(
            s3,
            allow_narration=True,
            app_config=app.config,
            availability_fn=lambda **kwargs: {"available": True},
            generate_fn=_boom,
        )
        assert comp_err is not None
        assert comp_err.source == "template"
        assert "7.2 to 8.0" in comp_err.summary_text


def test_idempotency_historical_report_template_only_and_post_commit_wiring(client, app, caplog):
    with app.app_context():
        app.config["COMPARISON_NARRATION_ENABLED"] = True
        student = _create_student("History Student", "history@test.com")

        s1 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=1,
            overall_score=6.0,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "technical_accuracy": 6, "communication": 6}],
        )
        # Historical scored session with NO SessionComparison row yet
        s2_old = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=2,
            overall_score=7.4,
            answer_specs=[{"relevance": 7, "clarity": 8, "completeness": 7, "technical_accuracy": 8, "communication": 7}],
        )
        student_id = student.id
        s2_old_id = s2_old.id

    _login_client(client, "history@test.com")

    # Even with COMPARISON_NARRATION_ENABLED=True, viewing an old report must generate
    # ONLY the template version and NEVER invoke local_llm_service
    with patch("app.services.comparison_service.is_available") as mock_avail, patch(
        "app.services.comparison_service.generate_json"
    ) as mock_gen:
        res1 = client.get(f"/interview/report/{s2_old_id}")
        assert res1.status_code == 200
        html1 = res1.get_data(as_text=True)
        comparison_card_html = html1.split('id="session-comparison-card"', 1)[1].split("Progress Since Your Last Interview", 1)[0]
        assert "Compared with your last interview" in comparison_card_html
        assert "Written from your numbers by the app" in comparison_card_html
        assert "Scores come from different questions each time, so small changes may be noise." in comparison_card_html
        assert "#delivery-nonverbal-card" in comparison_card_html
        mock_avail.assert_not_called()
        mock_gen.assert_not_called()

        # Refreshing the report never regenerates or overwrites the row
        with app.app_context():
            first_row = SessionComparison.query.filter_by(session_id=s2_old_id).first()
            assert first_row is not None
            assert first_row.source == "template"
            first_created = first_row.created_at
            first_text = first_row.summary_text

        res2 = client.get(f"/interview/report/{s2_old_id}")
        assert res2.status_code == 200
        with app.app_context():
            second_row = SessionComparison.query.filter_by(session_id=s2_old_id).first()
            assert second_row.created_at == first_created
            assert second_row.summary_text == first_text

    # Also verify post-commit wiring in evaluate_and_save_session generates SessionComparison
    # and logs timing when COMPARISON_NARRATION_ENABLED=True
    with app.app_context():
        q = _create_question(q_type="technical", text="What is normalization?")
        s3 = InterviewSession(
            user_id=student_id,
            interview_type="Technical",
            mode="fixed",
            started_at=utc_now() - timedelta(minutes=8),
            ended_at=utc_now(),
        )
        db.session.add(s3)
        db.session.flush()
        s3.set_question_ids([q.id])
        ans = Answer(
            session_id=s3.id,
            question_id=q.id,
            transcript="Normalization organizes tables to reduce redundancy and dependency.",
            input_method="typed",
        )
        db.session.add(ans)
        db.session.commit()
        s3_id = s3.id
        # Ensure we use the formatted date of s2_old (same as comparison_service)
        from app.services.comparison_service import _format_local_date
        s2_date_str = _format_local_date(db.session.get(InterviewSession, s2_old_id).ended_at)

        batch_result = {
            "success": True,
            "data": [
                {
                    "answer_number": 1,
                    "relevance": 8,
                    "clarity": 8,
                    "completeness": 8,
                    "technical_accuracy": 8,
                    "communication": 8,
                    "explanation_relevance": "On topic.",
                    "explanation_clarity": "Clear explanation.",
                    "explanation_completeness": "Complete answer.",
                    "explanation_technical_accuracy": "Accurate database concepts.",
                    "explanation_communication": "Concise phrasing.",
                    "improvement_tip": "Mention 3NF.",
                }
            ],
        }
        app.config["COMPARISON_NARRATION_ENABLED"] = True
        mock_llm_out = {
            "success": True,
            "data": {
                "summary": (
                    f"Compared with your Technical session on {s2_date_str} across 1 vs 1 answered questions, "
                    "your overall score rose from 7.4 to 8.0 out of 10 with communication improving from 7.0 to 8.0."
                )
            },
        }
        with patch("app.services.evaluation_service.evaluate_batch_answers", return_value=batch_result), patch(
            "app.services.improvement_service.generate_improvement_plan", return_value=[]
        ), patch("app.services.comparison_service.is_available", return_value={"available": True}), patch(
            "app.services.comparison_service.generate_json", return_value=mock_llm_out
        ), caplog.at_level(logging.INFO, logger="app.services.comparison_service"):
            res = evaluate_and_save_session(s3, api_key="fake-test-key")
            assert res["success"] is True

        comp3 = SessionComparison.query.filter_by(session_id=s3_id).first()
        assert comp3 is not None
        assert comp3.source == "local_model"
        assert comp3.previous_session_id == s2_old_id
        assert db.session.get(InterviewSession, s3_id).overall_score == 8.0
        assert any("Comparison narration step took" in rec.message for rec in caplog.records)


def test_deleting_previous_session_nulls_fk_without_breaking_newer_report(client, app):
    with app.app_context():
        student = _create_student("Cascade Safe Student", "cascade_comp@test.com")
        s1 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=1,
            overall_score=6.2,
            answer_specs=[{"relevance": 6, "clarity": 6, "completeness": 6, "communication": 7}],
        )
        s2 = _create_scored_session(
            student.id,
            interview_type="HR",
            ended_offset_days=2,
            overall_score=7.6,
            answer_specs=[{"relevance": 8, "clarity": 7, "completeness": 8, "communication": 7}],
        )
        comp = generate_session_comparison(s2, allow_narration=False, app_config=app.config)
        assert comp is not None
        assert comp.previous_session_id == s1.id
        saved_summary = comp.summary_text

        # Simulate deleting the older referenced session
        SessionComparison.query.filter_by(previous_session_id=s1.id).update(
            {"previous_session_id": None}, synchronize_session=False
        )
        db.session.delete(db.session.get(InterviewSession, s1.id))
        db.session.commit()

        refreshed_comp = SessionComparison.query.filter_by(session_id=s2.id).first()
        assert refreshed_comp is not None
        assert refreshed_comp.previous_session_id is None
        assert refreshed_comp.summary_text == saved_summary
        s2_id = s2.id

    _login_client(client, "cascade_comp@test.com")
    res = client.get(f"/interview/report/{s2_id}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Compared with your last interview" in html
    assert saved_summary in html


def test_report_renders_first_interview_empty_state_message(client, app):
    with app.app_context():
        student = _create_student("First Report Student", "firstreport@test.com")
        s1 = _create_scored_session(
            student.id,
            interview_type="Technical",
            ended_offset_days=1,
            overall_score=7.3,
            answer_specs=[{"relevance": 7, "clarity": 7, "completeness": 8, "technical_accuracy": 7, "communication": 7}],
        )
        s1_id = s1.id

    _login_client(client, "firstreport@test.com")
    res = client.get(f"/interview/report/{s1_id}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Compared with your last interview" in html
    assert "Complete another Technical interview to see how you are progressing." in html
