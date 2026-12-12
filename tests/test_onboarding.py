import os
import re
from datetime import timedelta
from io import BytesIO

import cv2
import numpy as np
import pytest
from cryptography.fernet import Fernet

from app.extensions import db
from app.models import (
    CURRENT_POLICY_VERSION, Batch, ConsentRecord, StudentInvitation,
    StudentProfile, User, VerificationChallenge, utc_now,
)


def _csrf(response):
    match = re.search(
        r'name="csrf_token"\s+value="([a-f0-9]+)"',
        response.get_data(as_text=True),
    )
    assert match
    return match.group(1)


def _login_as(client, user_id):
    with client.session_transaction() as browser_session:
        browser_session["user_id"] = user_id


def test_public_registration_is_disabled_by_default(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "ALLOW_SELF_REGISTRATION", False)
    response = client.get("/auth/register")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/auth/login")


def test_admin_invite_completes_once_and_creates_profile(client, app, monkeypatch, tmp_path):
    monkeypatch.setattr(app, "instance_path", str(tmp_path))
    sent_emails = []
    monkeypatch.setattr("app.routes.admin.send_email", lambda *args: sent_emails.append(args))
    with app.app_context():
        admin = User(name="Administrator", email="admin@example.com", role="admin")
        admin.set_password("AdminPassword123")
        batch = Batch(name="BCA 2026")
        db.session.add_all([admin, batch])
        db.session.commit()
        admin_id = admin.id
        batch_id = batch.id

    _login_as(client, admin_id)
    form = client.get("/admin/students")
    response = client.post(
        "/admin/students/invite",
        data={
            "csrf_token": _csrf(form),
            "email": "new.student@example.com",
            "batch_id": str(batch_id),
            "reference_document": (BytesIO(b"%PDF-1.4\nreference"), "referral.pdf"),
        },
    )
    assert response.status_code == 302
    assert len(sent_emails) == 1
    invite_url = re.search(r"https?://\S+/onboarding/invite/([A-Za-z0-9_-]+)", sent_emails[0][2])
    assert invite_url
    raw_token = invite_url.group(1)

    with app.app_context():
        invitation = StudentInvitation.query.filter_by(email="new.student@example.com").one()
        assert invitation.token_hash != raw_token
        assert invitation.used_at is None

    invitation_page = client.get(f"/onboarding/invite/{raw_token}")
    assert invitation_page.status_code == 200
    response = client.post(
        f"/onboarding/invite/{raw_token}",
        data={
            "csrf_token": _csrf(invitation_page),
            "name": "New Student",
            "registration_number": "BCA-1001",
            "course_name": "BCA",
            "phone": "1234567890",
            "password": "StudentPassword123",
            "confirm_password": "StudentPassword123",
            "agree_privacy": "on",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/auth/login")

    with app.app_context():
        student = User.query.filter_by(email="new.student@example.com").one()
        assert student.name == "New Student"
        assert student.batch_id == batch_id
        assert student.check_password("StudentPassword123")
        assert student.student_profile.registration_number == "BCA-1001"
        assert student.student_profile.course_name == "BCA"
        assert student.student_profile.face_template is None
        assert student.student_profile.reference_file_name == "referral.pdf"
        student_id = student.id
        assert student.student_profile.reference_file_path.startswith(str(tmp_path))
        assert ConsentRecord.query.filter_by(
            user_id=student.id, policy_version=CURRENT_POLICY_VERSION
        ).one()
        assert StudentInvitation.query.filter_by(email=student.email).one().used_at is not None

    assert client.get(f"/onboarding/invite/{raw_token}").status_code == 410
    _login_as(client, admin_id)
    reference = client.get(f"/admin/students/{student_id}/reference")
    assert reference.status_code == 200
    assert reference.data == b"%PDF-1.4\nreference"


def test_email_code_authorizes_start_interview(client, app, monkeypatch):
    sent_emails = []
    monkeypatch.setattr("app.routes.onboarding.send_email", lambda *args: sent_emails.append(args))
    monkeypatch.setitem(app.config, "FACE_VERIFICATION_ENFORCED", True)
    with app.app_context():
        student = User(name="Student", email="student@example.com", role="student")
        student.set_password("StudentPassword123")
        db.session.add(student)
        db.session.flush()
        db.session.add_all([
            ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION),
        ])
        db.session.commit()
        student_id = student.id

    _login_as(client, student_id)
    blocked = client.get("/interview/start")
    assert blocked.status_code == 302
    assert "/onboarding/identity" in blocked.headers["Location"]

    identity_page = client.get("/onboarding/identity?next=%2Finterview%2Fstart")
    token = _csrf(identity_page)
    sent = client.post(
        "/onboarding/identity?next=%2Finterview%2Fstart",
        data={"csrf_token": token, "action": "send_code"},
    )
    assert sent.status_code == 200
    assert len(sent_emails) == 1
    code = re.search(r"\b(\d{6})\b", sent_emails[0][2]).group(1)

    with app.app_context():
        challenge = VerificationChallenge.query.filter_by(user_id=student_id).one()
        assert challenge.expires_at is not None

    verified = client.post(
        "/onboarding/identity?next=%2Finterview%2Fstart",
        data={"csrf_token": token, "action": "verify_code", "verification_code": code},
    )
    assert verified.status_code == 302
    assert verified.headers["Location"].endswith("/interview/start")
    assert client.get("/interview/start").status_code == 200


def test_student_can_withdraw_face_matching(client, app):
    with app.app_context():
        student = User(name="Student", email="face-optout@example.com", role="student")
        student.set_password("StudentPassword123")
        db.session.add(student)
        db.session.flush()
        db.session.add_all([
            StudentProfile(
                user_id=student.id,
                face_template="encrypted-template",
                face_consent_at=utc_now(),
                face_policy_version=CURRENT_POLICY_VERSION,
            ),
            ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION),
        ])
        db.session.commit()
        student_id = student.id

    _login_as(client, student_id)
    page = client.get("/onboarding/identity")
    response = client.post(
        "/onboarding/identity",
        data={"csrf_token": _csrf(page), "action": "remove_face"},
    )
    assert response.status_code == 302
    with app.app_context():
        profile = StudentProfile.query.filter_by(user_id=student_id).one()
        assert profile.face_template is None
        assert profile.face_consent_at is None


def test_face_models_load_and_reject_an_image_without_a_face(app):
    from app.services.face_identity_service import FaceIdentityError, extract_face_embedding

    success, encoded = cv2.imencode(".jpg", np.zeros((480, 640, 3), dtype=np.uint8))
    assert success
    with app.app_context():
        with pytest.raises(FaceIdentityError, match="exactly one face"):
            extract_face_embedding(encoded.tobytes())


def test_face_embedding_is_encrypted_at_rest(app):
    from app.services.face_identity_service import encrypt_face_embedding

    key = Fernet.generate_key()
    app.config["FACE_ENCRYPTION_KEY"] = key.decode("ascii")
    vector = np.array([0.25, 0.75], dtype=np.float32)
    encrypted = encrypt_face_embedding(vector)
    assert "0.25" not in encrypted
    assert Fernet(key).decrypt(encrypted.encode("ascii")) == b"[0.25, 0.75]"


def test_expired_invitation_cleanup_removes_private_reference_and_codes(app, monkeypatch, tmp_path):
    monkeypatch.setattr(app, "instance_path", str(tmp_path))
    with app.app_context():
        admin = User(name="Administrator", email="cleanup-admin@example.com", role="admin")
        admin.set_password("AdminPassword123")
        db.session.add(admin)
        db.session.flush()
        reference_dir = tmp_path / "student_references"
        reference_dir.mkdir()
        reference_path = reference_dir / "expired.pdf"
        reference_path.write_bytes(b"%PDF-1.4\nexpired")
        invitation = StudentInvitation(
            email="expired@example.com",
            token_hash="a" * 64,
            expires_at=utc_now() - timedelta(hours=1),
            created_by_id=admin.id,
            reference_file_path=str(reference_path),
        )
        challenge = VerificationChallenge(
            user_id=admin.id,
            code_hash="b" * 64,
            expires_at=utc_now() - timedelta(minutes=1),
        )
        db.session.add_all([invitation, challenge])
        db.session.commit()
        invitation_id = invitation.id

        from app.services.student_reference_service import cleanup_expired_student_invitations
        invitation_count, code_count = cleanup_expired_student_invitations()

        assert (invitation_count, code_count) == (1, 1)
        assert not reference_path.exists()
        assert db.session.get(StudentInvitation, invitation_id) is None


def test_save_reference_document_supports_images_and_rejects_invalid(app):
    import os
    from io import BytesIO
    from PIL import Image
    from app.services.student_reference_service import ReferenceDocumentError, save_reference_document
    from werkzeug.datastructures import FileStorage

    # Valid PNG
    img = Image.new("RGB", (10, 10), color="red")
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    upload = FileStorage(stream=buf, filename="student_photo.png")
    with app.app_context():
        stored_path, orig_name = save_reference_document(upload)
        assert stored_path.endswith(".png")
        assert orig_name == "student_photo.png"
        assert os.path.exists(stored_path)
        os.remove(stored_path)

    # Valid JPEG
    buf_jpg = BytesIO()
    img.save(buf_jpg, format="JPEG")
    buf_jpg.seek(0)
    upload_jpg = FileStorage(stream=buf_jpg, filename="id_card.jpg")
    with app.app_context():
        stored_path, orig_name = save_reference_document(upload_jpg)
        assert stored_path.endswith(".jpg")
        assert orig_name == "id_card.jpg"
        assert os.path.exists(stored_path)
        os.remove(stored_path)

    # Corrupt PNG
    corrupt_buf = BytesIO(b"\x89PNG\r\n\x1a\ncorruptdata")
    upload_corrupt = FileStorage(stream=corrupt_buf, filename="fake.png")
    with app.app_context():
        import pytest
        with pytest.raises(ReferenceDocumentError, match="invalid or corrupted"):
            save_reference_document(upload_corrupt)

    # Disallowed extension (e.g. .exe or .txt)
    txt_buf = BytesIO(b"some text")
    upload_txt = FileStorage(stream=txt_buf, filename="doc.txt")
    with app.app_context():
        import pytest
        with pytest.raises(ReferenceDocumentError, match="must be PDF, DOCX, PNG, or JPG"):
            save_reference_document(upload_txt)


def test_face_scan_matching_authorizes_start_interview(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "FACE_VERIFICATION_ENFORCED", True)
    with app.app_context():
        student = User(name="Face Student", email="facestudent@example.com", role="student")
        student.set_password("StudentPassword123")
        db.session.add(student)
        db.session.flush()
        db.session.add_all([
            StudentProfile(
                user_id=student.id,
                face_template="mock-encrypted-template",
                face_consent_at=utc_now(),
                face_policy_version=CURRENT_POLICY_VERSION,
            ),
            ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION),
        ])
        db.session.commit()
        student_id = student.id

    _login_as(client, student_id)
    # Interview should be blocked initially
    blocked = client.get("/interview/start")
    assert blocked.status_code == 302
    assert "/onboarding/identity" in blocked.headers["Location"]

    identity_page = client.get("/onboarding/identity?next=%2Finterview%2Fstart")
    token = _csrf(identity_page)

    # Mock face_matches to True
    monkeypatch.setattr("app.routes.onboarding.face_matches", lambda template, image_bytes: True)
    # Mock _capture_from_form to return dummy bytes
    monkeypatch.setattr("app.routes.onboarding._capture_from_form", lambda: b"dummy-face-bytes")

    verified = client.post(
        "/onboarding/identity?next=%2Finterview%2Fstart",
        data={"csrf_token": token, "action": "face_verify", "face_image_data": "data:image/jpeg;base64,abc"},
    )
    assert verified.status_code == 302
    assert verified.headers["Location"].endswith("/interview/start")
    # Now interview/start must be accessible
    assert client.get("/interview/start").status_code == 200


def test_face_scan_mismatch_denies_start_interview(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "FACE_VERIFICATION_ENFORCED", True)
    with app.app_context():
        student = User(name="Face Student 2", email="facestudent2@example.com", role="student")
        student.set_password("StudentPassword123")
        db.session.add(student)
        db.session.flush()
        db.session.add_all([
            StudentProfile(
                user_id=student.id,
                face_template="mock-encrypted-template",
                face_consent_at=utc_now(),
                face_policy_version=CURRENT_POLICY_VERSION,
            ),
            ConsentRecord(user_id=student.id, policy_version=CURRENT_POLICY_VERSION),
        ])
        db.session.commit()
        student_id = student.id

    _login_as(client, student_id)
    identity_page = client.get("/onboarding/identity?next=%2Finterview%2Fstart")
    token = _csrf(identity_page)

    # Mock face_matches to False
    monkeypatch.setattr("app.routes.onboarding.face_matches", lambda template, image_bytes: False)
    monkeypatch.setattr("app.routes.onboarding._capture_from_form", lambda: b"dummy-face-bytes")

    failed = client.post(
        "/onboarding/identity?next=%2Finterview%2Fstart",
        data={"csrf_token": token, "action": "face_verify", "face_image_data": "data:image/jpeg;base64,abc"},
    )
    assert failed.status_code == 200
    assert b"Face scan did not match" in failed.data

    # Interview must STILL be blocked
    blocked_again = client.get("/interview/start")
    assert blocked_again.status_code == 302
    assert "/onboarding/identity" in blocked_again.headers["Location"]


