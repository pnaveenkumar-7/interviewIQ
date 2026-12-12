# Resume Retention & Cleanup Guide

This guide explains how stored student resumes are retained and how to remove expired records using the `flask cleanup-resumes` command.

## 1. Configuration

In `config.py` (or `.env`):

- `RESUME_RETENTION_DAYS` (default `90`): Number of days a student's `StudentResume` record is kept after its last update (`updated_at`).
- `RESUME_STORED_TEXT_MAX_CHARS` (default `20000`): Maximum number of characters stored per student's PII-stripped resume text.
- `RESUME_MAX_FILE_SIZE_BYTES` (default `2097152` = 2 MB): Maximum upload file size.

> **Note:** Original uploaded resume files (`.pdf`, `.docx`, `.txt`, `.md`, `.rtf`) are deleted immediately after text extraction. Only the PII-stripped text, structured Ollama analysis JSON, and generated resume questions are stored in SQLite.

## 2. Step-by-Step Cleanup Procedure

1. **Open a terminal** in the project root directory (`finalyear project`).
2. **Activate the virtual environment** (Windows PowerShell):
   ```powershell
   .\venv\Scripts\Activate.ps1
   ```
3. **Verify `FLASK_APP`** (if not already set in `.env`):
   ```powershell
   $env:FLASK_APP = "run.py"
   ```
4. **Run the cleanup command**:
   ```powershell
   flask cleanup-resumes
   ```
5. **Expected output**:
   ```text
   Cleaned up N expired resume(s).
   ```
   This deletes every `StudentResume` row whose `updated_at` timestamp is older than `RESUME_RETENTION_DAYS` days, along with any unreferenced `source="resume"` questions owned by those students.

## 3. Scheduling (Optional)

To run cleanup automatically on Windows Task Scheduler or cron, invoke:
```powershell
"C:\path\to\venv\Scripts\python.exe" -m flask --app run.py cleanup-resumes
```
once per day or once per week.
