import os
import sys
from app import create_app

# Instantiate the Flask app using the factory function
app = create_app()

if __name__ == "__main__":
    if sys.stdin and sys.stdin.isatty() and os.environ.get("INTERVIEWIQ_NO_PROMPT") != "1":
        try:
            current_base = app.config.get("PUBLIC_BASE_URL") or "(auto from request URL)"
            entered = input(
                f"Enter PUBLIC_BASE_URL [current: {current_base}] (or press Enter to keep): "
            ).strip().rstrip("/")
            if entered:
                app.config["PUBLIC_BASE_URL"] = entered
                print(f"Using PUBLIC_BASE_URL={entered}")
        except (EOFError, OSError):
            pass
    app.run(host="127.0.0.1", port=5000, debug=False)
