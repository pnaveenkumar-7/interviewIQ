# Run Guide for AI Mock Interview Coach

This project runs with:
- Python Flask app
- SQLite database
- Ollama local LLM server for follow-up questions and narration features

## 1) Check whether Ollama is running

I checked the local Ollama endpoint and it is already running on:
- http://127.0.0.1:11434
- http://127.0.0.1:11434

You can verify with either of these commands:

PowerShell:
```powershell
curl http://127.0.0.1:11434/api/tags
```

Or:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" list
```

If the command shows available models or the API responds, Ollama is running.

---

## 2) Install Ollama

### Windows
1. Download and install Ollama from:
   https://ollama.com/download/windows
2. Restart your terminal after installation.
3. Confirm it is installed:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" --version
```

### Mac / Linux
```bash
curl -fsSL https://ollama.com/install.sh | sh
```

---

## 3) Start Ollama manually

### Start the server
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

This starts the Ollama API on port 11434.

If PowerShell says `ollama` is not recognized, run the executable using its usual Windows install path:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

If Ollama is already running in the system tray, you usually do not need to start another server. Check that the API responds:
```powershell
Invoke-RestMethod http://127.0.0.1:11434/api/tags
```

### Stop a model or Ollama

Unload the app's model while leaving the Ollama server running:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" stop qwen2.5:3b
```

Check which models are currently loaded:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" ps
```

To stop the server process started in the current terminal, press **Ctrl+C** in that terminal. To exit the Ollama desktop app/server, right-click the Ollama icon in the Windows system tray and choose **Quit** or **Exit**. The `ollama stop` command only unloads a model; it does not exit the server.

### Pull the model used by this app
This project expects a local model configured in `.env` as:
```env
LOCAL_LLM_URL=http://127.0.0.1:11434
LOCAL_LLM_MODEL=qwen2.5:3b
```

Pull the model:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:3b
```

To use a different model, update `.env` and restart the Flask app.

---

## 4) Start the Flask app

From the project root:
```powershell
cd "C:\Users\navee\OneDrive\Desktop\projects\finalyear project"
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python run.py
```

The app will start on:
```text
http://127.0.0.1:5000
```

Open:
- http://127.0.0.1:5000/auth/login
- http://127.0.0.1:5000/health

---

## 5) Create the first admin account

The repository does not ship a default admin password. Set the account details
in `.env` (leave `ADMIN_PASSWORD` blank to have a strong password generated),
then run:

```powershell
python seed_admin.py
```

If a password is generated it is printed exactly once. Store it in a password
manager. Then log in at http://127.0.0.1:5000/auth/login with the email and
password you configured.

---

## 6) Common Ollama errors and fixes

### Error 1: "connection refused" or app cannot reach Ollama
Symptoms:
- Follow-up question features fail
- Comparison narration does not work
- API calls to 127.0.0.1:11434 fail

Check:
```powershell
curl http://127.0.0.1:11434/api/tags
```

Fix:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

If still failing, check if the port is blocked by firewall or another program.

---

### Error 2: "model not found"
Symptoms:
```text
model "qwen2.5:3b" not found
```

Fix:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:3b
```

Then verify:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" list
```

---

### Error 3: "port 11434 already in use"
Symptoms:
- Ollama cannot start because the port is already occupied

Fix:
1. Check what is using the port:
```powershell
netstat -ano | findstr 11434
```
2. Stop the conflicting service, or restart the process using that port.
3. Start Ollama again:
```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

---

### Error 4: "ollama is not recognized as an internal or external command"
Symptoms:
- Command prompt says `ollama` is not found

Fix:
1. Reinstall Ollama.
2. Restart PowerShell.
3. Confirm PATH is set.
4. Run:
```powershell
where.exe ollama
```

---

### Error 5: Windows execution policy blocks venv activation
Symptoms:
- PowerShell shows script execution policy errors

Fix:
```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\venv\Scripts\Activate.ps1
```

---

### Error 6: App starts but AI features are slow or fail
This project has:
```env
FOLLOWUP_ENABLED=true
COMPARISON_NARRATION_ENABLED=true
```

If Ollama is not healthy, these features may time out or fall back gracefully.

Fix:
- Start Ollama
- Pull the model
- Check the model is available with `ollama list`
- Restart Flask app after configuration changes

---

## 7) Useful troubleshooting commands

```powershell
# Check if Ollama service is running
curl http://127.0.0.1:11434/api/tags

# List installed models
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" list

# Start Ollama server
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve

# Pull a model
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:3b

# Start Flask app
python run.py
```

---

## 8) Important notes for this project

- The app uses local LLM features for follow-up questions and narration.
- If Ollama is stopped, the app may still run, but some AI interview features may not function correctly.
- The default model is `qwen2.5:3b`.
- For best reliability, keep Ollama running before starting the Flask app.

---

## 9) Quick start summary

```powershell
# 1. Start Ollama
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve

# 2. Make sure model exists
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:3b

# 3. (Optional) Set up free Gmail SMTP for invitation emails
#    • Create a Google account if you don’t have one.
#    • Enable 2‑Step Verification in the account settings.
#    • Generate an App Password (App passwords → select “Mail”).
#    • Add the following lines to your .env (replace placeholders):
#        MAIL_SERVER=smtp.gmail.com
#        MAIL_PORT=587
#        MAIL_USE_TLS=true
#        MAIL_USE_SSL=false
#        MAIL_USERNAME=yourname@gmail.com
#        MAIL_PASSWORD=your‑app‑password
#        MAIL_DEFAULT_SENDER=YourApp <yourname@gmail.com>

# 4. Start the project app
cd "C:\Users\navee\OneDrive\Desktop\projects\finalyear project"
.\venv\Scripts\Activate.ps1
python run.py
```

Then open:
```text
http://127.0.0.1:5000/auth/login
```

Stop-Process -Name "ollama*" -Force 
---

## 10) Final status

Ollama is currently running and responding on port 11434.

If you want, I can also create a second file with a short troubleshooting checklist for laptop startup only, or a one-page quick-run version for students and faculty.


& "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://127.0.0.1:5000
