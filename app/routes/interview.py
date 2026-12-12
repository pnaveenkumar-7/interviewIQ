import logging
import os
import re
import time
from datetime import timedelta
from flask import Blueprint, render_template, request, flash, redirect, url_for, abort, g, current_app, jsonify, session as flask_session
from app.extensions import db
from app.models import InterviewSession, Question, Answer, AnswerMetrics, FollowUp, StudentResume, utc_now
from app.auth_utils import login_required, validate_csrf
from app.services.evaluation_service import is_technical_accuracy_applicable
from app.services.question_service import pick_questions
from app.services.role_service import get_role_by_slug, get_role_display_name, load_roles
from app.services.speech_analysis import (
    UNANSWERED_TRANSCRIPT,
    is_unanswered_transcript,
    words_per_minute,
    count_fillers,
    MIN_WORDS_FOR_METRICS,
    parse_answer_metrics_json,
    build_session_delivery_summary,
)

logger = logging.getLogger(__name__)

# Create Blueprint for interview sessions
interview_bp = Blueprint("interview", __name__, url_prefix="/interview")

VALID_TYPES = {"hr": "HR", "technical": "technical", "behavioral": "behavioral"}


def _generate_conversational_bridge(session, current_number, pending_followup):
    """Generates natural human conversational transition before delivering the question based on active Persona."""
    persona = getattr(session, "persona", "mentor") or "mentor"
    first_name = g.current_user.name.split()[0] if (hasattr(g, "current_user") and g.current_user and g.current_user.name) else "Candidate"

    if pending_followup:
        if persona == "skeptical_senior":
            return "Hold on. I want to challenge that assumption. Let's dig deeper..."
        elif persona == "rapid_hr":
            return "Quick follow-up on that point before we proceed..."
        else:
            return "Interesting point. Let's explore that a bit deeper..."

    if current_number == 1:
        if persona == "skeptical_senior":
            return f"Hello {first_name}. I'm here to review your technical architecture and engineering trade-offs. Let's dive straight in."
        elif persona == "rapid_hr":
            return f"Welcome {first_name}. This is a fast-paced evaluation round. Keep your answers crisp and structured. Starting with question one."
        else:
            return f"Hi {first_name}, welcome to your mock interview! Don't worry if you feel nervous—take your time. Let's begin with your first question."

    answers = session.answers if session and hasattr(session, "answers") else []
    if answers:
        last = answers[-1]
        if last.question and (last.question.type or "").lower() == "coding":
            if persona == "skeptical_senior":
                return "Noted on your code. Now let's see how you handle this next problem..."
            elif persona == "rapid_hr":
                return "Code recorded. Moving directly to our next question..."
            else:
                return "Thank you for walking through that code implementation. Moving forward to our next question..."

        if persona == "skeptical_senior":
            bridges = [
                "Understood, though that approach has clear bottlenecks. Next question...",
                "Noted. Let's see how your reasoning applies to another scenario...",
                "Fair enough. Now let's test a different layer of your system design...",
                "Okay. Let's move on to the next challenge...",
            ]
        elif persona == "rapid_hr":
            bridges = [
                "Understood. Moving forward to our next question...",
                "Noted. Next question...",
                "Got it. Let's keep the momentum going...",
                "Crisp. Now on to the next one...",
            ]
        else:
            bridges = [
                "Thank you for sharing that explanation. Let's move on to the next topic.",
                "Understood. Moving forward to our next question...",
                "Solid point. Building on that foundation, let's look at this...",
                "Good perspective. Let's transition to our next area...",
            ]
        return bridges[(current_number - 2) % len(bridges)]
    return "Let's move on to the next question."


def _build_model_answer_framework(question, answer, explanations=None):
    """
    Constructs a question-specific model answer when available:
    1. Ideal points stored in the question bank (question.ideal_points)
    2. Question-specific model_answer generated inside the single Gemini evaluation call
    3. Concise structured fallback:
       - Behavioral/HR -> STAR Method
       - System Design -> Clarify -> Approach -> Trade-offs
       - Definition/Concept/Technical -> Definition -> Example -> Edge Case / Common Mistake
    """
    if not question:
        return None

    dimension = (question.dimension_tag or "").lower()
    q_type = (getattr(question, "type", None) or "").strip().lower()
    q_text = question.text or ""
    q_lower = q_text.lower()

    is_behavioral = (
        q_type == "behavioral"
        or "behavioral" in dimension
        or "leadership" in dimension
        or "conflict" in dimension
        or "tell me about a time" in q_lower
        or "challenge" in q_lower
        or "situation" in q_lower
    )

    is_hr_intro = not is_behavioral and (
        q_type == "hr"
        or "hr" in dimension
        or "tell me about yourself" in q_lower
        or "hobbies" in q_lower
        or "strengths" in q_lower
        or "weakness" in q_lower
        or "why do you want" in q_lower
    )

    is_system_design = (
        not is_behavioral
        and not is_hr_intro
        and (
            "system design" in dimension
            or "architecture" in dimension
            or any(
                kw in q_lower
                for kw in (
                    "system design",
                    "design a ",
                    "architect",
                    "scalab",
                    "distributed",
                    "microservice",
                    "load balanc",
                    "sharding",
                    "high-level design",
                    "rate limiter",
                    "url shortener",
                )
            )
        )
    )

    if is_behavioral:
        framework_name = "STAR Method"
    elif is_hr_intro:
        framework_name = "Model Answer"
    elif is_system_design:
        framework_name = "Clarify → Approach → Trade-offs"
    else:
        framework_name = "Definition → Example → Edge Case / Common Mistake"

    ideal_raw = (getattr(question, "ideal_points", None) or "").strip() if current_app.config.get("IDEAL_POINTS_ENABLED", True) else ""
    ai_model_answer = (
        explanations.get("model_answer", "").strip()
        if isinstance(explanations, dict) and isinstance(explanations.get("model_answer"), str)
        else ""
    )

    if ideal_raw:
        raw_lines = [line.strip(" -•*\t") for line in re.split(r"[\r\n]+", ideal_raw) if line.strip(" -•*\t")]
        if len(raw_lines) == 1 and ";" in raw_lines[0]:
            raw_lines = [part.strip() for part in raw_lines[0].split(";") if part.strip()]
        steps = [
            {
                "step_name": f"Key Point {idx}",
                "key_tag": "Expected",
                "content": point,
            }
            for idx, point in enumerate(raw_lines, start=1)
        ]
        return {
            "title": "Model Answer",
            "framework_name": framework_name,
            "source": "question_bank",
            "is_draft": not bool(getattr(question, "ideal_points_reviewed", True)),
            "summary": ai_model_answer or f"Key points expected for this question ({framework_name}):",
            "steps": steps,
        }

    if ai_model_answer:
        return {
            "title": "Model Answer",
            "framework_name": framework_name,
            "source": "ai_generated",
            "summary": ai_model_answer,
            "steps": [],
        }

    if is_hr_intro:
        return {
            "title": "Model Answer",
            "framework_name": "HR / Introduction",
            "source": "fallback",
            "summary": "Keep your introduction concise and impersonal, replacing placeholders with your own background:",
            "steps": [
                {
                    "step_name": "1. Academic & Core Focus",
                    "key_tag": "Background",
                    "content": "State [your degree/branch], core technical subjects, and the main stack you practice with.",
                },
                {
                    "step_name": "2. Practical Work",
                    "key_tag": "Evidence",
                    "content": "Briefly describe [your project] — the problem it solves, your specific role, and one technical decision.",
                },
                {
                    "step_name": "3. Role Alignment",
                    "key_tag": "Goal",
                    "content": "Connect your preparation to [target role] and what you aim to learn and contribute.",
                },
            ],
        }

    if is_behavioral:
        return {
            "title": "Model Answer Guide",
            "framework_name": framework_name,
            "source": "fallback",
            "summary": "Structure behavioral answers using the STAR method (fill in [your project] / [your outcome]):",
            "steps": [
                {
                    "step_name": "1. Situation (Context)",
                    "key_tag": "S - 15-20 sec",
                    "content": "Set the scene in [your project] or team context and state the specific constraint or conflict.",
                },
                {
                    "step_name": "2. Task (Responsibility)",
                    "key_tag": "T - 10-15 sec",
                    "content": "Define your individual responsibility and the goal that had to be met.",
                },
                {
                    "step_name": "3. Action (Your Contribution)",
                    "key_tag": "A - 45-60 sec",
                    "content": "Detail the concrete steps you took using active verbs without fabricating metrics.",
                },
                {
                    "step_name": "4. Result (Outcome)",
                    "key_tag": "R - 15-20 sec",
                    "content": "Close with [your outcome] and what you would apply next time.",
                },
            ],
        }

    if is_system_design:
        q_snippet = (q_text[:50] + "...") if len(q_text) > 50 else q_text
        return {
            "title": "Model Answer Guide",
            "framework_name": framework_name,
            "source": "fallback",
            "summary": "For system-design questions, clarify constraints before proposing architecture and trade-offs:",
            "steps": [
                {
                    "step_name": "1. Clarify Requirements & Constraints",
                    "key_tag": "Clarify - 20 sec",
                    "content": "State assumptions on scale, traffic, latency targets, and core features.",
                },
                {
                    "step_name": "2. Approach & Core Architecture",
                    "key_tag": "Approach - 50 sec",
                    "content": f"Walk through the core components and data flow for '{q_snippet}'.",
                },
                {
                    "step_name": "3. Trade-Offs & Failure Modes",
                    "key_tag": "Trade-offs - 30 sec",
                    "content": "Discuss bottlenecks, consistency vs availability, and failure recovery.",
                },
            ],
        }

    q_snippet = (q_text[:50] + "...") if len(q_text) > 50 else q_text
    return {
        "title": "Model Answer Guide",
        "framework_name": framework_name,
        "source": "fallback",
        "summary": f"Structure concept answers for '{q_snippet}' clearly from core idea to pitfalls:",
        "steps": [
            {
                "step_name": "1. Definition",
                "key_tag": "Core concept",
                "content": "Give a crisp, accurate one-sentence definition and explain how it works.",
            },
            {
                "step_name": "2. Example",
                "key_tag": "Concrete usage",
                "content": "Provide a short, real-world or code example demonstrating the concept in action.",
            },
            {
                "step_name": "3. Edge Case / Common Mistake",
                "key_tag": "Depth",
                "content": "Mention one boundary condition, complexity trade-off, or common pitfall to avoid.",
            },
        ],
    }


def _render_session_page(**kwargs):
    """Renders session.html with Stage 13 camera/metrics and optional 3D room config."""
    raw_room3d = request.args.get("room3d", "").strip().lower()
    threed_enabled = bool(current_app.config.get("THREED_ROOM_ENABLED", False))
    if raw_room3d in ("1", "true", "yes"):
        threed_enabled = True
    elif raw_room3d in ("0", "false", "no"):
        threed_enabled = False

    if "conversational_bridge" not in kwargs:
        kwargs["conversational_bridge"] = _generate_conversational_bridge(
            session=kwargs.get("session"),
            current_number=kwargs.get("current_number", 1),
            pending_followup=kwargs.get("pending_followup"),
        )

    last_ms = flask_session.get("last_turn_latency_ms")
    last_turn_latency_text = f"{float(last_ms):.0f} ms" if last_ms is not None else "n/a"

    sess_obj = kwargs.get("session")
    sess_lang = getattr(sess_obj, "speech_lang", None) or "en-IN"
    effective_stt_lang = "ta-IN" if sess_lang == "ta-IN" else current_app.config.get("SPEECH_RECOGNITION_LANG", "en-IN")

    return render_template(
        "interview/session.html",
        camera_sample_fps=current_app.config.get("CAMERA_SAMPLE_FPS", 6),
        camera_delegate=current_app.config.get("CAMERA_DELEGATE", "GPU"),
        camera_debug=bool(current_app.config.get("DEBUG") or current_app.config.get("CAMERA_DEBUG")),
        threed_room_enabled=threed_enabled,
        threed_intro_duration_ms=current_app.config.get("THREED_INTRO_DURATION_MS", 2400),
        threed_max_pixel_ratio=current_app.config.get("THREED_MAX_PIXEL_RATIO", 1.5),
        speech_recognition_lang=effective_stt_lang,
        session_speech_lang=sess_lang,
        is_embedded=(request.args.get("embedded") == "1"),
        study_recording_enabled=bool(
            current_app.config.get("STUDY_RECORDING_ENABLED", False)
            and request.args.get("embedded") != "1"
        ),
        last_turn_latency_text=last_turn_latency_text,
        last_followup_status=flask_session.get("last_followup_status", "n/a"),
        **kwargs,
    )


@interview_bp.route("/room3d-preview")
@login_required
def room3d_preview():
    """
    Standalone Three.js asset, doorway-camera-curve, and animation-clip preview
    (Steps 1 & 3 checkpoint tool).
    """
    return render_template(
        "interview/room3d_preview.html",
        threed_intro_duration_ms=current_app.config.get("THREED_INTRO_DURATION_MS", 2400),
        threed_max_pixel_ratio=current_app.config.get("THREED_MAX_PIXEL_RATIO", 1.5),
    )


def _parse_answer_submission_payload(form_data, preserve_indentation=False):
    """
    Shared helper to parse and validate transcript, input_method, timing (0-600,000 ms),
    pause count (0-100), and speech delivery metrics for both main answers and follow-ups.
    When preserve_indentation=True (coding answers), strips only trailing whitespace and
    leading blank lines so leading spaces on the first code line are preserved.
    Returns (ok, error_kind, payload_dict).
    """
    is_unanswered = form_data.get("is_unanswered", "").strip() == "1"
    raw_transcript = form_data.get("transcript", "") or ""
    if preserve_indentation:
        transcript = re.sub(r"^(?:[ \t]*\r?\n)+", "", raw_transcript).rstrip()
    else:
        transcript = raw_transcript.strip()

    if is_unanswered and not transcript.strip():
        transcript = UNANSWERED_TRANSCRIPT
    elif not transcript.strip():
        return False, "empty", {"transcript": ""}

    if len(transcript) > 3000:
        return False, "too_long", {"transcript": transcript}

    raw_method = form_data.get("input_method", "typed").strip().lower()
    input_method = "typed" if preserve_indentation else ("voice" if raw_method == "voice" else "typed")

    # Timing validation: speech_duration_ms between 0 and 600,000 ms (10 minutes)
    raw_duration = form_data.get("speech_duration_ms")
    duration_ms = None
    if raw_duration is not None:
        try:
            parsed_val = int(raw_duration)
            if 0 <= parsed_val <= 600000:
                duration_ms = parsed_val
        except (ValueError, TypeError):
            duration_ms = None

    server_end_time = utc_now()
    if duration_ms is not None and duration_ms > 0:
        server_start_time = server_end_time - timedelta(milliseconds=duration_ms)
    else:
        server_start_time = server_end_time

    # Validate long_pause_count (integer from 0 to 100)
    raw_pauses = form_data.get("long_pause_count")
    pause_count = 0
    if raw_pauses is not None:
        try:
            parsed_pauses = int(raw_pauses)
            if 0 <= parsed_pauses <= 100:
                pause_count = parsed_pauses
        except (ValueError, TypeError):
            pause_count = 0

    words_count = len(transcript.strip().split())
    if is_unanswered and transcript == UNANSWERED_TRANSCRIPT:
        input_method = "voice"
        server_start_time = server_end_time
        wpm = None
        f_count = None
        pauses = 0
    elif input_method == "voice":
        pauses = pause_count
        if words_count >= MIN_WORDS_FOR_METRICS:
            wpm = words_per_minute(transcript, duration_ms)
            f_count, _ = count_fillers(transcript)
        else:
            wpm = None
            f_count = None
    else:
        wpm = None
        f_count = None
        pauses = 0

    return True, None, {
        "transcript": transcript,
        "input_method": input_method,
        "started_at": server_start_time,
        "ended_at": server_end_time,
        "words_per_minute": wpm,
        "filler_count": f_count,
        "long_pause_count": pauses,
    }


def _build_speech_info(transcript, input_method, wpm, filler_count, long_pause_count):
    """Formats voice delivery info dictionary for report display."""
    if input_method != "voice":
        return None
    ans_is_unanswered = is_unanswered_transcript(transcript)
    if wpm is not None and not ans_is_unanswered:
        _, breakdown = count_fillers(transcript)
        breakdown_str = ", ".join(f"{w} x{c}" for w, c in breakdown.items()) if breakdown else "none detected"
        return {
            "has_metrics": True,
            "is_unanswered": False,
            "wpm": wpm,
            "fillers": filler_count if filler_count is not None else 0,
            "breakdown": breakdown_str,
            "pauses": long_pause_count if long_pause_count is not None else 0,
        }
    return {
        "has_metrics": False,
        "is_unanswered": ans_is_unanswered,
    }


@interview_bp.route("/start", methods=["GET", "POST"])
@login_required
def start_interview():
    """
    Start Interview page.
    Supports both role-based interviews (requiring a resume when RESUME_REQUIRED=True)
    and generic HR / Technical / Behavioral practice.
    """
    from app.services.adaptive_service import (
        determine_session_mode,
        select_adaptive_questions,
        select_role_session_questions,
    )

    allow_choice = current_app.config.get("ALLOW_MODE_CHOICE", True)
    roles = load_roles()
    stored_resume = StudentResume.query.filter_by(user_id=g.current_user.id).first()
    has_resume = stored_resume is not None
    resume_required = bool(current_app.config.get("RESUME_REQUIRED", True))

    if request.method == "POST":
        validate_csrf()

        raw_type = request.form.get("interview_type", "").strip().lower()
        raw_role = request.form.get("target_role", "").strip().lower()
        raw_count = request.form.get("num_questions", "").strip()
        raw_mode = request.form.get("practice_mode", "").strip().lower()
        raw_persona = request.form.get("persona", "mentor").strip().lower()
        if raw_persona not in {"mentor", "skeptical_senior", "rapid_hr"}:
            raw_persona = "mentor"

        raw_speech_lang = request.form.get("speech_lang", "en-IN").strip()
        if not current_app.config.get("MULTILINGUAL_SPEECH_ENABLED", True) or raw_speech_lang not in {"en-IN", "ta-IN", "mixed"}:
            raw_speech_lang = "en-IN"

        role_slug = None
        if raw_type.startswith("role:"):
            role_slug = raw_type.split("role:", 1)[1].strip()
        elif raw_role:
            role_slug = raw_role

        if role_slug is not None:
            role_obj = get_role_by_slug(role_slug)
            if not role_obj:
                flash("Invalid job role selected.", "danger")
                return render_template(
                    "interview/start.html",
                    selected_type="technical",
                    selected_num=5,
                    allow_mode_choice=allow_choice,
                    roles=roles,
                    has_resume=has_resume,
                    resume_required=resume_required,
                )

            mode = determine_session_mode(g.current_user, raw_mode, allow_choice=allow_choice)

            resume_action = request.form.get("resume_action", "use_existing").strip().lower()
            if resume_required and (not has_resume or resume_action == "upload_new"):
                flask_session["pending_role_interview"] = {
                    "role_slug": role_obj["slug"],
                    "mode": mode,
                    "persona": raw_persona,
                }
                if not has_resume:
                    flash("Please upload your resume to continue to your role interview.", "info")
                return redirect(url_for("dashboard.resume_analyzer", from_interview="1"))
            interview_session = InterviewSession(
                user_id=g.current_user.id,
                interview_type="technical",
                target_role=role_obj["slug"],
                mode=mode,
                persona=raw_persona,
                speech_lang=raw_speech_lang,
                started_at=utc_now(),
            )
            db.session.add(interview_session)
            db.session.flush()

            picked = select_role_session_questions(
                user=g.current_user,
                role_slug=role_obj["slug"],
                mode=mode,
                session=interview_session,
                app_config=current_app.config,
            )
            if not picked:
                db.session.rollback()
                flash("No questions found for the selected role. Please seed the question bank.", "danger")
                return render_template(
                    "interview/start.html",
                    selected_type=f"role:{role_obj['slug']}",
                    selected_num=5,
                    allow_mode_choice=allow_choice,
                    roles=roles,
                    has_resume=has_resume,
                    resume_required=resume_required,
                )

            interview_session.set_question_ids([q.id for q in picked])
            db.session.commit()
            flask_session["authorized_interview_id"] = interview_session.id
            flask_session.pop("face_start_verified_until", None)
            return redirect(url_for("interview.session_view", session_id=interview_session.id))

        # Validate generic interview type
        if raw_type not in VALID_TYPES:
            flash("Invalid interview type selected.", "danger")
            return render_template(
                "interview/start.html",
                selected_type="technical",
                selected_num=5,
                allow_mode_choice=allow_choice,
                roles=roles,
                has_resume=has_resume,
                resume_required=resume_required,
            )

        normalized_type = VALID_TYPES[raw_type]

        # Validate question count (3 to 10)
        try:
            num_questions = int(raw_count)
            if num_questions < 3 or num_questions > 10:
                raise ValueError()
        except ValueError:
            flash("Number of questions must be between 3 and 10.", "danger")
            return render_template(
                "interview/start.html",
                selected_type=raw_type,
                selected_num=5,
                allow_mode_choice=allow_choice,
                roles=roles,
                has_resume=has_resume,
                resume_required=resume_required,
            )

        # Determine mode (adaptive or fixed)
        mode = determine_session_mode(g.current_user, raw_mode, allow_choice=allow_choice)

        if mode == "adaptive":
            interview_session = InterviewSession(
                user_id=g.current_user.id,
                interview_type=normalized_type,
                target_role=None,
                mode="adaptive",
                persona=raw_persona,
                speech_lang=raw_speech_lang,
                started_at=utc_now(),
            )
            db.session.add(interview_session)
            db.session.flush()

            picked = select_adaptive_questions(
                user=g.current_user,
                interview_type=normalized_type,
                count=num_questions,
                session=interview_session,
            )
            if not picked:
                db.session.rollback()
                flash("No questions found for the selected category. Please seed the question bank.", "danger")
                return render_template(
                    "interview/start.html",
                    selected_type=raw_type,
                    selected_num=num_questions,
                    allow_mode_choice=allow_choice,
                    roles=roles,
                    has_resume=has_resume,
                    resume_required=resume_required,
                )

            interview_session.set_question_ids([q.id for q in picked])
            db.session.commit()
            flask_session["authorized_interview_id"] = interview_session.id
            flask_session.pop("face_start_verified_until", None)
            return redirect(url_for("interview.session_view", session_id=interview_session.id))
        else:
            picked = pick_questions(interview_type=normalized_type, count=num_questions)
            if not picked:
                flash("No questions found for the selected category. Please seed the question bank.", "danger")
                return render_template(
                    "interview/start.html",
                    selected_type=raw_type,
                    selected_num=num_questions,
                    allow_mode_choice=allow_choice,
                    roles=roles,
                    has_resume=has_resume,
                    resume_required=resume_required,
                )

            interview_session = InterviewSession(
                user_id=g.current_user.id,
                interview_type=normalized_type,
                target_role=None,
                mode="fixed",
                persona=raw_persona,
                speech_lang=raw_speech_lang,
                started_at=utc_now(),
            )
            interview_session.set_question_ids([q.id for q in picked])
            db.session.add(interview_session)
            db.session.commit()
            flask_session["authorized_interview_id"] = interview_session.id
            flask_session.pop("face_start_verified_until", None)
            return redirect(url_for("interview.session_view", session_id=interview_session.id))

    preselect_role = (request.args.get("role") or "").strip().lower()
    default_selected_type = "technical"
    if preselect_role and get_role_by_slug(preselect_role):
        default_selected_type = f"role:{preselect_role}"

    if current_app.config.get("FOLLOWUP_ENABLED"):
        try:
            from app.services.local_llm_service import warm_model
            warm_model()
        except Exception:
            pass

    return render_template(
        "interview/start.html",
        selected_type=default_selected_type,
        selected_num=5,
        allow_mode_choice=allow_choice,
        roles=roles,
        has_resume=has_resume,
        stored_resume=stored_resume,
        resume_required=resume_required,
    )


def _wants_json_redirect():
    """Returns True when the client submitted via fetch() expecting a JSON next_url."""
    if request.headers.get("X-Requested-With", "").lower() == "fetch":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def _redirect_or_json(target_url):
    """Returns {"next_url": target_url} for fetch submissions or a standard 302 redirect."""
    if _wants_json_redirect():
        return jsonify({"next_url": target_url})
    return redirect(target_url)


@interview_bp.route("/session/<int:session_id>", methods=["GET", "POST"])
@login_required
def session_view(session_id):
    """
    Live interview session view.
    Renders one question at a time and handles answer submission.
    Server strictly controls question progression based on saved answers count.
    """
    t_req_start = time.monotonic()
    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        abort(404, description="Interview session not found.")

    # Access control: only owner can open their interview session
    if interview_session.user_id != g.current_user.id:
        abort(403, description="Access forbidden: you do not own this interview session.")

    q_ids = interview_session.get_question_ids()
    total_questions = len(q_ids)
    answered_count = len(interview_session.answers)

    # Check if there is an unanswered (pending) follow-up generated for the most recent answer
    pending_followup = (
        FollowUp.query.filter_by(session_id=session_id, answered_at=None)
        .order_by(FollowUp.id.asc())
        .first()
    )

    # Validate CSRF on all POST requests before any finished-session redirect
    if request.method == "POST":
        validate_csrf()

    # If study recording is enabled and this is the top-level GET, wrap in continuous tab-recorder shell
    if (
        request.method == "GET"
        and current_app.config.get("STUDY_RECORDING_ENABLED", False)
        and request.args.get("embedded") != "1"
        and interview_session.ended_at is None
    ):
        return render_template(
            "interview/record_shell.html",
            embedded_session_url=url_for("interview.session_view", session_id=session_id, embedded="1"),
            upload_url=url_for("interview.upload_study_recording", session_id=session_id),
        )

    # If session is already finished (and no pending follow-up), redirect to report
    if interview_session.ended_at is not None or (
        answered_count >= total_questions and pending_followup is None
    ):
        if not interview_session.ended_at:
            interview_session.ended_at = utc_now()
            db.session.commit()
        return redirect(url_for("interview.report_view", session_id=session_id))

    # Pending follow-up flow: server presents follow-up before moving to next main question
    if pending_followup is not None:
        parent_answer = pending_followup.parent_answer
        parent_question = parent_answer.question if parent_answer else None
        if parent_answer and parent_answer.question_id in q_ids:
            display_number = q_ids.index(parent_answer.question_id) + 1
        else:
            display_number = max(1, answered_count)

        if request.method == "POST":
            validate_csrf()

            submitted_followup_id = request.form.get("followup_id", type=int)
            if submitted_followup_id != pending_followup.id:
                # Duplicate or stale submit for another question/follow-up: ignore and refresh
                return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

            ok, err_kind, payload = _parse_answer_submission_payload(request.form)
            if not ok:
                err_msg = (
                    "Answer cannot be empty. Please type your response before submitting."
                    if err_kind == "empty"
                    else "Your answer exceeds the 3000 character limit. Please shorten your response."
                )
                if _wants_json_redirect():
                    return jsonify({"error": err_msg}), 400
                flash(err_msg, "danger")
                return _render_session_page(
                    session=interview_session,
                    question=parent_question,
                    pending_followup=pending_followup,
                    current_number=display_number,
                    total_questions=total_questions,
                    transcript=payload.get("transcript", ""),
                )

            pending_followup.answer_transcript = payload["transcript"]
            pending_followup.input_method = payload["input_method"]
            pending_followup.started_at = payload["started_at"]
            pending_followup.ended_at = payload["ended_at"]
            pending_followup.words_per_minute = payload["words_per_minute"]
            pending_followup.filler_count = payload["filler_count"]
            pending_followup.long_pause_count = payload["long_pause_count"]
            pending_followup.answered_at = payload["ended_at"]

            switches = request.form.get("tab_switch_count", type=int) or 0
            if switches > interview_session.tab_switch_count:
                interview_session.tab_switch_count = switches

            if answered_count >= total_questions:
                interview_session.ended_at = payload["ended_at"]
                db.session.commit()
                flash("Interview complete! Here is your session summary.", "success")
                return _redirect_or_json(url_for("interview.report_view", session_id=session_id))

            db.session.commit()
            flask_session["last_turn_latency_ms"] = round((time.monotonic() - t_req_start) * 1000.0, 1)
            return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

        # GET: render the pending follow-up strictly read-only (refresh never creates another)
        return _render_session_page(
            session=interview_session,
            question=parent_question,
            pending_followup=pending_followup,
            current_number=display_number,
            total_questions=total_questions,
        )

    current_q_id = q_ids[answered_count]
    current_question = db.session.get(Question, current_q_id)

    if request.method == "POST":
        validate_csrf()

        # Guard against stale/duplicate follow-up submissions arriving after pending_followup was answered
        if request.form.get("followup_id") is not None:
            return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

        # Guard against out-of-order or duplicate submissions
        submitted_q_id = request.form.get("question_id", type=int)
        if submitted_q_id is not None and submitted_q_id != current_q_id:
            # Client submitted an answer for an old or invalid question: ignore and refresh
            return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

        # Check for duplicate submission directly
        existing_answer = Answer.query.filter_by(
            session_id=session_id,
            question_id=current_q_id
        ).first()

        if existing_answer:
            # Duplicate submission detected: ignore and reload current state
            return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

        is_coding_q = bool(current_question and (current_question.type or "").strip().lower() == "coding")
        ok, err_kind, payload = _parse_answer_submission_payload(
            request.form,
            preserve_indentation=is_coding_q,
        )
        if not ok:
            err_msg = (
                "Answer cannot be empty. Please type your response before submitting."
                if err_kind == "empty"
                else "Your answer exceeds the 3000 character limit. Please shorten your response."
            )
            if _wants_json_redirect():
                return jsonify({"error": err_msg}), 400
            flash(err_msg, "danger")
            return _render_session_page(
                session=interview_session,
                question=current_question,
                current_number=answered_count + 1,
                total_questions=total_questions,
                transcript=payload.get("transcript", ""),
            )

        # Save and commit the student's Answer BEFORE running follow-up generation
        # so an answer is never lost if the local LLM fails or times out.
        answer = Answer(
            session_id=session_id,
            question_id=current_q_id,
            transcript=payload["transcript"],
            input_method=payload["input_method"],
            started_at=payload["started_at"],
            ended_at=payload["ended_at"],
            words_per_minute=payload["words_per_minute"],
            filler_count=payload["filler_count"],
            long_pause_count=payload["long_pause_count"],
        )
        db.session.add(answer)
        db.session.flush()

        # Store optional numeric delivery/camera metrics for answered non-coding main questions only
        if not is_coding_q and not is_unanswered_transcript(payload["transcript"]):
            parsed_metrics = parse_answer_metrics_json(request.form.get("metrics_json"))
            if parsed_metrics is not None:
                db.session.add(AnswerMetrics(answer_id=answer.id, **parsed_metrics))

        switches = request.form.get("tab_switch_count", type=int) or 0
        if switches > interview_session.tab_switch_count:
            interview_session.tab_switch_count = switches

        t_commit_start = time.monotonic()
        db.session.commit()
        db_commit_ms = (time.monotonic() - t_commit_start) * 1000

        # Attempt optional local-LLM follow-up with bounded ~2s wait budget
        t_fu_start = time.monotonic()
        generated_followup = None
        try:
            from app.services.followup_service import maybe_generate_followup_async

            generated_followup = maybe_generate_followup_async(
                app_obj=current_app._get_current_object(),
                session_id=interview_session.id,
                answer_id=answer.id,
                question_id=current_q_id,
                app_config=current_app.config,
                wait_budget_seconds=current_app.config.get("FOLLOWUP_WAIT_BUDGET_SECONDS", 2.0),
            )
        except Exception as exc:
            db.session.rollback()
            logger.warning("Follow-up step failed safely for session %s: %s", session_id, exc)
            generated_followup = None
        fu_ms = (time.monotonic() - t_fu_start) * 1000
        post_total_ms = (time.monotonic() - t_req_start) * 1000
        if current_app.debug:
            logger.debug(
                "[TIMING] POST session=%s q=%s db_commit_ms=%.1f followup_ms=%.1f followup_created=%s post_total_ms=%.1f",
                session_id, current_q_id, db_commit_ms, fu_ms, bool(generated_followup), post_total_ms,
            )

        if generated_followup is not None:
            flask_session["last_followup_status"] = "Triggered"
            flask_session["last_turn_latency_ms"] = round((time.monotonic() - t_req_start) * 1000.0, 1)
            return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))
        flask_session["last_followup_status"] = (
            "Skipped (disabled)" if not current_app.config.get("FOLLOWUP_ENABLED") else "Skipped (gate or wait budget)"
        )

        # Check if this was the last question in the session
        if answered_count + 1 >= total_questions:
            interview_session.ended_at = payload["ended_at"]
            db.session.commit()
            flash("Interview complete! Here is your session summary.", "success")
            return _redirect_or_json(url_for("interview.report_view", session_id=session_id))

        # Phase 5: Adapt next question difficulty based on answer quality & ideal-point coverage
        try:
            from app.services.adaptive_service import adapt_next_question_in_session
            adapt_next_question_in_session(interview_session, answer, current_app.config)
        except Exception as adapt_err:
            logger.debug("Adaptive difficulty step skipped safely: %s", adapt_err)

        flask_session["last_turn_latency_ms"] = round((time.monotonic() - t_req_start) * 1000.0, 1)
        return _redirect_or_json(url_for("interview.session_view", session_id=session_id, embedded="1" if request.args.get("embedded") == "1" else None))

    if answered_count == 0 and current_app.config.get("FOLLOWUP_ENABLED"):
        try:
            from app.services.local_llm_service import warm_model
            warm_model()
        except Exception:
            pass

    resp_html = _render_session_page(
        session=interview_session,
        question=current_question,
        pending_followup=None,
        current_number=answered_count + 1,
        total_questions=total_questions
    )
    if current_app.debug:
        logger.debug("[TIMING] GET session=%s q=%s render_ms=%.1f", session_id, current_q_id, (time.monotonic() - t_req_start) * 1000)
    return resp_html


@interview_bp.route("/session/<int:session_id>/end", methods=["POST"])
@login_required
def end_interview(session_id):
    """
    Ends an active interview session early when the student confirms 'End interview'.
    Marks ended_at on the session and redirects to the session report.
    """
    validate_csrf()

    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        abort(404, description="Interview session not found.")

    if interview_session.user_id != g.current_user.id:
        abort(403, description="Access forbidden: you do not own this interview session.")

    if interview_session.ended_at is None:
        interview_session.ended_at = utc_now()
        db.session.commit()

    if len(interview_session.answers) == 0:
        flash("Interview ended before any answers were submitted.", "info")
    else:
        flash("Interview ended early. Showing summary for your submitted answers.", "info")

    return redirect(url_for("interview.report_view", session_id=session_id))


@interview_bp.route("/session/<int:session_id>/recording", methods=["POST"])
@login_required
def upload_study_recording(session_id):
    """
    Saves an optional client-side screen + microphone WebM recording locally
    under <instance_path>/recordings/ when STUDY_RECORDING_ENABLED is true.
    """
    validate_csrf()

    if not current_app.config.get("STUDY_RECORDING_ENABLED", False):
        return jsonify({"ok": False, "error": "Study recording is disabled."}), 403

    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        return jsonify({"ok": False, "error": "Session not found."}), 404
    if interview_session.user_id != g.current_user.id:
        return jsonify({"ok": False, "error": "Forbidden."}), 403

    media_file = request.files.get("recording")
    if not media_file:
        return jsonify({"ok": False, "error": "Missing recording file."}), 400

    # Only "full" or a short digit-only question number may reach the filename.
    # Anything else is rejected rather than silently rewritten, so the stored
    # name is always session_<int>_q<full|digits>_<int>.webm.
    q_num = (request.form.get("question_number") or "").strip()
    if q_num != "full" and not (q_num.isdigit() and len(q_num) <= 3):
        return jsonify({"ok": False, "error": "Invalid question number."}), 400
    safe_q = q_num

    content_type = (media_file.mimetype or "").split(";")[0].strip().lower()
    if content_type != "video/webm":
        return jsonify({"ok": False, "error": "Recording must be a video/webm file."}), 415

    max_bytes = int(
        current_app.config.get("STUDY_RECORDING_MAX_BYTES", 100 * 1024 * 1024)
    )
    if request.content_length and request.content_length > max_bytes:
        return jsonify({"ok": False, "error": "Recording exceeds the upload size limit."}), 413

    ts = int(time.time())
    rec_dir = os.path.join(current_app.instance_path, "recordings")
    os.makedirs(rec_dir, exist_ok=True)
    filename = f"session_{session_id}_q{safe_q}_{ts}.webm"
    out_path = os.path.join(rec_dir, filename)

    # Defence in depth: never write outside the recordings directory.
    if os.path.dirname(os.path.abspath(out_path)) != os.path.abspath(rec_dir):
        return jsonify({"ok": False, "error": "Invalid recording path."}), 400

    written = 0
    too_large = False
    with open(out_path, "wb") as out_file:
        while True:
            chunk = media_file.stream.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                too_large = True
                break
            out_file.write(chunk)
    if too_large:
        try:
            os.remove(out_path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "Recording exceeds the upload size limit."}), 413
    if written == 0:
        try:
            os.remove(out_path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "Empty recording file."}), 400
    return jsonify({"ok": True, "filename": filename}), 200


@interview_bp.route("/report/<int:session_id>")
@login_required
def report_view(session_id):
    """
    Interview completion report.
    Displays summary, transcripts, and AI rubric evaluations when completed.
    Opening an unfinished session redirects back to /interview/session/<id>.
    """
    import json
    from flask import current_app

    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        abort(404, description="Interview session not found.")

    # Access control: only owner can view their session report
    if interview_session.user_id != g.current_user.id:
        abort(403, description="Access forbidden: you do not own this report.")

    q_ids = interview_session.get_question_ids()
    total_questions = len(q_ids)

    # Opening report for an unfinished session redirects back to the live session
    has_pending_followup = (
        FollowUp.query.filter_by(session_id=session_id, answered_at=None).first()
        is not None
    )
    if interview_session.ended_at is None and (
        len(interview_session.answers) < total_questions or has_pending_followup
    ):
        flash("This interview session is still in progress. Please complete all questions.", "info")
        return redirect(url_for("interview.session_view", session_id=session_id))

    # Parse JSON explanations stored in Score.explanation and speech metrics for display
    answers_data = []
    unscored_count = 0

    all_unanswered = (
        len(interview_session.answers) > 0
        and all(is_unanswered_transcript(a.transcript) for a in interview_session.answers)
    )

    for ans in interview_session.answers:
        parsed_explanations = {}
        ans_is_unanswered = is_unanswered_transcript(ans.transcript)
        if ans.score and ans.score.explanation:
            try:
                parsed_explanations = json.loads(ans.score.explanation)
            except Exception:
                parsed_explanations = {}
        elif not all_unanswered:
            unscored_count += 1

        speech_info = _build_speech_info(
            ans.transcript,
            ans.input_method,
            ans.words_per_minute,
            ans.filler_count,
            ans.long_pause_count,
        )

        follow_ups_data = []
        for fu in ans.follow_ups:
            if fu.answer_transcript is None:
                continue
            follow_ups_data.append({
                "followup": fu,
                "is_unanswered": is_unanswered_transcript(fu.answer_transcript),
                "speech_info": _build_speech_info(
                    fu.answer_transcript,
                    fu.input_method,
                    fu.words_per_minute,
                    fu.filler_count,
                    fu.long_pause_count,
                ),
            })

        t_text = (ans.transcript or "").strip()
        t_words = t_text.split()
        trailing_cut_words = {"and", "or", "the", "a", "an", "of", "to", "for", "in", "on", "with", "that", "which", "because", "if"}
        is_incomplete = (
            not ans_is_unanswered
            and ans.input_method == "voice"
            and len(t_words) >= 4
            and not t_text.endswith((".", "!", "?"))
            and (t_words[-1].lower().rstrip(",;:") in trailing_cut_words or (ans.long_pause_count or 0) >= 2)
        )
        possible_stt_errors = (
            not ans_is_unanswered
            and ans.input_method == "voice"
            and (
                getattr(interview_session, "speech_lang", "en-IN") in ("ta-IN", "mixed")
                or is_incomplete
            )
        )

        answers_data.append({
            "answer": ans,
            "score": ans.score,
            "explanations": parsed_explanations,
            "speech_info": speech_info,
            "is_unanswered": ans_is_unanswered,
            "is_incomplete": is_incomplete,
            "possible_stt_errors": possible_stt_errors,
            "follow_ups": follow_ups_data,
            "metrics": ans.metrics if not ans_is_unanswered else None,
            "show_technical_accuracy": is_technical_accuracy_applicable(ans.question, interview_session),
            "is_from_resume": bool(ans.question and (ans.question.source or "").lower() == "resume"),
            "is_coding": bool(ans.question and (ans.question.type or "").strip().lower() == "coding"),
            "model_answer": _build_model_answer_framework(ans.question, ans, parsed_explanations),
        })

    delivery_summary = (
        build_session_delivery_summary(interview_session.answers, app_config=current_app.config)
        if not all_unanswered
        else None
    )

    is_configured = bool(current_app.config.get("GEMINI_API_KEY"))

    # Ensure improvement plan and comparison exist for scored sessions
    from app.services.improvement_service import generate_improvement_plan, compute_progress_comparison
    from app.services.comparison_service import generate_session_comparison

    raw_type = (interview_session.interview_type or "").strip()
    if interview_session.target_role:
        display_type = get_role_display_name(interview_session.target_role)
    else:
        display_type = "HR" if raw_type.lower() == "hr" else raw_type.capitalize()

    progress_data = None
    comparison_data = None
    if interview_session.overall_score is not None:
        if not interview_session.plan_items:
            try:
                generate_improvement_plan(interview_session)
                db.session.refresh(interview_session)
            except Exception as e:
                logger.warning("Could not generate plan on report view: %s", e)
        progress_data = compute_progress_comparison(interview_session)

        # Old sessions finished before Step 9 generate template-only on first report view (never Ollama)
        if not interview_session.comparison:
            try:
                generate_session_comparison(interview_session, allow_narration=False)
                db.session.refresh(interview_session)
            except Exception as e:
                logger.warning("Could not generate comparison on report view: %s", e)

        if interview_session.comparison:
            comp_row = interview_session.comparison
            comparison_data = {
                "has_comparison": True,
                "summary_text": comp_row.summary_text,
                "source": comp_row.source,
                "source_label": (
                    "Written from your numbers by the local AI"
                    if comp_row.source == "local_model"
                    else "Written from your numbers by the app"
                ),
                "message": None,
            }
        else:
            comparison_data = {
                "has_comparison": False,
                "summary_text": None,
                "source": None,
                "source_label": None,
                "message": f"Complete another {display_type} interview to see how you are progressing.",
            }
    elif all_unanswered or len(interview_session.answers) == 0:
        comparison_data = {
            "has_comparison": False,
            "summary_text": None,
            "source": None,
            "source_label": None,
            "message": f"Complete another {display_type} interview to see how you are progressing.",
        }

    focus_summary = None
    if interview_session.mode == "adaptive" and interview_session.selection_logs:
        weakest_logs = [log for log in interview_session.selection_logs if "Targets weakest dimension" in log.reason]
        if weakest_logs:
            raw_reason = weakest_logs[0].reason
            focus_summary = raw_reason.replace("Targets weakest dimension: ", "Focus area: ")
            # Reconcile prior cumulative average with this session's average from one source of truth
            from app.services.improvement_service import compute_session_dimension_averages
            sess_avgs = compute_session_dimension_averages(interview_session)
            dim_key = raw_reason.split(":", 1)[1].strip().split()[0] if ":" in raw_reason else ""
            if dim_key in sess_avgs:
                focus_summary = f"{focus_summary} | This session: {sess_avgs[dim_key]:.1f}/10"
        elif any("No history yet" in log.reason for log in interview_session.selection_logs):
            focus_summary = "Cold start session: questions chosen randomly to establish your initial baseline."

    difficulty_path = []
    for idx, ans in enumerate(interview_session.answers, start=1):
        if ans.question and ans.question.difficulty:
            d_label = ans.question.difficulty.capitalize()
            if ans.score:
                dims = [ans.score.relevance, ans.score.clarity, ans.score.completeness, ans.score.communication]
                if is_technical_accuracy_applicable(ans.question, interview_session):
                    dims.append(ans.score.technical_accuracy)
                avg_q = round(sum(dims) / float(len(dims)), 1)
                difficulty_path.append(f"{d_label} (Q{idx}: {avg_q}/10)")
            else:
                difficulty_path.append(d_label)

    return render_template(
        "interview/report.html",
        session=interview_session,
        role_display_name=get_role_display_name(interview_session.target_role) if interview_session.target_role else None,
        answers_data=answers_data,
        total_questions=total_questions,
        unscored_count=unscored_count,
        all_unanswered=all_unanswered,
        is_configured=is_configured,
        focus_summary=focus_summary,
        difficulty_path=difficulty_path,
        progress_data=progress_data,
        comparison_data=comparison_data,
        delivery_summary=delivery_summary,
    )


@interview_bp.route("/session/<int:session_id>/evaluate-session", methods=["POST"])
@login_required
def evaluate_session_endpoint(session_id):
    """
    Asynchronous AJAX endpoint called by the report page.
    Evaluates all unscored answers for a session in ONE batch request to Gemini.
    Only the owner of the interview session can invoke this route.
    """
    from flask import current_app, jsonify
    from app.services.evaluation_service import evaluate_and_save_session

    validate_csrf()

    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        return jsonify({"status": "error", "error": "Interview session not found."}), 404

    # Access control: Only owner can trigger evaluation
    if interview_session.user_id != g.current_user.id:
        return jsonify({"status": "error", "error": "Access forbidden: you do not own this session."}), 403

    api_key = current_app.config.get("GEMINI_API_KEY")
    model_name = current_app.config.get("GEMINI_MODEL", "gemini-2.5-flash")

    result = evaluate_and_save_session(interview_session, api_key=api_key, model_name=model_name)

    if not result.get("success"):
        if result.get("not_configured"):
            return jsonify({
                "status": "not_configured",
                "error": "AI evaluation is not configured."
            }), 200

        if result.get("rate_limit"):
            return jsonify({
                "status": "rate_limit",
                "error": "Rate limit reached, please try again in a minute."
            }), 200

        return jsonify({
            "status": "error",
            "error": result.get("error", "Evaluation failed.")
        }), 200

    return jsonify({
        "status": "ok",
        "already_scored": result.get("already_scored", False),
        "all_unanswered": result.get("all_unanswered", False),
        "session_overall_score": result.get("session_overall_score")
    }), 200


@interview_bp.route("/session/<int:session_id>/evaluate-answer", methods=["POST"])
@login_required
def evaluate_answer_endpoint(session_id):
    """
    Asynchronous AJAX endpoint called by the report page.
    Evaluates one answer at a time using the Gemini API.
    Only the owner of the interview session can invoke this route.
    """
    from flask import current_app, jsonify
    from app.services.evaluation_service import evaluate_and_save_answer

    validate_csrf()

    interview_session = db.session.get(InterviewSession, session_id)
    if not interview_session:
        return jsonify({"status": "error", "error": "Interview session not found."}), 404

    # Access control: Only owner can trigger evaluation
    if interview_session.user_id != g.current_user.id:
        return jsonify({"status": "error", "error": "Access forbidden: you do not own this session."}), 403

    # Find target answer to evaluate
    raw_answer_id = request.form.get("answer_id")
    target_answer = None

    if raw_answer_id:
        try:
            aid = int(raw_answer_id)
            target_answer = db.session.get(Answer, aid)
        except (ValueError, TypeError):
            return jsonify({"status": "error", "error": "Invalid answer_id."}), 400
    else:
        # Pick the first unscored answer for this session
        for a in interview_session.answers:
            if not a.score:
                target_answer = a
                break

    if not target_answer or target_answer.session_id != session_id:
        return jsonify({"status": "error", "error": "No eligible answer found to evaluate."}), 400

    api_key = current_app.config.get("GEMINI_API_KEY")
    model_name = current_app.config.get("GEMINI_MODEL", "gemini-2.5-flash")

    result = evaluate_and_save_answer(target_answer, api_key=api_key, model_name=model_name)

    if not result.get("success"):
        if result.get("not_configured"):
            return jsonify({
                "status": "not_configured",
                "error": "AI evaluation is not configured.",
                "answer_id": target_answer.id
            }), 200

        if result.get("rate_limit"):
            return jsonify({
                "status": "rate_limit",
                "error": "Rate limit reached, please try again in a minute.",
                "answer_id": target_answer.id
            }), 200

        return jsonify({
            "status": "error",
            "error": result.get("error", "Evaluation failed."),
            "answer_id": target_answer.id
        }), 200

    return jsonify({
        "status": "ok",
        "answer_id": target_answer.id,
        "already_scored": result.get("already_scored", False),
        "score": result.get("score"),
        "session_overall_score": interview_session.overall_score
    }), 200


@interview_bp.route("/")
@login_required
def interview_index():
    """
    Default interview route redirects to the setup page.
    """
    return redirect(url_for("interview.start_interview"))
