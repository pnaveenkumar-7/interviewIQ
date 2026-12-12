/**
 * interview_flow.js
 *
 * Pure state machine and answer-completion decision logic for the
 * continuous voice-only mock interview flow (Stage 13).
 *
 * Kept free of DOM / Web Speech API side effects so all timing rules
 * and state transitions are easy to explain in a viva and unit-testable in Node.
 */

(function (root) {
  "use strict";

  /* =========================================================================
     Tunable Flow Constants (Single Source of Truth)
     ========================================================================= */
  const FLOW_CONFIG = Object.freeze({
    // Silence limits before automatically ending an answer (ms)
    SILENCE_LIMIT_DEFAULT_MS: 2500,
    SILENCE_LIMIT_TECHNICAL_MS: 3000,

    // Minimum speech required before the silence timer can trigger (3 words OR 2 seconds)
    MIN_WORDS_BEFORE_SILENCE: 3,
    MIN_SPEECH_MS_BEFORE_SILENCE: 2000,

    // Hard maximum duration for any single answer (180 seconds / 3 minutes)
    MAX_ANSWER_MS: 180000,

    // Gentle monologue hint after 2.5 minutes (150 seconds) without ending (feedback only)
    MONOLOGUE_ALERT_MS: 150000,
    MONOLOGUE_ALERT_MESSAGE: "You have been speaking for over 2.5 minutes — consider wrapping up your key point.",

    // No-speech gentle prompt (15s) and unanswered timeout (30s)
    NO_SPEECH_PROMPT_MS: 15000,
    NO_SPEECH_TIMEOUT_MS: 30000,
    NO_SPEECH_PROMPT_MESSAGE: "Take your time — you can start speaking whenever you're ready.",

    // Long pause threshold for speech delivery metrics (matches speech_analysis.py)
    LONG_PAUSE_THRESHOLD_MS: 3000,

    // Spoken transition cue between questions
    TRANSITION_CUE_TEXT: "Okay, next question.",

    // Spoken filler if server follow-up generation takes longer than ~1.5 seconds
    PROCESSING_FILLER_DELAY_MS: 1500,
    PROCESSING_FILLER_TEXT: "Okay, let me think about that.",

    // Spoken instruction for coding questions
    CODING_PROMPT_MESSAGE: "Please write your code in the editor and click Submit when you are done.",

    // Polling interval for the listening timer loop (ms)
    TICK_INTERVAL_MS: 250,
  });

  /* =========================================================================
     State Machine States
     ========================================================================= */
  const STATES = Object.freeze({
    IDLE: "IDLE",
    AI_SPEAKING: "AI_SPEAKING",
    LISTENING: "LISTENING",
    ANSWER_ENDING: "ANSWER_ENDING",
    SUBMITTING: "SUBMITTING",
    FINISHED: "FINISHED",
  });

  const VALID_TRANSITIONS = Object.freeze({
    [STATES.IDLE]: Object.freeze({
      START_SPEAKING: STATES.AI_SPEAKING,
      START_LISTENING: STATES.LISTENING,
      END_INTERVIEW: STATES.FINISHED,
    }),
    [STATES.AI_SPEAKING]: Object.freeze({
      SPEECH_ENDED: STATES.LISTENING,
      REPEAT_QUESTION: STATES.AI_SPEAKING,
      FALLBACK_TYPED: STATES.IDLE,
      END_INTERVIEW: STATES.FINISHED,
    }),
    [STATES.LISTENING]: Object.freeze({
      REPEAT_QUESTION: STATES.AI_SPEAKING,
      END_ANSWER: STATES.ANSWER_ENDING,
      FALLBACK_TYPED: STATES.IDLE,
      END_INTERVIEW: STATES.FINISHED,
    }),
    [STATES.ANSWER_ENDING]: Object.freeze({
      SUBMIT: STATES.SUBMITTING,
      END_INTERVIEW: STATES.FINISHED,
    }),
    [STATES.SUBMITTING]: Object.freeze({
      COMPLETE: STATES.FINISHED,
      ERROR: STATES.IDLE,
    }),
    [STATES.FINISHED]: Object.freeze({}),
  });

  /**
   * Pure state transition helper.
   * Returns the next state for a valid (currentState, event), or currentState if ignored.
   */
  function transitionState(currentState, event) {
    const stateTransitions = VALID_TRANSITIONS[currentState];
    if (!stateTransitions) {
      return currentState;
    }
    return stateTransitions[event] || currentState;
  }

  /**
   * Returns the silence timeout in milliseconds for the given question/interview type.
   * Technical questions allow a slightly longer pause (3000 ms) than HR/behavioral (2500 ms).
   */
  function getSilenceLimitMs(questionType, config) {
    const cfg = Object.assign({}, FLOW_CONFIG, config || {});
    const normalized = String(questionType || "").trim().toLowerCase();
    if (normalized === "technical") {
      return cfg.SILENCE_LIMIT_TECHNICAL_MS;
    }
    return cfg.SILENCE_LIMIT_DEFAULT_MS;
  }

  /**
   * Counts whitespace-separated words in a transcript string.
   */
  function countWords(text) {
    if (!text || typeof text !== "string") {
      return 0;
    }
    const trimmed = text.trim();
    if (!trimmed) {
      return 0;
    }
    return trimmed.split(/\s+/).length;
  }

  /**
   * Checks whether the student has spoken enough before the silence timer is allowed to fire:
   * at least 3 words OR at least 2 seconds of speech (requiring > 0 words so silence alone
   * is handled by the 30-second unanswered timeout instead).
   */
  function hasMinimumSpeech(wordCount, speechElapsedMs, config) {
    const cfg = Object.assign({}, FLOW_CONFIG, config || {});
    if (!wordCount || wordCount <= 0) {
      return false;
    }
    return (
      wordCount >= cfg.MIN_WORDS_BEFORE_SILENCE ||
      speechElapsedMs >= cfg.MIN_SPEECH_MS_BEFORE_SILENCE
    );
  }

  /**
   * Pure decision function evaluated periodically while in the LISTENING state.
   *
   * @param {Object} params
   * @param {number} params.now - Current timestamp in ms
   * @param {number|null} params.listeningStartedAt - Timestamp when LISTENING started
   * @param {number|null} params.firstSpeechAt - Timestamp of first detected speech, or null
   * @param {number|null} params.lastSpeechAt - Timestamp of most recent speech result, or null
   * @param {string} [params.transcript] - Recognized transcript text so far
   * @param {number} [params.wordCount] - Optional precomputed word count
   * @param {string} [params.questionType] - Interview/question type ('technical', 'HR', 'behavioral')
   * @param {boolean} [params.noSpeechPrompted] - Whether the 15s prompt was already shown
   * @param {Object} [config] - Optional override config for testing
   *
   * @returns {Object} Decision object with `action` in:
   *   'none' | 'prompt_no_speech' | 'end_silence' | 'end_max_time' | 'end_unanswered'
   */
  function isCodingQuestionType(questionType) {
    return typeof questionType === "string" && questionType.trim().toLowerCase() === "coding";
  }

  function evaluateListeningTick(params, config) {
    const cfg = Object.assign({}, FLOW_CONFIG, config || {});
    if (isCodingQuestionType(params && params.questionType)) {
      return { action: "none", isUnanswered: false, pausedForCoding: true };
    }
    if (!params || params.now == null || params.listeningStartedAt == null) {
      return { action: "none", isUnanswered: false, reason: "missing_timestamps" };
    }

    const now = params.now;
    const totalListeningMs = Math.max(0, now - params.listeningStartedAt);
    const words =
      typeof params.wordCount === "number"
        ? params.wordCount
        : countWords(params.transcript);

    // Any captured words guarantee speech presence regardless of timestamp arrival order
    const hasSpeech = words > 0 || (params.firstSpeechAt != null && params.lastSpeechAt != null && words > 0);
    const effectiveFirstSpeechAt = params.firstSpeechAt != null ? params.firstSpeechAt : (hasSpeech ? now : null);
    const effectiveLastSpeechAt = params.lastSpeechAt != null ? params.lastSpeechAt : (hasSpeech ? now : null);

    // 1. Hard maximum answer duration (120 seconds)
    if (totalListeningMs >= cfg.MAX_ANSWER_MS) {
      if (hasSpeech) {
        return {
          action: "end_max_time",
          isUnanswered: false,
          elapsedMs: totalListeningMs,
        };
      }
      return {
        action: "end_unanswered",
        isUnanswered: true,
        elapsedMs: totalListeningMs,
      };
    }

    // 2. No speech recognized yet: 15s encouragement prompt -> 30s unanswered timeout
    if (!hasSpeech) {
      if (totalListeningMs >= cfg.NO_SPEECH_TIMEOUT_MS) {
        return {
          action: "end_unanswered",
          isUnanswered: true,
          elapsedMs: totalListeningMs,
        };
      }
      if (!params.noSpeechPrompted && totalListeningMs >= cfg.NO_SPEECH_PROMPT_MS) {
        return {
          action: "prompt_no_speech",
          isUnanswered: false,
          elapsedMs: totalListeningMs,
          message: cfg.NO_SPEECH_PROMPT_MESSAGE,
        };
      }
      return {
        action: "none",
        isUnanswered: false,
        elapsedMs: totalListeningMs,
      };
    }

    // 3. Student has started speaking: check silence limit after minimum speech threshold
    const speechElapsedMs = Math.max(0, now - effectiveFirstSpeechAt);
    const silenceMs = Math.max(0, now - effectiveLastSpeechAt);
    const silenceLimitMs = getSilenceLimitMs(params.questionType, cfg);

    if (hasMinimumSpeech(words, speechElapsedMs, cfg) && silenceMs >= silenceLimitMs) {
      return {
        action: "end_silence",
        isUnanswered: false,
        silenceMs: silenceMs,
        silenceLimitMs: silenceLimitMs,
      };
    }

    if (!params.monologuePrompted && speechElapsedMs >= cfg.MONOLOGUE_ALERT_MS) {
      return {
        action: "prompt_monologue",
        isUnanswered: false,
        speechElapsedMs: speechElapsedMs,
        message: cfg.MONOLOGUE_ALERT_MESSAGE,
      };
    }

    return {
      action: "none",
      isUnanswered: false,
      silenceMs: silenceMs,
      silenceLimitMs: silenceLimitMs,
    };
  }

  const REPEAT_PHRASES = new Set([
    "repeat",
    "repeat please",
    "please repeat",
    "repeat question",
    "repeat the question",
    "say again",
    "say that again",
    "can you repeat",
    "can you repeat that",
    "can you repeat the question",
    "could you repeat",
    "could you repeat the question",
    "once more",
    "one more time",
    "i didn't get that",
    "i didnt get that",
    "didn't get that",
    "didnt get that",
    "pardon",
    "pardon me",
    "come again",
    "thirumba sollunga",
    "marubadiyum sollunga",
    "கேள்வியை மீண்டும் சொல்லுங்கள்",
  ]);

  function isRepeatRequest(transcript) {
    if (!transcript || typeof transcript !== "string") return false;
    const cleaned = transcript
      .toLowerCase()
      .replace(/[^\w\s']/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    if (!cleaned) return false;
    return REPEAT_PHRASES.has(cleaned);
  }

  const exported = {
    CONFIG: FLOW_CONFIG,
    FLOW_CONFIG: FLOW_CONFIG,
    STATES: STATES,
    transitionState: transitionState,
    getSilenceLimitMs: getSilenceLimitMs,
    countWords: countWords,
    hasMinimumSpeech: hasMinimumSpeech,
    isCodingQuestionType: isCodingQuestionType,
    isRepeatRequest: isRepeatRequest,
    evaluateListeningTick: evaluateListeningTick,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  if (root) {
    root.InterviewFlow = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
