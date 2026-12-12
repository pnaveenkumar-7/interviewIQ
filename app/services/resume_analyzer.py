import os
import re
import uuid
import zipfile
from io import BytesIO


MAX_RESUME_FILE_SIZE = 5 * 1024 * 1024
SUPPORTED_RESUME_EXTENSIONS = {".txt", ".md", ".rtf", ".pdf", ".docx"}


class ResumeExtractionError(ValueError):
    """Raised when an uploaded resume cannot be read or is not supported."""


def _extract_rtf_text(data):
    """Extract readable text from basic RTF content without retaining formatting."""
    text = data.decode("latin-1", errors="replace")
    text = re.sub(r"\\'[0-9a-fA-F]{2}", " ", text)
    text = re.sub(r"\\(?:par|line|tab)\b", "\n", text)
    text = re.sub(r"\\u-?\d+\??", " ", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    text = re.sub(r"\\[^a-zA-Z]", " ", text)
    text = re.sub(r"[{}]", " ", text)
    return re.sub(r"[ \t]*\n[ \t]*", "\n", text)

COMMON_SKILLS = [
    "python",
    "java",
    "sql",
    "mysql",
    "postgresql",
    "javascript",
    "html",
    "css",
    "react",
    "node",
    "flask",
    "django",
    "c++",
    "c#",
    "machine learning",
    "artificial intelligence",
    "data structures",
    "algorithms",
    "excel",
    "power bi",
    "aws",
    "docker",
    "git",
    "problem solving",
    "communication",
    "teamwork",
    "leadership",
    "mongodb",
    "api",
    "rest",
    "typescript",
]

SECTION_PATTERNS = {
    "summary": r"(?:(?:professional|career)\s+)?(?:summary|profile|objective|about me)(?:\s+statement)?|profile\s+summary",
    "education": r"(?:education|academic background|academic qualifications?|qualifications?)",
    "experience": r"(?:(?:work|professional|employment|internship)\s+)?experience|(?:work|employment)\s+history",
    "skills": r"(?:(?:technical|tech|core|professional|key)\s+)?(?:skills|competencies|expertise)",
    "projects": r"(?:(?:academic|personal|selected|key)\s+)?projects?|portfolio|work samples",
    "achievements": (
        r"achievements?|awards?|certifications?|certificates?|"
        r"certifications?\s*(?:&|and)\s*achievements?|"
        r"extra curricular(?: activities)?|activities"
    ),
}

SECTION_SCORE_WEIGHTS = {
    "summary": 8,
    "education": 10,
    "experience": 12,
    "skills": 10,
    "projects": 10,
    "achievements": 5,
}


def _normalize_text(text):
    return re.sub(r"\s+", " ", text or "").strip()


def _resume_lines(text):
    return [
        re.sub(r"\s+", " ", line).strip(" \t:#|*-")
        for line in (text or "").splitlines()
        if line.strip()
    ]


def _contains_skill(text, skill):
    pattern = r"(?<![a-z0-9])" + re.escape(skill) + r"(?![a-z0-9])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PII_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,5}\)?[\s.-]?)?\d{3,5}[\s.-]?\d{4,5}(?!\d)"
)
_PII_ADDRESS_RE = re.compile(
    r"(?im)^.*\b(?:"
    r"(?:flat|apt|apartment|house|plot|door|street|st\.?|road|rd\.?|avenue|ave\.?|lane|ln\.?|"
    r"drive|dr\.?|boulevard|blvd\.?|nagar|colony|sector|phase|block|pin\s*code|pincode|zip)"
    r")\b.*$"
)
_PII_PIN_ZIP_RE = re.compile(r"\b(?:pin|pincode|zip)\s*[:\-]?\s*\d{5,6}\b", flags=re.IGNORECASE)


def strip_resume_pii(text):
    """
    Removes emails, phone numbers, and street-address-like lines/patterns
    from resume text before storage or local LLM prompts.
    """
    if not text:
        return ""
    cleaned = _PII_EMAIL_RE.sub("[REDACTED_EMAIL]", str(text))
    cleaned = _PII_PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = _PII_ADDRESS_RE.sub("[REDACTED_ADDRESS]", cleaned)
    cleaned = _PII_PIN_ZIP_RE.sub("[REDACTED_ADDRESS]", cleaned)
    return cleaned.strip()


def validate_resume_filename(filename):
    """
    Validates uploaded filename:
    - Rejects path separators or traversal tricks
    - Rejects double extensions (more than one dot in basename)
    - Validates extension against SUPPORTED_RESUME_EXTENSIONS
    Returns normalized lowercase extension (e.g. '.pdf').
    """
    raw = (filename or "").strip()
    if not raw:
        raise ResumeExtractionError("No file was selected.")
    if "/" in raw or "\\" in raw or ".." in raw:
        raise ResumeExtractionError("Invalid filename. Please rename your file and try again.")
    base = os.path.basename(raw)
    if base.startswith(".") or base.count(".") != 1:
        raise ResumeExtractionError(
            "Filenames with missing or multiple extensions are not allowed. "
            "Please use a simple name such as resume.pdf."
        )
    extension = "." + base.rsplit(".", 1)[-1].lower()
    if extension not in SUPPORTED_RESUME_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_RESUME_EXTENSIONS))
        raise ResumeExtractionError(f"Unsupported file format. Use one of: {supported}.")
    return extension


def validate_resume_magic_bytes(data, extension):
    """
    Verifies file content is non-empty and matches the expected file signature
    for the declared extension.
    """
    if not data:
        raise ResumeExtractionError("The uploaded file is empty.")

    if extension == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ResumeExtractionError("The file does not appear to be a valid PDF document.")
        return

    if extension == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            raise ResumeExtractionError("The file does not appear to be a valid DOCX Word document.")
        try:
            with zipfile.ZipFile(BytesIO(data)) as zf:
                names = set(zf.namelist())
                if "[Content_Types].xml" not in names and not any(n.startswith("word/") for n in names):
                    raise ResumeExtractionError("The DOCX file structure is invalid.")
        except ResumeExtractionError:
            raise
        except Exception as exc:
            raise ResumeExtractionError("The DOCX file could not be opened as a valid Word document.") from exc
        return

    if extension == ".rtf":
        if not data.lstrip().startswith(b"{\\rtf"):
            raise ResumeExtractionError("The file does not appear to be a valid RTF document.")
        return

    if extension in {".txt", ".md"}:
        if b"\x00" in data:
            raise ResumeExtractionError("Binary content is not allowed in text or Markdown resumes.")
        decoded = data.decode("utf-8-sig", errors="replace").strip()
        if not decoded:
            raise ResumeExtractionError("The uploaded text file is empty.")
        return

    raise ResumeExtractionError("This resume file format is not supported.")


def save_temp_resume_and_extract(file_storage, upload_dir, max_bytes=None):
    """
    Securely validates an uploaded resume file (filename, double extensions, magic bytes,
    size limit), writes it temporarily to upload_dir with a random UUID filename,
    extracts text using extract_resume_text(), and always deletes the temporary file.
    """
    if file_storage is None or not getattr(file_storage, "filename", ""):
        raise ResumeExtractionError("No resume file was uploaded.")

    extension = validate_resume_filename(file_storage.filename)
    limit = int(max_bytes) if max_bytes is not None else MAX_RESUME_FILE_SIZE
    max_mb = limit / (1024 * 1024)
    size_label = f"{max_mb:.0f} MB" if max_mb >= 1 else f"{limit // 1024} KB"

    try:
        file_storage.stream.seek(0)
        data = file_storage.stream.read(limit + 1)
    except OSError as exc:
        raise ResumeExtractionError("The uploaded file could not be read.") from exc

    if len(data) > limit:
        raise ResumeExtractionError(f"Resume files must be {size_label} or smaller.")

    validate_resume_magic_bytes(data, extension)

    os.makedirs(upload_dir, exist_ok=True)
    temp_name = f"{uuid.uuid4().hex}{extension}"
    temp_path = os.path.join(upload_dir, temp_name)

    try:
        with open(temp_path, "wb") as f:
            f.write(data)
        with open(temp_path, "rb") as f:
            from werkzeug.datastructures import FileStorage
            temp_storage = FileStorage(stream=f, filename=f"upload{extension}")
            return extract_resume_text(file_storage=temp_storage, max_bytes=limit), extension
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def extract_resume_text(file_storage=None, raw_text="", max_bytes=None):
    """Extract text from a supported upload or use text pasted into the form."""
    if file_storage is None or not getattr(file_storage, "filename", ""):
        return (raw_text or "").strip()

    filename = file_storage.filename or ""
    extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in SUPPORTED_RESUME_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_RESUME_EXTENSIONS))
        raise ResumeExtractionError(f"Unsupported file format. Use one of: {supported}.")

    limit = int(max_bytes) if max_bytes is not None else MAX_RESUME_FILE_SIZE
    max_mb = limit / (1024 * 1024)
    size_label = f"{max_mb:.0f} MB" if max_mb >= 1 else f"{limit // 1024} KB"

    try:
        file_storage.stream.seek(0)
        data = file_storage.stream.read(limit + 1)
    except OSError as exc:
        raise ResumeExtractionError("The uploaded file could not be read.") from exc

    if len(data) > limit:
        raise ResumeExtractionError(f"Resume files must be {size_label} or smaller.")

    validate_resume_magic_bytes(data, extension)

    if extension in {".txt", ".md"}:
        return data.decode("utf-8-sig", errors="replace").strip()

    if extension == ".rtf":
        return _extract_rtf_text(data).strip()

    if extension == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ResumeExtractionError(
                "PDF support is unavailable. Install the project's resume-analyzer dependencies."
            ) from exc
        try:
            reader = PdfReader(BytesIO(data), strict=False)
            if reader.is_encrypted:
                raise ResumeExtractionError("Password-protected PDF files are not supported.")
            pages = [page.extract_text() or "" for page in reader.pages]
        except ResumeExtractionError:
            raise
        except Exception as exc:
            raise ResumeExtractionError("The PDF could not be read. Check that it is a valid, text-based PDF.") from exc
        extracted = "\n".join(pages).strip()
        if not extracted:
            raise ResumeExtractionError("No readable text was found in the PDF. Scanned-image PDFs are not supported.")
        return extracted

    if extension == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            raise ResumeExtractionError(
                "DOCX support is unavailable. Install the project's resume-analyzer dependencies."
            ) from exc
        try:
            document = Document(BytesIO(data))
            paragraphs = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
            table_rows = [
                " ".join(cell.text for cell in row.cells)
                for table in document.tables
                for row in table.rows
            ]
        except Exception as exc:
            raise ResumeExtractionError("The DOCX file could not be read. Check that it is a valid Word document.") from exc
        extracted = "\n".join(paragraphs + table_rows).strip()
        if not extracted:
            raise ResumeExtractionError("No readable text was found in the DOCX file.")
        return extracted

    raise ResumeExtractionError("This resume file format is not supported.")


def analyze_resume_text(text):
    """Rule-based resume analysis with a simple 100-point score."""
    cleaned = _normalize_text(text)
    lower_text = cleaned.lower()
    words = re.findall(r"\b[\w\'-]+\b", cleaned)
    word_count = len(words)
    lines = _resume_lines(text)

    found_sections = [
        section_name
        for section_name, pattern in SECTION_PATTERNS.items()
        if any(re.fullmatch(pattern, line, flags=re.IGNORECASE) for line in lines)
    ]

    contact_email = bool(re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, flags=re.IGNORECASE))
    contact_phone = any(
        10 <= len(re.sub(r"\D", "", match.group())) <= 15
        for match in re.finditer(r"\+?\d[\d\s().-]{7,}\d", text)
    )

    found_skills = []
    for skill in COMMON_SKILLS:
        if _contains_skill(lower_text, skill):
            found_skills.append(skill)

    bullet_count = len(re.findall(r"(?m)^\s*(?:[-*•▪◦]|\d+[.)])\s+", text or ""))

    score = sum(SECTION_SCORE_WEIGHTS[section] for section in found_sections)
    score += 8 if contact_email else 0
    score += 7 if contact_phone else 0
    score += min(15, len(found_skills) * 2)
    score += 10 if bullet_count >= 3 else 0
    score += 5 if 150 <= word_count <= 1200 else 2 if word_count > 1200 else 0
    score = max(0, min(100, round(score)))

    strengths = []
    if contact_email:
        strengths.append("Contact information is clearly present.")
    if found_sections:
        strengths.append(f"Section coverage includes: {', '.join(found_sections[:4])}.")
    if found_skills:
        strengths.append(f"Relevant skills detected: {', '.join(found_skills[:5])}.")
    if bullet_count >= 3:
        strengths.append("The resume uses professional bullet points for readability.")
    if not strengths:
        strengths = ["The resume contains text but would benefit from clearer structure and formatting."]

    gaps = []
    missing_sections = [
        section for section in ["summary", "experience", "skills", "projects", "education"]
        if section not in found_sections
    ]
    if missing_sections:
        gaps.append(f"Add a stronger {', '.join(missing_sections[:3])} section to improve clarity.")
    if not contact_email:
        gaps.append("Include a professional email address and personal contact details.")
    if len(found_skills) < 3:
        gaps.append("Add more target-role skills such as Python, SQL, communication, and project experience.")
    if bullet_count < 3:
        gaps.append("Use concise bullet points to highlight impact, responsibilities, and achievements.")
    if not gaps:
        gaps = ["Resume structure is already solid. Focus on tailoring keyword relevance to the target role."]

    if score >= 85:
        headline = "Strong resume"
        narrative = "This resume is well structured and demonstrates clear role-fit signals. It is ready for a strong application profile with a little tailoring."
    elif score >= 70:
        headline = "Good resume"
        narrative = "This resume has a solid base, but a few structural and keyword updates can make it more compelling for recruiters and interviewers."
    elif score >= 50:
        headline = "Needs improvement"
        narrative = "The resume shows potential, but it would be more effective with clearer sectioning, stronger skills coverage, and action-oriented achievements."
    else:
        headline = "Weak resume"
        narrative = "The document needs a more polished structure and stronger evidence of skills, projects, and professional experience."

    return {
        "score": score,
        "headline": headline,
        "summary": narrative,
        "strengths": strengths,
        "gaps": gaps,
        "word_count": word_count,
        "skills_found": found_skills,
        "sections_present": found_sections,
        "has_contact": contact_email or contact_phone,
    }
