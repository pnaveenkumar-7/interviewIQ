"""Create the first administrator account for InterviewIQ.

Values are read from the environment (``ADMIN_NAME``, ``ADMIN_EMAIL`` and
``ADMIN_PASSWORD``). If ``ADMIN_PASSWORD`` is not set, a strong random password
is generated and printed exactly once. The repository never ships a default
administrator password.
"""

import os
import secrets
import sys

from dotenv import load_dotenv

# Load variables from .env file
load_dotenv()

from app import create_app
from app.extensions import db
from app.models import User


def _prompt(label, default=""):
    """Prompt on an interactive terminal, otherwise return the default."""
    if not (sys.stdin and sys.stdin.isatty()):
        return default
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


def seed_admin():
    """Seed an administrator account, generating a password when needed."""
    admin_name = os.environ.get("ADMIN_NAME", "").strip() or _prompt(
        "Administrator name", "Administrator"
    )
    admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower() or _prompt(
        "Administrator email"
    )
    admin_password = os.environ.get("ADMIN_PASSWORD", "").strip()

    if not admin_email:
        print("[ERROR] Set ADMIN_EMAIL (and optionally ADMIN_NAME) in .env,")
        print("        or run this script from an interactive terminal.")
        sys.exit(1)

    if "@" not in admin_email:
        print(f"[ERROR] ADMIN_EMAIL does not look like an email address: {admin_email}")
        sys.exit(1)

    generated_password = False
    if not admin_password:
        admin_password = secrets.token_urlsafe(18)
        generated_password = True

    if len(admin_password) < 8:
        print(
            "[ERROR] ADMIN_PASSWORD must be at least 8 characters long "
            f"(got {len(admin_password)})."
        )
        print("Please update ADMIN_PASSWORD in your .env file.")
        sys.exit(1)

    app = create_app()

    with app.app_context():
        # Check if the admin user already exists
        existing_user = User.query.filter_by(email=admin_email).first()
        if existing_user:
            print(
                f"[INFO] User '{admin_email}' already exists "
                f"(Role: {existing_user.role}). Nothing was changed."
            )
            return

        # Create new admin user
        admin = User(name=admin_name, email=admin_email, role="admin")
        admin.set_password(admin_password)

        db.session.add(admin)
        db.session.commit()

        print("[SUCCESS] Admin account created successfully!")
        print(f" - Name:  {admin_name}")
        print(f" - Email: {admin_email}")
        print(" - Role:  admin")
        if generated_password:
            print()
            print("[IMPORTANT] A one-time password was generated. Save it now;")
            print("            it will not be shown again.")
            print(f" - Password: {admin_password}")
            print()
            print("You can change it later from the account settings.")


if __name__ == "__main__":
    seed_admin()
