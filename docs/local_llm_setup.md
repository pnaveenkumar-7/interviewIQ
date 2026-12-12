# Local LLM Setup Guide (Ollama for Stage 14 Follow-Ups)

This guide explains how to set up **Ollama** on Windows so the Adaptive AI Mock Interview Coach can generate live follow-up questions locally during voice interviews.

> **Safety Note:** Follow-ups are **off by default** (`FOLLOWUP_ENABLED=false`). If Ollama is not installed or not running, the app behaves identically to Stage 13 with zero errors.

---

## 1. Install Ollama on Windows

1. Download the official Windows installer from [https://ollama.com/download](https://ollama.com/download).
2. Run the installer (`OllamaSetup.exe`) and allow Ollama to run in the background (it listens on `http://127.0.0.1:11434` by default).
3. Verify installation in PowerShell:
   ```powershell
   ollama --version
   ```

---

## 2. Pull a Local Model

Pull the default 3B model (recommended first test on RTX 3050 4GB + 16GB RAM):
```powershell
ollama pull qwen2.5:3b
```

Optionally, also pull the smaller 1.5B model for faster response times if latency exceeds ~3–4 seconds:
```powershell
ollama pull qwen2.5:1.5b
```

Verify pulled models:
```powershell
ollama list
```

---

## 3. Run the Latency Benchmark (`check_local_llm.py`)

Before turning on follow-ups in the web app, run the standalone diagnostic script from the project root:
```powershell
.\venv\Scripts\python check_local_llm.py
```

This checks:
1. Ollama is reachable at `LOCAL_LLM_URL` (`http://127.0.0.1:11434`).
2. `LOCAL_LLM_MODEL` is pulled locally.
3. Three sample interview follow-up prompts run end-to-end, printing each latency and the average latency.

---

## 4. Enable Follow-Ups in `.env`

In your `.env` file at the project root, change **`FOLLOWUP_ENABLED`** from `false` to `true`:
```dotenv
FOLLOWUP_ENABLED=true
```

Other Stage 14 `.env` settings (defaults shown):
```dotenv
LOCAL_LLM_URL=http://127.0.0.1:11434
LOCAL_LLM_MODEL=qwen2.5:3b
FOLLOWUP_TIMEOUT_SECONDS=3.5
FOLLOWUP_MAX_PER_SESSION=3
FOLLOWUP_MAX_PER_QUESTION=1
```

> **Note:** Keep `FOLLOWUP_ENABLED=false` when you want pure Stage 13 behavior without calling Ollama.

---

## 5. Switching Models (`qwen2.5:3b` vs `qwen2.5:1.5b`)

To switch from `qwen2.5:3b` to `qwen2.5:1.5b` (or back):
1. Ensure the model is pulled (`ollama pull qwen2.5:1.5b`).
2. Update one line in `.env`:
   ```dotenv
   LOCAL_LLM_MODEL=qwen2.5:1.5b
   ```
3. Re-run `.\venv\Scripts\python check_local_llm.py` to compare average latency and follow-up quality, then restart Flask (`.\venv\Scripts\python run.py`).
