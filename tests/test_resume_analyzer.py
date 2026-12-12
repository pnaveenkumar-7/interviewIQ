from io import BytesIO

import pytest
from werkzeug.datastructures import FileStorage

from app.services.resume_analyzer import (
    MAX_RESUME_FILE_SIZE,
    ResumeExtractionError,
    analyze_resume_text,
    extract_resume_text,
)
from app.extensions import db
from app.models import CURRENT_POLICY_VERSION, ConsentRecord, User


def uploaded_file(filename, content):
    return FileStorage(stream=BytesIO(content), filename=filename)


@pytest.mark.parametrize(
    ("filename", "content", "expected"),
    [
        ("resume.txt", b"Jane Doe\nPython developer", "Jane Doe\nPython developer"),
        ("resume.md", b"# Jane Doe\nPython developer", "# Jane Doe\nPython developer"),
        ("resume.rtf", b"{\\rtf1\\ansi Jane Doe\\par Python developer}", "Jane Doe\nPython developer"),
    ],
)
def test_extracts_plain_and_rtf_resume_formats(filename, content, expected):
    assert extract_resume_text(uploaded_file(filename, content)) == expected


def test_extracts_text_from_docx_paragraphs_and_tables():
    from docx import Document

    document = Document()
    document.add_paragraph("Jane Doe")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Python"
    table.cell(0, 1).text = "SQL"
    stream = BytesIO()
    document.save(stream)

    extracted = extract_resume_text(uploaded_file("resume.docx", stream.getvalue()))

    assert "Jane Doe" in extracted
    assert "Python SQL" in extracted


def test_pdf_without_extractable_text_reports_scanned_or_empty_pdf():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    stream = BytesIO()
    writer.write(stream)

    with pytest.raises(ResumeExtractionError, match="No readable text"):
        extract_resume_text(uploaded_file("resume.pdf", stream.getvalue()))


def test_rejects_unsupported_formats_and_oversized_files():
    with pytest.raises(ResumeExtractionError, match="Unsupported file format"):
        extract_resume_text(uploaded_file("resume.doc", b"legacy Word document"))

    with pytest.raises(ResumeExtractionError, match="5 MB or smaller"):
        extract_resume_text(uploaded_file("resume.txt", b"x" * (MAX_RESUME_FILE_SIZE + 1)))


def test_uses_pasted_text_when_no_file_is_uploaded():
    assert extract_resume_text(raw_text="  Jane Doe  ") == "Jane Doe"


def test_section_detection_requires_standalone_headings():
    analysis = analyze_resume_text(
        "I have experience with education projects and strong communication skills."
    )

    assert analysis["sections_present"] == []


def test_section_detection_accepts_common_resume_heading_variants():
    analysis = analyze_resume_text(
        "Profile Summary\nTech Skills\nCertifications & Achievements"
    )

    assert analysis["sections_present"] == ["summary", "skills", "achievements"]


def test_skill_matching_does_not_count_substrings_as_separate_skills():
    analysis = analyze_resume_text("JavaScript, MySQL, PostgreSQL, C++, and C#.")

    assert "javascript" in analysis["skills_found"]
    assert "mysql" in analysis["skills_found"]
    assert "postgresql" in analysis["skills_found"]
    assert "c++" in analysis["skills_found"]
    assert "c#" in analysis["skills_found"]
    assert "java" not in analysis["skills_found"]
    assert "sql" not in analysis["skills_found"]


def test_student_can_upload_supported_resume_from_portal(client, app, monkeypatch):
    with app.app_context():
        user = User(name="Resume Student", email="resume-student@test.com", role="student")
        user.set_password("Password123")
        db.session.add(user)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
        db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["csrf_token"] = "test-csrf-token"

    monkeypatch.setattr(
        "app.routes.dashboard.analyze_resume_with_ollama",
        lambda text, role: analyze_resume_text(text),
    )
    response = client.post(
        "/dashboard/resume",
        data={"csrf_token": "test-csrf-token", "resume": (BytesIO(b"Jane Doe\nEmail: jane@example.com\nSkills: Python, SQL"), "resume.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert b"Overall score" in response.data
    assert b"Python" in response.data


def test_student_docx_upload_is_analyzed_as_extracted_text(client, app, monkeypatch):
    from docx import Document

    document = Document()
    table = document.add_table(rows=1, cols=1)
    cell = table.cell(0, 0)
    cell.text = "Profile Summary"
    cell.add_paragraph("Python developer")
    cell.add_paragraph("Tech Skills")
    stream = BytesIO()
    document.save(stream)
    stream.seek(0)

    with app.app_context():
        user = User(name="DOCX Student", email="docx-student@test.com", role="student")
        user.set_password("Password123")
        db.session.add(user)
        db.session.flush()
        db.session.add(ConsentRecord(user_id=user.id, policy_version=CURRENT_POLICY_VERSION))
        db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["csrf_token"] = "test-csrf-token"

    monkeypatch.setattr(
        "app.routes.dashboard.analyze_resume_with_ollama",
        lambda text, role: analyze_resume_text(text),
    )
    response = client.post(
        "/dashboard/resume",
        data={"csrf_token": "test-csrf-token", "resume": (stream, "resume.docx")},
        content_type="multipart/form-data",
    )

    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Words detected: 6" in html
    assert "Sections present: summary, skills" in html
