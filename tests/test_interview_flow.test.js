const test = require("node:test");
const assert = require("node:assert/strict");

const {
  CONFIG,
  STATES,
  transitionState,
  getSilenceLimitMs,
  countWords,
  hasMinimumSpeech,
  evaluateListeningTick,
} = require("../app/static/js/interview_flow.js");

test("CONFIG exposes expected Stage 13 default constants", () => {
  assert.equal(CONFIG.SILENCE_LIMIT_DEFAULT_MS, 2500);
  assert.equal(CONFIG.SILENCE_LIMIT_TECHNICAL_MS, 3000);
  assert.equal(CONFIG.MIN_WORDS_BEFORE_SILENCE, 3);
  assert.equal(CONFIG.MIN_SPEECH_MS_BEFORE_SILENCE, 2000);
  assert.equal(CONFIG.MAX_ANSWER_MS, 180000);
  assert.equal(CONFIG.MONOLOGUE_ALERT_MS, 150000);
  assert.equal(CONFIG.NO_SPEECH_PROMPT_MS, 15000);
  assert.equal(CONFIG.NO_SPEECH_TIMEOUT_MS, 30000);
});

test("getSilenceLimitMs returns 3000 ms for technical and 2500 ms otherwise", () => {
  assert.equal(getSilenceLimitMs("technical"), 3000);
  assert.equal(getSilenceLimitMs("Technical"), 3000);
  assert.equal(getSilenceLimitMs("HR"), 2500);
  assert.equal(getSilenceLimitMs("behavioral"), 2500);
  assert.equal(getSilenceLimitMs(""), 2500);

  // Supports config overrides
  assert.equal(
    getSilenceLimitMs("technical", { SILENCE_LIMIT_TECHNICAL_MS: 4500 }),
    4500
  );
});

test("countWords counts whitespace-separated words accurately", () => {
  assert.equal(countWords(""), 0);
  assert.equal(countWords("   \n\t "), 0);
  assert.equal(countWords(null), 0);
  assert.equal(countWords("Hello"), 1);
  assert.equal(countWords("  Inheritance   uses   classes  "), 3);
});

test("hasMinimumSpeech requires >0 words and (3 words OR 2 seconds)", () => {
  assert.equal(hasMinimumSpeech(0, 5000), false);
  assert.equal(hasMinimumSpeech(2, 1999), false);
  assert.equal(hasMinimumSpeech(3, 400), true);
  assert.equal(hasMinimumSpeech(1, 2000), true);
});

test("evaluateListeningTick handles 15s prompt and 30s unanswered timeout", () => {
  const start = 10000;

  // Before 15s: no action
  let res = evaluateListeningTick({
    now: start + 14999,
    listeningStartedAt: start,
    firstSpeechAt: null,
    lastSpeechAt: null,
    transcript: "",
    questionType: "HR",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "none");

  // At 15s: prompt_no_speech
  res = evaluateListeningTick({
    now: start + 15000,
    listeningStartedAt: start,
    firstSpeechAt: null,
    lastSpeechAt: null,
    transcript: "",
    questionType: "HR",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "prompt_no_speech");
  assert.match(res.message, /Take your time/i);

  // Already prompted at 20s: no repeat prompt
  res = evaluateListeningTick({
    now: start + 20000,
    listeningStartedAt: start,
    firstSpeechAt: null,
    lastSpeechAt: null,
    transcript: "",
    questionType: "HR",
    noSpeechPrompted: true,
  });
  assert.equal(res.action, "none");

  // At 30s: end_unanswered
  res = evaluateListeningTick({
    now: start + 30000,
    listeningStartedAt: start,
    firstSpeechAt: null,
    lastSpeechAt: null,
    transcript: "",
    questionType: "HR",
    noSpeechPrompted: true,
  });
  assert.equal(res.action, "end_unanswered");
  assert.equal(res.isUnanswered, true);
});

test("evaluateListeningTick never treats spoken transcript as unanswered even past 30s or missing timestamps", () => {
  const start = 1000;
  // Spoken transcript with 12 words, start + 35s
  let res = evaluateListeningTick({
    now: start + 35000,
    listeningStartedAt: start,
    firstSpeechAt: null,
    lastSpeechAt: null,
    transcript: "myself Praveen Kumar and I am currently pursuing BCA degree",
    questionType: "HR",
    noSpeechPrompted: true,
  });
  assert.notEqual(res.action, "end_unanswered");
  assert.equal(res.isUnanswered, false);
});

test("evaluateListeningTick applies 2500 ms silence for HR/behavioral and 3000 ms for technical", () => {
  const start = 1000;
  const firstSpeech = 2000;
  const lastSpeech = 5000;

  // HR: 2499 ms silence -> none
  let res = evaluateListeningTick({
    now: lastSpeech + 2499,
    listeningStartedAt: start,
    firstSpeechAt: firstSpeech,
    lastSpeechAt: lastSpeech,
    transcript: "I enjoy solving problems collaboratively",
    questionType: "HR",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "none");

  // HR: 2500 ms silence -> end_silence
  res = evaluateListeningTick({
    now: lastSpeech + 2500,
    listeningStartedAt: start,
    firstSpeechAt: firstSpeech,
    lastSpeechAt: lastSpeech,
    transcript: "I enjoy solving problems collaboratively",
    questionType: "HR",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "end_silence");
  assert.equal(res.isUnanswered, false);

  // Technical: 2500 ms silence -> none
  res = evaluateListeningTick({
    now: lastSpeech + 2500,
    listeningStartedAt: start,
    firstSpeechAt: firstSpeech,
    lastSpeechAt: lastSpeech,
    transcript: "Polymorphism lets objects share a common interface",
    questionType: "technical",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "none");

  // Technical: 3000 ms silence -> end_silence
  res = evaluateListeningTick({
    now: lastSpeech + 3000,
    listeningStartedAt: start,
    firstSpeechAt: firstSpeech,
    lastSpeechAt: lastSpeech,
    transcript: "Polymorphism lets objects share a common interface",
    questionType: "technical",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "end_silence");
});

test("evaluateListeningTick enforces hard max answer duration (180s) and config overrides", () => {
  const start = 0;

  // At 180s while still speaking -> end_max_time
  const maxRes = evaluateListeningTick({
    now: 180000,
    listeningStartedAt: start,
    firstSpeechAt: 1000,
    lastSpeechAt: 179800,
    transcript: "Detailed answer still going",
    questionType: "technical",
    noSpeechPrompted: false,
  });
  assert.equal(maxRes.action, "end_max_time");
  assert.equal(maxRes.isUnanswered, false);

  // Custom config override in Node test
  const customRes = evaluateListeningTick(
    {
      now: 6000,
      listeningStartedAt: 1000,
      firstSpeechAt: 2000,
      lastSpeechAt: 5000,
      transcript: "Three words here",
      questionType: "HR",
      noSpeechPrompted: false,
    },
    { SILENCE_LIMIT_DEFAULT_MS: 800 }
  );
  assert.equal(customRes.action, "end_silence");
  assert.equal(customRes.silenceLimitMs, 800);
});

test("transitionState enforces valid continuous state machine transitions", () => {
  let state = STATES.IDLE;
  state = transitionState(state, "START_SPEAKING");
  assert.equal(state, STATES.AI_SPEAKING);

  state = transitionState(state, "SPEECH_ENDED");
  assert.equal(state, STATES.LISTENING);

  state = transitionState(state, "REPEAT_QUESTION");
  assert.equal(state, STATES.AI_SPEAKING);

  state = transitionState(state, "SPEECH_ENDED");
  assert.equal(state, STATES.LISTENING);

  state = transitionState(state, "END_ANSWER");
  assert.equal(state, STATES.ANSWER_ENDING);

  state = transitionState(state, "SUBMIT");
  assert.equal(state, STATES.SUBMITTING);

  state = transitionState(state, "COMPLETE");
  assert.equal(state, STATES.FINISHED);

  // Invalid events in FINISHED state are ignored
  assert.equal(transitionState(state, "START_SPEAKING"), STATES.FINISHED);
});

test("isCodingQuestionType and evaluateListeningTick pause auto-advance for coding questions", () => {
  const { isCodingQuestionType } = require("../app/static/js/interview_flow.js");
  assert.equal(isCodingQuestionType("coding"), true);
  assert.equal(isCodingQuestionType("technical"), false);

  const res = evaluateListeningTick({
    now: 999999,
    listeningStartedAt: 0,
    firstSpeechAt: 1000,
    lastSpeechAt: 2000,
    transcript: "def add(a, b): return a + b",
    questionType: "coding",
    noSpeechPrompted: false,
  });
  assert.equal(res.action, "none");
  assert.equal(res.isUnanswered, false);
  assert.equal(res.pausedForCoding, true);
});

test("isRepeatRequest detects repeat requests and ignores normal answers", () => {
  const { isRepeatRequest } = require("../app/static/js/interview_flow.js");
  assert.equal(isRepeatRequest("repeat"), true);
  assert.equal(isRepeatRequest("Say again"), true);
  assert.equal(isRepeatRequest("Can you repeat the question?"), true);
  assert.equal(isRepeatRequest("once more"), true);
  assert.equal(isRepeatRequest("I didn't get that"), true);
  assert.equal(isRepeatRequest("thirumba sollunga"), true);
  assert.equal(isRepeatRequest("A primary key uniquely identifies each row in a table."), false);
  assert.equal(isRepeatRequest(""), false);
});

test("evaluateListeningTick emits prompt_monologue after 2.5 minutes (150000 ms) without ending", () => {
  const res = evaluateListeningTick({
    now: 151000,
    listeningStartedAt: 0,
    firstSpeechAt: 1000,
    lastSpeechAt: 150500,
    transcript: "Still explaining the architecture in detail here",
    questionType: "technical",
    noSpeechPrompted: false,
    monologuePrompted: false,
  });
  assert.equal(res.action, "prompt_monologue");
  assert.equal(res.isUnanswered, false);
  assert.match(res.message, /2\.5 minutes/i);
});
