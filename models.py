"""Database models for EventSync."""
import re
import secrets
from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, UniqueConstraint
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I to avoid misreads
NO_CODE_EXPIRY = datetime.max


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt):
    return dt.isoformat(timespec="seconds") + "Z" if dt else None


class User(db.Model):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('participant','checker','organizer','admin')", name="ck_user_role"),)
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="participant")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)


class Event(db.Model):
    __tablename__ = "events"
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False, index=True)
    venue = db.Column(db.String(120), nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    sessions = db.relationship("WorkshopSession", backref="event", order_by="WorkshopSession.starts_at",
                               cascade="all, delete-orphan")


class WorkshopSession(db.Model):
    __tablename__ = "workshop_sessions"
    __table_args__ = (CheckConstraint("capacity > 0", name="ck_capacity_positive"),
                      CheckConstraint("status IN ('open','closed')", name="ck_session_status"))
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id"), nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    starts_at = db.Column(db.DateTime, nullable=False, index=True)
    capacity = db.Column(db.BigInteger, nullable=False)
    status = db.Column(db.String(10), nullable=False, default="open")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Registration(db.Model):
    """One seat. UNIQUE(session, user) stops double registration."""
    __tablename__ = "registrations"
    __table_args__ = (UniqueConstraint("session_id", "user_id", name="uq_reg_session_user"),)
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("workshop_sessions.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    user = db.relationship("User")
    workshop = db.relationship("WorkshopSession", backref="registrations")


class ParticipantCode(db.Model):
    """A check-in token stays valid until it is revoked or replaced."""
    __tablename__ = "participant_codes"
    id = db.Column(db.Integer, primary_key=True)
    registration_id = db.Column(db.Integer, db.ForeignKey("registrations.id"), nullable=False, index=True)
    code = db.Column(db.String(9), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)  # Legacy schema field; codes do not expire.
    revoked = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    registration = db.relationship("Registration", backref=db.backref("codes", order_by="ParticipantCode.id.desc()"))

    @property
    def state(self):
        return "revoked" if self.revoked else "active"


class Checkin(db.Model):
    """UNIQUE(registration_id) is the guarantee that nobody is counted twice."""
    __tablename__ = "checkins"
    id = db.Column(db.Integer, primary_key=True)
    registration_id = db.Column(db.Integer, db.ForeignKey("registrations.id"), unique=True, nullable=False)
    code_id = db.Column(db.Integer, db.ForeignKey("participant_codes.id"), nullable=False)
    checker_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    registration = db.relationship("Registration", backref=db.backref("checkin", uselist=False))
    checker = db.relationship("User")


class AuditEntry(db.Model):
    __tablename__ = "audit_entries"
    id = db.Column(db.Integer, primary_key=True)
    ts = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    action = db.Column(db.String(30), nullable=False)
    entity = db.Column(db.String(30), nullable=False)
    entity_id = db.Column(db.Integer)
    old_state = db.Column(db.String(30))
    new_state = db.Column(db.String(30))
    result = db.Column(db.String(30), nullable=False)
    detail = db.Column(db.String(200))
    actor = db.relationship("User")


def normalize_code(raw):
    c = re.sub(r"[^A-Z0-9]", "", (raw or "").upper())
    return c[:4] + "-" + c[4:] if len(c) == 8 else c


def unique_code():
    while True:
        c = "".join(secrets.choice(ALPHABET) for _ in range(8))
        c = c[:4] + "-" + c[4:]
        if not ParticipantCode.query.filter_by(code=c).first():
            return c
