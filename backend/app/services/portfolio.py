"""Portfolio scanner: resume upload -> text -> Claude -> structured profile, versioned."""

import base64
import hashlib
import io
import logging

from docx import Document
from pypdf import PdfReader
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.llm import get_llm
from app.models import ResumeVersion
from app.prompts import PORTFOLIO_SYSTEM, Profile

log = logging.getLogger(__name__)

ALLOWED = {".pdf", ".docx", ".txt", ".md"}
MAX_BYTES = 10 * 1024 * 1024


class ResumeError(ValueError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED:
        raise ResumeError(f"Unsupported file type {ext!r}; use PDF, DOCX, TXT or MD")
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        # Hyperlinks in PDFs often aren't in the text layer; pull URI annotations too.
        uris = []
        for page in reader.pages:
            for annot in page.get("/Annots") or []:
                obj = annot.get_object()
                uri = (obj.get("/A") or {}).get("/URI")
                if uri:
                    uris.append(str(uri))
        if uris:
            text += "\n\nLinks found in document:\n" + "\n".join(dict.fromkeys(uris))
        return text
    if ext == ".docx":
        doc = Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs]
        for rel in doc.part.rels.values():
            if "hyperlink" in rel.reltype:
                parts.append(rel.target_ref)
        return "\n".join(parts)
    return data.decode("utf-8", errors="replace")


def scan_resume(db: Session, filename: str, data: bytes, activate: bool = True) -> ResumeVersion:
    if len(data) > MAX_BYTES:
        raise ResumeError("File larger than 10 MB")
    digest = hashlib.sha256(data).hexdigest()
    existing = db.scalar(select(ResumeVersion).where(ResumeVersion.sha256 == digest))
    if existing:
        if activate:
            set_active(db, existing.id)
        return existing

    text = extract_text(filename, data)
    if len(text.strip()) < 200 and not filename.lower().endswith(".pdf"):
        raise ResumeError("Could not read enough text from the resume")

    if filename.lower().endswith(".pdf"):
        # Send the PDF itself so Claude sees layout; include the extracted links as text.
        content = [
            {
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": base64.standard_b64encode(data).decode(),
                },
            },
            {"type": "text", "text": "Extract the profile. Extracted text layer (for links):\n" + text[-3000:]},
        ]
    else:
        content = f"Resume:\n\n{text}"

    profile = get_llm().parse(Profile, system=PORTFOLIO_SYSTEM, content=content, effort="medium")
    rv = ResumeVersion(
        filename=filename, sha256=digest, raw_text=text, profile=profile.model_dump(), is_active=False
    )
    db.add(rv)
    db.flush()
    if activate:
        set_active(db, rv.id)
    db.commit()
    log.info("Scanned resume %s -> %d projects", filename, len(profile.projects))
    return rv


def set_active(db: Session, resume_id: int) -> None:
    db.execute(update(ResumeVersion).values(is_active=False))
    db.execute(update(ResumeVersion).where(ResumeVersion.id == resume_id).values(is_active=True))
    db.commit()


def get_active(db: Session) -> ResumeVersion | None:
    return db.scalar(select(ResumeVersion).where(ResumeVersion.is_active.is_(True)))


def profile_corpus(rv: ResumeVersion) -> str:
    """All text the profile is grounded in - used by the fabrication check."""
    import json

    return rv.raw_text + "\n" + json.dumps(rv.profile)


def profile_links(profile: dict) -> list[str]:
    return [link["url"] for link in profile.get("links", []) if link.get("url")]
