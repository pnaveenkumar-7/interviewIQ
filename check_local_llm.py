"""
Standalone Diagnostic Script: check_local_llm.py
=================================================
Checks local Ollama connectivity and benchmarks follow-up question latency
using 3 sample interview answers (Technical, HR, Behavioral).

Purpose:
  - Verify Ollama is running and the configured LOCAL_LLM_MODEL is pulled.
  - Measure per-prompt and average latency (seconds) to help choose between
    e.g. qwen2.5:3b and qwen2.5:1.5b on local hardware.
  - Read-only: Does NOT modify the database.
"""

import sys
import time

from app import create_app
from app.services.evaluation_service import sanitize_answer_text
from app.services.followup_service import (
    load_followup_prompt_template,
    validate_followup_output,
)
from app.services.local_llm_service import is_available, generate_json


SAMPLE_CASES = [
    {
        "label": "1. Technical",
        "interview_type": "technical",
        "question_text": "What is the difference between a process and a thread?",
        "student_answer": (
            "A process is an independent program in execution with its own memory space, "
            "while a thread is a lightweight unit inside a process that shares memory."
        ),
    },
    {
        "label": "2. HR",
        "interview_type": "HR",
        "question_text": "What would you say is your biggest professional strength?",
        "student_answer": (
            "My biggest strength is consistency and staying calm under deadlines when "
            "working on college software projects with my team."
        ),
    },
    {
        "label": "3. Behavioral",
        "interview_type": "behavioral",
        "question_text": "Tell me about a time you resolved a disagreement in a team project.",
        "student_answer": (
            "During our semester project two teammates disagreed on the database design, "
            "so I suggested comparing both schemas and we picked the simpler one."
        ),
    },
]


def main():
    app = create_app()
    with app.app_context():
        base_url = app.config.get("LOCAL_LLM_URL", "http://127.0.0.1:11434")
        model_name = app.config.get("LOCAL_LLM_MODEL", "qwen2.5:3b")
        timeout_sec = app.config.get("FOLLOWUP_TIMEOUT_SECONDS", 6)
        max_tokens = app.config.get("FOLLOWUP_MAX_TOKENS", 120)
        temperature = app.config.get("FOLLOWUP_TEMPERATURE", 0.2)

        print("=" * 75)
        print("LOCAL LLM (OLLAMA) FOLLOW-UP DIAGNOSTIC CHECK")
        print("=" * 75)
        print(f"URL:     {base_url}")
        print(f"Model:   {model_name}")
        print(f"Timeout: {timeout_sec}s | Max tokens: {max_tokens} | Temp: {temperature}")
        print("-" * 75)

        health = is_available(base_url=base_url, model_name=model_name)
        if not health.get("reachable"):
            print(f"ERROR: Could not reach Ollama at {base_url}.")
            print(f"Details: {health.get('error')}")
            print("Make sure Ollama is installed and running (e.g. 'ollama serve').")
            sys.exit(1)

        if not health.get("model_installed"):
            print(f"ERROR: Ollama is running, but model '{model_name}' is not pulled.")
            print(f"Installed models: {', '.join(health.get('models') or ['none'])}")
            print(f"Run: ollama pull {model_name}")
            sys.exit(1)

        print(f"[OK] Ollama reachable and model '{model_name}' is installed.\n")

        template = load_followup_prompt_template()
        latencies = []

        for case in SAMPLE_CASES:
            prompt = template.format(
                interview_type=case["interview_type"],
                question_text=case["question_text"],
                student_answer=sanitize_answer_text(case["student_answer"]),
            )

            t0 = time.perf_counter()
            res = generate_json(
                prompt=prompt,
                base_url=base_url,
                model_name=model_name,
                timeout_seconds=timeout_sec,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            elapsed = time.perf_counter() - t0
            latencies.append(elapsed)

            print(f"[{case['label']}] Latency: {elapsed:.2f}s")
            if not res.get("success"):
                print(f"  Result: ERROR -> {res.get('error')}")
                continue

            is_valid, cleaned, reason = validate_followup_output(
                data=res.get("data"),
                original_question_text=case["question_text"],
                existing_followup_texts=[],
                app_config=app.config,
            )
            if not is_valid:
                print(f"  Raw JSON: {res.get('data')}")
                print(f"  Validation: REJECTED ({reason})")
            elif cleaned is None:
                print("  Follow-up: null (no follow-up needed)")
            else:
                print(f"  Follow-up: {cleaned}")

        avg_latency = sum(latencies) / float(len(latencies)) if latencies else 0.0
        print("\n" + "=" * 75)
        print(f"Average Latency across {len(latencies)} prompts: {avg_latency:.2f}s")
        print("=" * 75)


if __name__ == "__main__":
    main()
