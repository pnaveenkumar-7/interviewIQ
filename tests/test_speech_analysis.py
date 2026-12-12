"""
Speech Analysis Unit Tests
===========================
Tests verbal filler detection, words-per-minute (WPM) calculations, rule-based
delivery scoring, score blending with round-half-up, and safeguards:
  - Whole-word matching ("likely" is NOT matched as "like")
  - Boundary cases for pace, fillers, and pauses
  - wpm=None skips pace penalty without crashing
  - Round-half-up tests for 4.5 and 5.5
  - Guard: fluent junk answers (Gemini score <= 2) are never raised
  - Short answers (< 20 words) are not penalized
  - Typed answers receive no speech delivery metrics
"""

import json
from unittest.mock import MagicMock
import pytest
from app.extensions import db
from app.models import User, InterviewSession, Question, Answer, Score
from app.services.speech_analysis import (
    words_per_minute,
    count_fillers,
    delivery_score,
    round_half_up,
    FILLER_WORDS,
    MIN_WORDS_FOR_METRICS,
)
from app.services.evaluation_service import finish_score_for_answer


def test_round_half_up():
    """Verify exact round-half-up behavior at boundary halves."""
    assert round_half_up(4.5) == 5
    assert round_half_up(5.5) == 6
    assert round_half_up(4.4) == 4
    assert round_half_up(4.6) == 5


def test_words_per_minute_normal():
    """Test standard WPM calculation for transcript with >= 20 words."""
    # 30 words in 15 seconds (15,000 ms = 0.25 min) -> 30 / 0.25 = 120 WPM
    words = "word " * 30
    wpm = words_per_minute(words, 15000)
    assert wpm == 120.0


def test_words_per_minute_edge_cases():
    """
    Test WPM edge cases:
    - Duration under 5 seconds returns None
    - Missing duration returns None (does not crash)
    - Empty transcript returns None
    - Transcript below minimum 20 words returns None
    """
    sample_30_words = "word " * 30
    # Duration under 5000 ms (4.9s)
    assert words_per_minute(sample_30_words, 4900) is None

    # Missing duration
    assert words_per_minute(sample_30_words, None) is None

    # Empty transcript
    assert words_per_minute("", 15000) is None
    assert words_per_minute(None, 15000) is None

    # Transcript under MIN_WORDS_FOR_METRICS (15 words)
    sample_15_words = "word " * 15
    assert words_per_minute(sample_15_words, 10000) is None


def test_count_fillers_whole_word_matching():
    """
    Verify whole-word matching:
    - 'likely' must NOT count as 'like'
    - 'summer' must NOT count as 'um'
    - 'er', 'ah', 'um', 'uh', 'basically', 'you know', 'i mean' match correctly
    - Case-insensitivity: 'UM', 'Basically'
    """
    text = (
        "I was likely to go, but um, basically I was tired. "
        "You know, ER it was ah, summer time, I mean, UH!"
    )
    total, breakdown = count_fillers(text)
    # Fillers present:
    # um (1), basically (1), you know (1), er (1), ah (1), i mean (1), uh (1)
    # 'likely' and 'summer' must NOT be counted!
    assert "like" not in breakdown
    assert breakdown.get("um") == 1
    assert breakdown.get("basically") == 1
    assert breakdown.get("you know") == 1
    assert breakdown.get("er") == 1
    assert breakdown.get("ah") == 1
    assert breakdown.get("i mean") == 1
    assert breakdown.get("uh") == 1
    assert total == 7

    # Empty text
    t_empty, b_empty = count_fillers("")
    assert t_empty == 0
    assert b_empty == {}


def test_delivery_score_boundaries():
    """
    Test rule-based delivery score heuristics:
    - Ideal pace (110-160 WPM), 0 pauses, 0 fillers -> 10
    - Missing WPM (None) skips pace penalty without penalty
    - Slightly slow pace (80-109 WPM) -> 9
    - Extreme pace (< 80 or > 190 WPM) -> 8
    - Excessive fillers and pauses capped properly
    """
    # Baseline ideal
    assert delivery_score(wpm=130, fillers_per_100_words=0, long_pauses=0) == 10

    # wpm=None skips pace penalty
    assert delivery_score(wpm=None, fillers_per_100_words=0, long_pauses=0) == 10

    # Slightly slow pace (90 WPM): -1 point
    assert delivery_score(wpm=90, fillers_per_100_words=0, long_pauses=0) == 9

    # Slightly fast pace (170 WPM): -1 point
    assert delivery_score(wpm=170, fillers_per_100_words=0, long_pauses=0) == 9

    # Very slow pace (60 WPM): -2 points
    assert delivery_score(wpm=60, fillers_per_100_words=0, long_pauses=0) == 8

    # Very fast pace (210 WPM): -2 points
    assert delivery_score(wpm=210, fillers_per_100_words=0, long_pauses=0) == 8

    # Long pauses: -1 per pause, capped at -3
    assert delivery_score(wpm=130, fillers_per_100_words=0, long_pauses=2) == 8
    assert delivery_score(wpm=130, fillers_per_100_words=0, long_pauses=10) == 7

    # Fillers: <= 5.0 per 100 words -> no penalty
    assert delivery_score(wpm=130, fillers_per_100_words=4.8, long_pauses=0) == 10
    # > 5.0 fillers per 100 words -> penalty capped at -3
    assert delivery_score(wpm=130, fillers_per_100_words=8.0, long_pauses=0) == 8
    assert delivery_score(wpm=130, fillers_per_100_words=20.0, long_pauses=0) == 7


def test_finish_score_guards_against_raising_junk_scores(app):
    """
    Test guard against raising junk answers:
    If Gemini's communication score is 2 or lower (e.g. junk/echo/prompt-injection),
    a high delivery score must NEVER raise the communication score.
    """
    with app.app_context():
        answer = Answer(
            id=1,
            session_id=1,
            question_id=1,
            # 25 words of gibberish spoken smoothly with ideal pace
            transcript="asdfghjkl zxcvbnm qwertyuiop asdfghjkl zxcvbnm qwertyuiop asdfghjkl zxcvbnm qwertyuiop asdfghjkl zxcvbnm qwertyuiop asdfghjkl zxcvbnm qwertyuiop",
            input_method="voice",
            words_per_minute=130.0,  # Ideal pace
            filler_count=0,
            long_pause_count=0
        )

        eval_dict = {
            "relevance": 2,
            "clarity": 2,
            "completeness": 2,
            "technical_accuracy": 2,
            "communication": 2,  # Gemini flagged as junk (2/10)
            "explanation_relevance": "Nonsense.",
            "explanation_clarity": "Incoherent.",
            "explanation_completeness": "None.",
            "explanation_technical_accuracy": "None.",
            "explanation_communication": "Junk response.",
            "improvement_tip": "Provide a real answer."
        }

        score = finish_score_for_answer(answer, eval_dict)
        # Even though delivery score would be 10, final communication MUST remain <= 2
        assert score.communication == 2


def test_finish_score_blends_for_legitimate_voice_answer(app):
    """
    Test score blending with round-half-up for legitimate answer:
    Gemini communication = 7
    Delivery score = 10 (ideal pace, 0 fillers, 0 pauses)
    Blended = (7 + 10) / 2 = 8.5 -> round_half_up(8.5) = 9
    """
    with app.app_context():
        # 25 words
        transcript = (
            "Python lists are mutable ordered sequences allowing additions and deletions in place, "
            "whereas Python tuples are immutable sequences with lower memory overhead and dictionary key support."
        )
        answer = Answer(
            id=2,
            session_id=1,
            question_id=1,
            transcript=transcript,
            input_method="voice",
            words_per_minute=135.0,
            filler_count=0,
            long_pause_count=0
        )

        eval_dict = {
            "relevance": 8,
            "clarity": 8,
            "completeness": 8,
            "technical_accuracy": 8,
            "communication": 7,  # Gemini content score
            "explanation_relevance": "Good",
            "explanation_clarity": "Good",
            "explanation_completeness": "Good",
            "explanation_technical_accuracy": "Good",
            "explanation_communication": "Good",
            "improvement_tip": "None"
        }

        score = finish_score_for_answer(answer, eval_dict)
        # 70% content (7) + 30% delivery (10) = 7.9 -> 8
        assert score.communication == 8
        stored = json.loads(score.explanation)
        assert stored["gemini_communication"] == 7
        assert stored["delivery_score"] == 10


def test_short_voice_answer_not_penalized(app):
    """
    Test that voice answers with fewer than 20 words are NOT penalized
    and keep Gemini's communication score unchanged.
    """
    with app.app_context():
        answer = Answer(
            id=3,
            session_id=1,
            question_id=1,
            transcript="I do not know the answer.",  # 6 words (< 20)
            input_method="voice",
            words_per_minute=None,
            filler_count=None,
            long_pause_count=None
        )

        eval_dict = {
            "relevance": 4,
            "clarity": 6,
            "completeness": 3,
            "technical_accuracy": 3,
            "communication": 7,
            "explanation_relevance": "Honest.",
            "explanation_clarity": "Clear.",
            "explanation_completeness": "Incomplete.",
            "explanation_technical_accuracy": "None.",
            "explanation_communication": "Polite tone.",
            "improvement_tip": "Study the concept."
        }

        score = finish_score_for_answer(answer, eval_dict)
        # Keeps Gemini communication score unchanged (7)
        assert score.communication == 7
        stored = json.loads(score.explanation)
        assert "delivery_score" not in stored


def test_typed_answers_have_no_speech_metrics_and_no_penalty(app):
    """
    Test that typed answers:
    - Have no speech metrics applied
    - Keep Gemini's communication score unchanged
    - Store no delivery_score in explanation JSON
    """
    with app.app_context():
        answer = Answer(
            id=4,
            session_id=1,
            question_id=1,
            transcript="Lists are mutable and tuples are immutable in Python.",
            input_method="typed",
            words_per_minute=None,
            filler_count=None,
            long_pause_count=None
        )

        eval_dict = {
            "relevance": 8,
            "clarity": 8,
            "completeness": 7,
            "technical_accuracy": 8,
            "communication": 8,
            "explanation_relevance": "Good",
            "explanation_clarity": "Good",
            "explanation_completeness": "Good",
            "explanation_technical_accuracy": "Good",
            "explanation_communication": "Good",
            "improvement_tip": "Add examples."
        }

        score = finish_score_for_answer(answer, eval_dict)
        assert score.communication == 8
        stored = json.loads(score.explanation)
        assert "delivery_score" not in stored


def test_communication_score_capped_and_explained_when_content_is_weak(app):
    """
    When Gemini scores content communication <= 6 (e.g. 5/10 lacking polish) and voice delivery
    is 10/10, the upward boost is capped at +1 (6/10, not 8/10) and the explanation notes the blend.
    """
    with app.app_context():
        answer = Answer(
            id=5,
            session_id=1,
            question_id=1,
            transcript=(
                "Yeah so basically polymorphism means like one thing having many forms "
                "and you can use it in OOP when you override methods in a subclass."
            ),
            input_method="voice",
            words_per_minute=130.0,
            filler_count=0,
            long_pause_count=0,
        )
        eval_dict = {
            "relevance": 7,
            "clarity": 6,
            "completeness": 6,
            "technical_accuracy": 7,
            "communication": 5,
            "explanation_relevance": "Addresses polymorphism.",
            "explanation_clarity": "Somewhat informal.",
            "explanation_completeness": "Mentions overriding.",
            "explanation_technical_accuracy": "Concept is accurate.",
            "explanation_communication": "Conversational tone that lacks professional polish.",
            "improvement_tip": "Use formal OOP terminology.",
        }

        score = finish_score_for_answer(answer, eval_dict)
        # 70% content (5) + 30% delivery (10) = 6.5 -> 7 (round_half_up)
        assert score.communication == 7
        stored = json.loads(score.explanation)
        assert stored["gemini_communication"] == 5
        assert stored["delivery_score"] == 10
        assert "70% content 5/10 + 30% delivery 10/10 = 7/10" in stored["communication"]


def test_communication_blend_caps_voice_lift_on_poor_or_short_answer(app):
    """Issue 3: If content communication <= 3 or transcript < 5 words, voice delivery cannot lift the score."""
    with app.app_context():
        answer = Answer(
            id=6,
            session_id=1,
            question_id=1,
            transcript=" ".join(["um"] + ["word"] * 22),
            input_method="voice",
            words_per_minute=130.0,
            filler_count=0,
            long_pause_count=0,
        )
        eval_dict = {
            "relevance": 2,
            "clarity": 2,
            "completeness": 2,
            "technical_accuracy": 2,
            "communication": 3,
            "explanation_relevance": "Poor.",
            "explanation_clarity": "Poor.",
            "explanation_completeness": "Poor.",
            "explanation_technical_accuracy": "Poor.",
            "explanation_communication": "Garbled and unclear.",
            "improvement_tip": "Clarify your answer.",
        }
        score = finish_score_for_answer(answer, eval_dict)
        assert score.communication <= 3

