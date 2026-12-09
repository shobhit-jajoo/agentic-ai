"""Database schema.

Chain: companies -> contacts -> drafts -> emails_sent -> replies.
Plus: suppressions, resume_versions, api_usage, source_articles.
"""

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# ---- status vocabularies (plain strings keep migrations simple) ----
class CompanyStatus:
    NEW = "new"  # discovered, not yet filtered
    REJECTED = "rejected"  # filter: not a fit
    QUALIFIED = "qualified"  # filter: fit
    RESEARCHED = "researched"
    CONTACTS_FOUND = "contacts_found"
    NO_CONTACTS = "no_contacts"
    ARCHIVED = "archived"
    ERROR = "error"


class ContactStatus:
    NEW = "new"
    SENT = "sent"
    REPLIED = "replied"
    INTERVIEW = "interview"
    REJECTED = "rejected"
    BOUNCED = "bounced"
    DO_NOT_CONTACT = "do_not_contact"


class Deliverability:
    VALID = "valid"
    LIKELY = "likely"
    UNVERIFIED = "unverified"
    INVALID = "invalid"


class DraftStatus:
    PENDING = "pending_review"
    APPROVED = "approved"
    SKIPPED = "skipped"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"


class Company(TimestampMixin, Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    domain: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)
    website: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(300))

    source: Mapped[str] = mapped_column(String(50))  # inc42 | entrackr | yc | manual
    source_url: Mapped[str | None] = mapped_column(String(1000))
    source_meta: Mapped[dict | None] = mapped_column(JSON)
    funding_stage: Mapped[str | None] = mapped_column(String(50))
    funding_amount: Mapped[str | None] = mapped_column(String(100))
    funding_date: Mapped[date | None] = mapped_column(Date)
    investors: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(30), default=CompanyStatus.NEW, index=True)
    filter_fit: Mapped[bool | None] = mapped_column(Boolean)
    filter_reason: Mapped[str | None] = mapped_column(Text)
    research: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)

    contacts: Mapped[list["Contact"]] = relationship(back_populates="company")


class Contact(TimestampMixin, Base):
    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    full_name: Mapped[str | None] = mapped_column(String(200))
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    title: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(30), default="other")  # founder|cto|eng_manager|other
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    email_source: Mapped[str] = mapped_column(String(30))  # website|hunter|apollo|pattern|manual
    deliverability: Mapped[str] = mapped_column(String(20), default=Deliverability.UNVERIFIED)
    verification_detail: Mapped[dict | None] = mapped_column(JSON)
    confidence: Mapped[int | None] = mapped_column(Integer)
    linkedin_url: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(30), default=ContactStatus.NEW, index=True)
    notes: Mapped[str | None] = mapped_column(Text)

    company: Mapped[Company] = relationship(back_populates="contacts")
    drafts: Mapped[list["Draft"]] = relationship(back_populates="contact")


class Draft(TimestampMixin, Base):
    __tablename__ = "drafts"
    __table_args__ = (UniqueConstraint("contact_id", "kind", name="uq_draft_contact_kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="initial")  # initial | followup
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    linkedin_note: Mapped[str | None] = mapped_column(Text)
    project_used: Mapped[str | None] = mapped_column(String(300))
    facts_used: Mapped[list | None] = mapped_column(JSON)
    warnings: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default=DraftStatus.PENDING, index=True)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    force_unverified: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resume_version_id: Mapped[int | None] = mapped_column(ForeignKey("resume_versions.id"))
    error: Mapped[str | None] = mapped_column(Text)

    contact: Mapped[Contact] = relationship(back_populates="drafts")
    email_sent: Mapped["EmailSent | None"] = relationship(back_populates="draft")


class EmailSent(Base):
    __tablename__ = "emails_sent"

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), unique=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    to_email: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(300))
    gmail_message_id: Mapped[str] = mapped_column(String(100), unique=True)
    gmail_thread_id: Mapped[str] = mapped_column(String(100), index=True)
    rfc_message_id: Mapped[str | None] = mapped_column(String(500))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    draft: Mapped[Draft] = relationship(back_populates="email_sent")
    replies: Mapped[list["Reply"]] = relationship(back_populates="email_sent")


class Reply(Base):
    __tablename__ = "replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    email_sent_id: Mapped[int] = mapped_column(ForeignKey("emails_sent.id"), index=True)
    gmail_message_id: Mapped[str] = mapped_column(String(100), unique=True)
    from_email: Mapped[str | None] = mapped_column(String(320))
    snippet: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # interested|interview|rejection|unsubscribe|out_of_office|bounce|other
    classification: Mapped[str | None] = mapped_column(String(30))

    email_sent: Mapped[EmailSent] = relationship(back_populates="replies")


class Suppression(Base):
    __tablename__ = "suppressions"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True)
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    reason: Mapped[str] = mapped_column(String(50))  # unsubscribe|rejection|bounce|manual
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ResumeVersion(Base):
    __tablename__ = "resume_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    raw_text: Mapped[str] = mapped_column(Text)
    file_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)  # attached to every email
    profile: Mapped[dict] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiUsage(Base):
    __tablename__ = "api_usage"
    __table_args__ = (UniqueConstraint("provider", "operation", "period", name="uq_usage"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(30))
    operation: Mapped[str] = mapped_column(String(50))
    period: Mapped[str] = mapped_column(String(7))  # YYYY-MM
    count: Mapped[int] = mapped_column(Integer, default=0)
    disabled_reason: Mapped[str | None] = mapped_column(Text)


class SourceArticle(Base):
    __tablename__ = "source_articles"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(50))
    url: Mapped[str] = mapped_column(String(1000), unique=True)
    title: Mapped[str | None] = mapped_column(String(1000))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    companies_found: Mapped[int] = mapped_column(Integer, default=0)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
