from datetime import timedelta
import re
from app.extensions import db
from app.models import User, VerificationChallenge, utc_now


def _csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, f"CSRF token missing on {path}"
    return m.group(1)


def _create_student(app, email="otpstudent@example.com", password="OldPassword123"):
    with app.app_context():
        u = User(name="OTP Student", email=email, role="student")
        u.set_password(password)
        db.session.add(u)
        db.session.commit()
        return u.id


def test_forgot_and_reset_password_otp_success(app, client, monkeypatch):
    uid = _create_student(app)
    sent = []

    def fake_send(recipient, subject, body):
        sent.append((recipient, subject, body))

    monkeypatch.setattr("app.routes.auth.send_email", fake_send)

    tok = _csrf(client, "/auth/forgot-password")
    res = client.post(
        "/auth/forgot-password",
        data={"csrf_token": tok, "email": "otpstudent@example.com"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert len(sent) == 1
    m = re.search(r"(\d{6})", sent[0][2])
    assert m
    otp = m.group(1)

    tok2 = _csrf(client, "/auth/reset-password?email=otpstudent@example.com")
    res2 = client.post(
        "/auth/reset-password",
        data={
            "csrf_token": tok2,
            "email": "otpstudent@example.com",
            "otp": otp,
            "new_password": "NewPassword456",
            "confirm_password": "NewPassword456",
        },
        follow_redirects=True,
    )
    assert res2.status_code == 200
    assert "Password reset successful!" in res2.get_data(as_text=True)

    # Cannot reuse the same OTP
    tok3 = _csrf(client, "/auth/reset-password?email=otpstudent@example.com")
    res_reuse = client.post(
        "/auth/reset-password",
        data={
            "csrf_token": tok3,
            "email": "otpstudent@example.com",
            "otp": otp,
            "new_password": "AnotherPassword789",
            "confirm_password": "AnotherPassword789",
        },
    )
    assert "Invalid or expired OTP" in res_reuse.get_data(as_text=True)

    # Can log in with new password
    tok_login = _csrf(client, "/auth/login")
    res_login = client.post(
        "/auth/login",
        data={"csrf_token": tok_login, "email": "otpstudent@example.com", "password": "NewPassword456"},
        follow_redirects=False,
    )
    assert res_login.status_code == 302


def test_forgot_password_unknown_email_and_cooldown(app, client, monkeypatch):
    _create_student(app, email="known@example.com")
    sent = []
    monkeypatch.setattr("app.routes.auth.send_email", lambda r, s, b: sent.append(r))

    # Unknown email still shows neutral message and sends nothing
    tok = _csrf(client, "/auth/forgot-password")
    res_unk = client.post(
        "/auth/forgot-password",
        data={"csrf_token": tok, "email": "nobody@example.com"},
        follow_redirects=True,
    )
    assert res_unk.status_code == 200
    assert len(sent) == 0
    assert "If an account exists for that email" in res_unk.get_data(as_text=True)

    # Known email sends once, second request within 60s is rate-limited
    tok2 = _csrf(client, "/auth/forgot-password")
    client.post("/auth/forgot-password", data={"csrf_token": tok2, "email": "known@example.com"})
    assert len(sent) == 1

    tok3 = _csrf(client, "/auth/forgot-password")
    res_fast = client.post(
        "/auth/forgot-password",
        data={"csrf_token": tok3, "email": "known@example.com"},
        follow_redirects=True,
    )
    assert len(sent) == 1
    assert "wait 60 seconds" in res_fast.get_data(as_text=True)


def test_reset_password_wrong_otp_lockout_and_expiry(app, client, monkeypatch):
    uid = _create_student(app, email="lock@example.com")
    sent = []
    monkeypatch.setattr("app.routes.auth.send_email", lambda r, s, b: sent.append(b))

    tok = _csrf(client, "/auth/forgot-password")
    client.post("/auth/forgot-password", data={"csrf_token": tok, "email": "lock@example.com"})
    real_otp = re.search(r"(\d{6})", sent[0]).group(1)
    wrong_otp = "000000" if real_otp != "000000" else "111111"

    for _ in range(5):
        t = _csrf(client, "/auth/reset-password?email=lock@example.com")
        client.post(
            "/auth/reset-password",
            data={
                "csrf_token": t,
                "email": "lock@example.com",
                "otp": wrong_otp,
                "new_password": "NewPassword456",
                "confirm_password": "NewPassword456",
            },
        )

    # Even the real OTP is now locked out after 5 failed attempts
    t_real = _csrf(client, "/auth/reset-password?email=lock@example.com")
    res_locked = client.post(
        "/auth/reset-password",
        data={
            "csrf_token": t_real,
            "email": "lock@example.com",
            "otp": real_otp,
            "new_password": "NewPassword456",
            "confirm_password": "NewPassword456",
        },
    )
    assert "Invalid or expired OTP" in res_locked.get_data(as_text=True)

    # Test expired OTP
    with app.app_context():
        ch = VerificationChallenge.query.filter_by(user_id=uid).first()
        ch.used_at = None
        ch.failed_attempts = 0
        ch.expires_at = utc_now() - timedelta(minutes=1)
        db.session.commit()

    t_exp = _csrf(client, "/auth/reset-password?email=lock@example.com")
    res_exp = client.post(
        "/auth/reset-password",
        data={
            "csrf_token": t_exp,
            "email": "lock@example.com",
            "otp": real_otp,
            "new_password": "NewPassword456",
            "confirm_password": "NewPassword456",
        },
    )
    assert "Invalid or expired OTP" in res_exp.get_data(as_text=True)
