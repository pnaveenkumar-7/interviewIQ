"""Private storage for admin-provided student reference documents."""

import os
import uuid
import zipfile
from io import BytesIO

from flask import current_app
from PIL import Image

from app.extensions import db
from app.models import StudentInvitation, VerificationChallenge, utc_now


class ReferenceDocumentError(ValueError):
    """Raised when a reference document fails validation or cannot be saved."""


def save_reference_document(upload):
    """Validate and store a PDF/DOCX/PNG/JPG outside the public static directory."""
    if upload is None or not getattr(upload, "filename", ""):
        return None, None

    filename = upload.filename.strip()
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ReferenceDocumentError("Use a simple filename for the reference document.")
    if filename.count(".") != 1:
        raise ReferenceDocumentError("Filenames with multiple extensions are not allowed.")

    extension = "." + filename.rsplit(".", 1)[-1].lower()
    if extension not in {".pdf", ".docx", ".png", ".jpg", ".jpeg"}:
        raise ReferenceDocumentError("Reference documents must be PDF, DOCX, PNG, or JPG files.")

    limit = int(current_app.config.get("STUDENT_REFERENCE_MAX_BYTES", 5 * 1024 * 1024))
    data = upload.stream.read(limit + 1)
    if not data:
        raise ReferenceDocumentError("The reference document is empty.")
    if len(data) > limit:
        raise ReferenceDocumentError("The reference document is too large.")
    if extension == ".pdf" and not data.startswith(b"%PDF-"):
        raise ReferenceDocumentError("The uploaded file is not a valid PDF.")
    if extension == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            raise ReferenceDocumentError("The uploaded file is not a valid DOCX document.")
        try:
            with zipfile.ZipFile(BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ReferenceDocumentError("The uploaded DOCX document is invalid.")
        except zipfile.BadZipFile as exc:
            raise ReferenceDocumentError("The uploaded DOCX document is invalid.") from exc
    if extension in {".png", ".jpg", ".jpeg"}:
        if extension == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ReferenceDocumentError("The uploaded file is not a valid PNG image.")
        if extension in {".jpg", ".jpeg"} and not data.startswith(b"\xff\xd8\xff"):
            raise ReferenceDocumentError("The uploaded file is not a valid JPEG image.")
        try:
            with Image.open(BytesIO(data)) as img:
                img.verify()
        except Exception as exc:
            raise ReferenceDocumentError("The uploaded image is invalid or corrupted.") from exc

    storage_dir = os.path.join(current_app.instance_path, "student_references")
    os.makedirs(storage_dir, exist_ok=True)
    stored_path = os.path.join(storage_dir, f"{uuid.uuid4().hex}{extension}")
    with open(stored_path, "xb") as stored_file:
        stored_file.write(data)
    return stored_path, filename


def cleanup_expired_student_invitations():
    """Remove expired invitation records, their private documents, and expired codes."""
    expired = StudentInvitation.query.filter(
        StudentInvitation.expires_at <= utc_now()
    ).all()
    reference_root = os.path.abspath(
        os.path.join(current_app.instance_path, "student_references")
    )
    for invitation in expired:
        if invitation.reference_file_path:
            path = os.path.abspath(invitation.reference_file_path)
            if os.path.commonpath([reference_root, path]) != reference_root:
                raise ValueError("An invitation reference path is outside private storage.")
            if os.path.isfile(path):
                os.remove(path)
        db.session.delete(invitation)

    expired_codes = VerificationChallenge.query.filter(
        VerificationChallenge.expires_at <= utc_now()
    ).delete(synchronize_session=False)
    db.session.commit()
    return len(expired), expired_codes
