"""SMTP email delivery for student invitations and verification codes."""

import smtplib
from email.message import EmailMessage

from flask import current_app


def send_email(recipient, subject, body):
    """Send plain-text email using the application's configured SMTP server."""
    server_name = str(current_app.config.get("MAIL_SERVER") or "").strip()
    sender = str(current_app.config.get("MAIL_DEFAULT_SENDER") or "").strip()
    if not server_name or not sender:
        # No SMTP configured – fall back to console logging for development
        current_app.logger.info("SMTP server or sender not configured – email content logged instead of sending.")
        current_app.logger.info(f"To: {recipient}\nSubject: {subject}\n\n{body}")
        return

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body)

    timeout = int(current_app.config.get("MAIL_TIMEOUT_SECONDS", 15))
    use_ssl = bool(current_app.config.get("MAIL_USE_SSL", False))
    smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    try:
        with smtp_class(
            server_name,
            int(current_app.config.get("MAIL_PORT", 587)),
            timeout=timeout,
        ) as smtp:
            if not use_ssl and current_app.config.get("MAIL_USE_TLS", True):
                smtp.starttls()
            username = str(current_app.config.get("MAIL_USERNAME") or "")
            password = str(current_app.config.get("MAIL_PASSWORD") or "")
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
    except Exception as e:
        raise RuntimeError(f"Failed to send email via SMTP server '{server_name}': {e}")
