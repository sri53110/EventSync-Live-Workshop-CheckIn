"""EventSync - Live Workshop Check-In (Flask)."""
import hmac
import logging
import os
import re
import secrets
from datetime import datetime
from functools import wraps

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import event as sa_event
from sqlalchemy import func, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from werkzeug.exceptions import HTTPException

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

from models import (AuditEntry, Checkin, Event, ParticipantCode, Registration, User, WorkshopSession,
                    NO_CODE_EXPIRY, db, iso, normalize_code, unique_code, utcnow)

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")
MAX_SESSION_CAPACITY = 5_235_466_885
EVENT_PAGE_SIZE = 24
SESSION_PAGE_SIZE = 50
ORGANIZER_EVENT_PAGE_SIZE = 30
# result -> (HTTP status, message shown to the volunteer)
RESULTS = {
    "accepted": (201, "Checked in."),
    "duplicate": (200, "Already checked in. The count did not change."),
    "revoked": (410, "This code was replaced or revoked. Ask for the latest code."),
    "invalid_code": (404, "Code not recognised. Check the characters and try again."),
    "wrong_session": (409, "This code belongs to a different session."),
    "session_closed": (409, "Check-in is closed for this session."),
    "bad_session": (404, "Unknown session."),
}
TITLES = {400: "Request problem", 403: "Permission denied", 404: "Page not found", 405: "Method not allowed",
          413: "Request too large"}
MESSAGES = {403: "Your role does not allow this action.", 404: "That page does not exist.",
            405: "That action is not available here."}


@sa_event.listens_for(Engine, "connect")
def _sqlite_pragmas(conn, _record):
    if conn.__class__.__module__.startswith("sqlite3"):
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=10000")
        cur.close()


def clean(value, lo, hi):
    value = (value or "").strip()
    return value if lo <= len(value) <= hi else None


def audit(action, entity, entity_id, old, new, result, detail=None, actor=None):
    actor = actor or g.get("user")
    db.session.add(AuditEntry(actor_id=actor.id if actor else None, action=action, entity=entity,
                              entity_id=entity_id, old_state=old, new_state=new, result=result,
                              detail=(detail or "")[:200]))


def is_blocked_demo_user(user):
    if not user:
        return False
    blocked = {
        x.strip().lower()
        for x in os.environ.get(
            "BLOCKED_DEMO_EMAILS",
            "organizer@eventsync.example"
        ).split(",")
        if x.strip()
    }
    return user.email.strip().lower() in blocked


def bootstrap_admin_organizer_accounts(admin_password, organizer_password):
    if not (8 <= len(admin_password) <= 128 and
            8 <= len(organizer_password) <= 128):
        raise RuntimeError("Admin/Organizer passwords must be 8-128 characters.")

    db.session.execute(text("""
        CREATE TABLE IF NOT EXISTS eventsync_bootstrap_flags (
            flag VARCHAR(80) PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """))
    flag = "new_admin_organizer_accounts_v1"
    initialized = db.session.execute(
        text("SELECT flag FROM eventsync_bootstrap_flags WHERE flag = :flag"),
        {"flag": flag}
    ).first()
    if initialized:
        db.session.rollback()
        return False

    accounts = [
        ("Admin", "admin.new@eventsync.example", "admin", admin_password),
        ("Organizer", "organizer.new@eventsync.example", "organizer", organizer_password),
    ]
    emails = [email for _, email, _, _ in accounts]
    existing = User.query.filter(User.email.in_(emails)).all()
    if existing:
        db.session.rollback()
        raise RuntimeError(
            "Cannot bootstrap Admin/Organizer accounts because a requested email "
            "already exists; refusing to overwrite it."
        )

    for name, email, role, password in accounts:
        user = User(name=name, email=email, role=role)
        user.set_password(password)
        db.session.add(user)

    db.session.execute(
        text("INSERT INTO eventsync_bootstrap_flags (flag) VALUES (:flag)"),
        {"flag": flag}
    )
    db.session.commit()
    return True


def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    return jsonify(ok=False, error="Sign in required."), 401
                return redirect(url_for("login", next=request.path))

            if is_blocked_demo_user(g.user):
                session.clear()
                abort(403)

            if g.user.role not in roles:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def create_app(test_config=None):
    app = Flask(__name__)
    root = os.path.abspath(os.path.dirname(__file__))
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=os.environ.get("DATABASE_URL") or "sqlite:///" + os.path.join(root, "instance", "eventsync.db"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",
        MAX_CONTENT_LENGTH=32 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(os.path.join(root, "instance"), exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db.init_app(app)
    with app.app_context():
        db.create_all()
        if db.engine.dialect.name == "postgresql":
            capacity_type = db.session.execute(text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'workshop_sessions' AND column_name = 'capacity'"
            )).scalar()
            if capacity_type == "integer":
                db.session.rollback()
                with db.engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE workshop_sessions "
                        "ALTER COLUMN capacity TYPE BIGINT"
                    ))
        if app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
            row = db.session.execute(text(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
            )).first()
            if row and "role IN ('participant','checker','organizer')" in (row[0] or ""):
                with db.engine.begin() as conn:
                    conn.execute(text("PRAGMA foreign_keys=OFF"))
                    conn.execute(text("PRAGMA legacy_alter_table=ON"))
                    conn.execute(text("DROP INDEX IF EXISTS ix_users_email"))
                    conn.execute(text("ALTER TABLE users RENAME TO users_old_role"))
                    conn.execute(text(
                        "CREATE TABLE users ("
                        "id INTEGER NOT NULL PRIMARY KEY,"
                        "name VARCHAR(80) NOT NULL,"
                        "email VARCHAR(120) NOT NULL,"
                        "password_hash VARCHAR(255) NOT NULL,"
                        "role VARCHAR(20) NOT NULL,"
                        "created_at DATETIME NOT NULL,"
                        "CONSTRAINT ck_user_role CHECK "
                        "(role IN ('participant','checker','organizer','admin'))"
                        ")"
                    ))
                    conn.execute(text(
                        "INSERT INTO users (id,name,email,password_hash,role,created_at) "
                        "SELECT id,name,email,password_hash,role,created_at "
                        "FROM users_old_role"
                    ))
                    conn.execute(text("CREATE UNIQUE INDEX ix_users_email ON users(email)"))
                    conn.execute(text("DROP TABLE users_old_role"))
                    conn.execute(text("PRAGMA legacy_alter_table=OFF"))
                    conn.execute(text("PRAGMA foreign_keys=ON"))
        with db.engine.begin() as conn:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_title ON events(title)"))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_workshop_sessions_starts_at "
                "ON workshop_sessions(starts_at)"
            ))

        admin_password = os.environ.get("EVENTSYNC_ADMIN_PASSWORD")
        organizer_password = os.environ.get("EVENTSYNC_ORGANIZER_PASSWORD")
        if not test_config and (admin_password is not None or organizer_password is not None):
            if admin_password is None or organizer_password is None:
                raise RuntimeError(
                    "Set both EVENTSYNC_ADMIN_PASSWORD and "
                    "EVENTSYNC_ORGANIZER_PASSWORD to bootstrap login accounts."
                )
            if bootstrap_admin_organizer_accounts(admin_password, organizer_password):
                app.logger.info("New Admin and Organizer accounts initialized.")

    # ------------------------------------------------------------------ plumbing
    @app.before_request
    def _load():
        if request.endpoint == "static":
            return
        g.user = None
        uid = session.get("uid")
        if uid:
            g.user = db.session.get(User, uid)
            if not g.user:
                session.clear()
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        if request.method == "POST":
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            if not hmac.compare_digest(sent.encode(), session["csrf"].encode()):
                abort(400, "Your page expired. Reload it and try again.")

    @app.after_request
    def _headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' "
            "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; frame-ancestors 'none'")
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def _ctx():
        return {"csrf_token": session.get("csrf", ""), "user": g.get("user"),
                "max_session_capacity": MAX_SESSION_CAPACITY}

    @app.template_filter("dt")
    def _dt(v):
        return v.strftime("%a %d %b, %H:%M") if v else "-"

    @app.template_filter("iso")
    def _iso(v):
        return iso(v) or ""

    @app.errorhandler(Exception)
    def _handle(e):
        if isinstance(e, HTTPException):
            code = e.code or 500
            desc = e.description if code == 400 else MESSAGES.get(code, e.description)
        else:
            app.logger.exception("Unhandled error on %s %s", request.method, request.path)
            db.session.rollback()
            code, desc = 500, "Something went wrong on our side. It has been logged; please try again."
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error=desc), code
        return render_template("error.html", code=code, title=TITLES.get(code, "Something went wrong"), desc=desc), code

    def start_session(u):
        session.clear()
        session["uid"] = u.id
        session["csrf"] = secrets.token_hex(16)

    # --------------------------------------------------------------------- public
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        db.session.execute(text("SELECT 1"))
        return jsonify(status="ok")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        errors = []
        if request.method == "POST":
            name = clean(request.form.get("name"), 2, 80)
            email = (request.form.get("email") or "").strip().lower()
            pw = request.form.get("password") or ""
            if not name:
                errors.append("Enter your name (2 to 80 characters).")
            if not EMAIL_RE.match(email) or len(email) > 120:
                errors.append("Enter a valid email address.")
            if not 8 <= len(pw) <= 128:
                errors.append("Choose a password of 8 to 128 characters.")
            if not errors and User.query.filter_by(email=email).first():
                errors.append("That email is already registered. Sign in instead.")
            if not errors:
                u = User(name=name, email=email, role="participant")
                u.set_password(pw)
                db.session.add(u)
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    errors.append("That email is already registered. Sign in instead.")
                else:
                    start_session(u)
                    flash("Account created. Pick a workshop to get your code.", "ok")
                    return redirect(url_for("dashboard"))
        return render_template("auth.html", mode="register", errors=errors, form=request.form), (400 if errors else 200)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        errors = []
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            u = User.query.filter_by(email=email).first()

            if (
                u
                and u.check_password(request.form.get("password") or "")
                and not is_blocked_demo_user(u)
            ):
                start_session(u)
                nxt = request.args.get("next", "")
                if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
                    nxt = url_for("dashboard")
                return redirect(nxt)

            app.logger.warning("Failed sign-in for %s", email[:60])
            errors.append("Email or password is incorrect.")

        return render_template(
            "auth.html", mode="login",
            errors=errors, form=request.form
        ), (401 if errors else 200)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.get("/dashboard")
    @role_required("participant", "checker", "organizer", "admin")
    def dashboard():
        return redirect(url_for({
            "participant": "my_sessions",
            "checker": "kiosk",
            "organizer": "organizer",
            "admin": "admin_panel",
        }[g.user.role]))

    @app.get("/events")
    def events():
        q = request.args.get("q", "").strip()[:60]
        page = max(request.args.get("page", 1, type=int), 1)
        sessions = select(WorkshopSession).order_by(WorkshopSession.starts_at, WorkshopSession.id)
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sessions = sessions.join(Event, Event.id == WorkshopSession.event_id).where(
                or_(WorkshopSession.title.ilike(like, escape="\\"),
                    Event.title.ilike(like, escape="\\"),
                    Event.venue.ilike(like, escape="\\"))
            )
        pagination = db.paginate(sessions, page=page, per_page=EVENT_PAGE_SIZE, error_out=False)
        session_ids = [ws.id for ws in pagination.items]
        taken = dict(db.session.query(Registration.session_id, func.count(Registration.id))
                     .filter(Registration.session_id.in_(session_ids))
                     .group_by(Registration.session_id).all()) if session_ids else {}
        mine = set()
        if g.user and g.user.role == "participant":
            mine = {r.session_id for r in Registration.query.filter_by(user_id=g.user.id)
                    .filter(Registration.session_id.in_(session_ids)).all()}
        cards = [dict(ws=ws, taken=taken.get(ws.id, 0), already_booked=ws.id in mine)
                 for ws in pagination.items]
        return render_template("events.html", cards=cards, query=q, pagination=pagination)

    def session_selector_page(selected_id=None, page=1):
        sessions = select(WorkshopSession).order_by(WorkshopSession.starts_at, WorkshopSession.id)
        if selected_id:
            sessions = sessions.where(WorkshopSession.id == selected_id)
        return db.paginate(sessions, page=page, per_page=SESSION_PAGE_SIZE, error_out=False)

    # ---------------------------------------------------------------- participant
    @app.get("/my")
    @role_required("participant")
    def my_sessions():
        taken = dict(db.session.query(Registration.session_id, func.count(Registration.id))
                     .group_by(Registration.session_id).all())
        page = max(request.args.get("page", 1, type=int), 1)
        pagination = db.paginate(
            select(WorkshopSession).order_by(WorkshopSession.starts_at, WorkshopSession.id),
            page=page, per_page=EVENT_PAGE_SIZE, error_out=False)
        mine = {r.session_id: r for r in Registration.query.filter_by(user_id=g.user.id)
                .filter(Registration.session_id.in_([ws.id for ws in pagination.items])).all()} if pagination.items else {}
        cards = []
        for ws in pagination.items:
            reg = mine.get(ws.id)
            code = next((c for c in reg.codes if not c.revoked), None) if reg else None
            cards.append(dict(ws=ws, taken=taken.get(ws.id, 0), reg=reg, code=code))
        return render_template("my.html", cards=cards, pagination=pagination)

    @app.post("/sessions/<int:sid>/join")
    @role_required("participant")
    def join(sid):
        ws = db.get_or_404(WorkshopSession, sid)
        if ws.status != "open":
            flash("This session is closed.", "error")
            return redirect(url_for("my_sessions"))
        if not Registration.query.filter_by(session_id=sid, user_id=g.user.id).first():
            try:
                # Capacity is enforced by the database in one atomic statement (no read-then-write gap).
                res = db.session.execute(text(
                    "INSERT INTO registrations (session_id, user_id, created_at) "
                    "SELECT :s, :u, CURRENT_TIMESTAMP WHERE "
                    "(SELECT COUNT(*) FROM registrations WHERE session_id = :s) < "
                    "(SELECT capacity FROM workshop_sessions WHERE id = :s)"), {"s": sid, "u": g.user.id})
                if res.rowcount == 0:
                    db.session.rollback()
                    audit("register", "session", sid, "none", "none", "session_full")
                    db.session.commit()
                    flash("Sorry, that session is full.", "error")
                    return redirect(url_for("my_sessions"))
                reg = Registration.query.filter_by(session_id=sid, user_id=g.user.id).one()
                db.session.add(ParticipantCode(registration_id=reg.id, code=unique_code(),
                                               expires_at=NO_CODE_EXPIRY))
                audit("register", "registration", reg.id, "none", "registered", "accepted", f"session {sid}")
                db.session.commit()
            except IntegrityError:
                db.session.rollback()  # lost a race with ourselves: already registered, which is fine
        flash("You have a seat. Show your code at the door.", "ok")
        return redirect(url_for("my_sessions"))

    @app.post("/registrations/<int:rid>/reissue")
    @role_required("participant")
    def reissue(rid):
        reg = db.get_or_404(Registration, rid)
        if reg.user_id != g.user.id:
            abort(403)
        if reg.checkin:
            flash("You are already checked in; no new code is needed.", "error")
            return redirect(url_for("my_sessions"))
        for c in reg.codes:
            if not c.revoked:
                c.revoked = True
        db.session.add(ParticipantCode(registration_id=reg.id, code=unique_code(),
                                       expires_at=NO_CODE_EXPIRY))
        audit("reissue_code", "registration", reg.id, "code_active", "code_replaced", "accepted")
        db.session.commit()
        flash("Your new code is ready. The old one no longer works.", "ok")
        return redirect(url_for("my_sessions"))

    # ------------------------------------------------------------ check-in (core)
    def process_checkin(sid, raw, actor):
        code = normalize_code(raw)

        def done(result, reg=None, ci=None, old="registered", new=None):
            audit("checkin", "registration", reg.id if reg else None, old, new or old, result, f"session {sid}", actor)
            db.session.commit()
            http, msg = RESULTS[result]
            body = {"ok": result in ("accepted", "duplicate"), "result": result, "message": msg}
            if reg:
                body["participant"] = reg.user.name
            if ci:
                body["checked_in_at"] = iso(ci.created_at)
            return body, http

        ws = db.session.get(WorkshopSession, sid)
        if not ws:
            return done("bad_session")
        pc = ParticipantCode.query.filter_by(code=code).first()
        if not pc:
            return done("invalid_code")
        reg = pc.registration
        if reg.session_id != sid:
            return done("wrong_session")
        if reg.checkin:  # idempotent: repeat scans never count twice
            return done("duplicate", reg, reg.checkin, "checked_in", "checked_in")
        if ws.status != "open":
            return done("session_closed", reg)
        if pc.revoked:
            return done("revoked", reg)
        try:
            ci = Checkin(registration_id=reg.id, code_id=pc.id, checker_id=actor.id)
            db.session.add(ci)
            db.session.flush()  # UNIQUE(registration_id) decides the winner of any race
            audit("checkin", "registration", reg.id, "registered", "checked_in", "accepted", f"session {sid}", actor)
            db.session.commit()
            return {"ok": True, "result": "accepted", "message": RESULTS["accepted"][1],
                    "participant": reg.user.name, "checked_in_at": iso(ci.created_at)}, 201
        except (IntegrityError, OperationalError):
            db.session.rollback()
            ci = Checkin.query.filter_by(registration_id=reg.id).first()
            if ci:
                return done("duplicate", ci.registration, ci, "checked_in", "checked_in")
            raise

    @app.post("/api/checkin")
    @role_required("checker", "organizer", "admin")
    def api_checkin():
        data = request.get_json(silent=True) or {}
        try:
            sid = int(data.get("session_id"))
        except (TypeError, ValueError):
            return jsonify(ok=False, result="bad_request", message="Choose a session first."), 400
        body, http = process_checkin(sid, str(data.get("code", ""))[:20], g.user)
        return jsonify(body), http

    @app.get("/kiosk")
    @role_required("checker", "organizer", "admin")
    def kiosk():
        selected = request.args.get("session_id", type=int)
        page = max(request.args.get("page", 1, type=int), 1)
        pagination = session_selector_page(selected, page)
        return render_template("kiosk.html", sessions=pagination.items, session_pagination=pagination,
                               selected=selected, fixed_status="checked_in", limit=8)

    @app.get("/live")
    @role_required("checker", "organizer", "admin")
    def live():
        selected = request.args.get("session_id", type=int)
        page = max(request.args.get("page", 1, type=int), 1)
        pagination = session_selector_page(selected, page)
        return render_template("live.html", sessions=pagination.items, session_pagination=pagination,
                               selected=selected)

    @app.get("/api/live")
    @role_required("checker", "organizer", "admin")
    def api_live():
        sid = request.args.get("session_id", type=int)
        q = request.args.get("q", "").strip()[:60]
        status = request.args.get("status", "all")
        limit = min(max(request.args.get("limit", 100, type=int), 1), 200)
        session_page = max(request.args.get("session_page", 1, type=int), 1)
        is_org = g.user.role in ("organizer", "admin")
        regs = dict(db.session.query(Registration.session_id, func.count(Registration.id))
                    .group_by(Registration.session_id).all())
        chk = dict(db.session.query(Registration.session_id, func.count(Checkin.id))
                   .join(Checkin, Checkin.registration_id == Registration.id)
                   .group_by(Registration.session_id).all())
        session_query = select(WorkshopSession).order_by(WorkshopSession.starts_at, WorkshopSession.id)
        if sid:
            session_query = session_query.where(WorkshopSession.id == sid)
        session_pagination = db.paginate(
            session_query, page=1 if sid else session_page,
            per_page=SESSION_PAGE_SIZE, error_out=False, count=False)
        all_sessions = session_pagination.items
        sessions = [dict(id=s.id, title=s.title, capacity=s.capacity, status=s.status,
                         registered=regs.get(s.id, 0), checked_in=chk.get(s.id, 0)) for s in all_sessions]
        rq = (db.session.query(Registration, User, Checkin, WorkshopSession)
              .join(User, User.id == Registration.user_id)
              .outerjoin(Checkin, Checkin.registration_id == Registration.id)
              .join(WorkshopSession, WorkshopSession.id == Registration.session_id))
        if sid:
            rq = rq.filter(Registration.session_id == sid)
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            cols = [User.name.ilike(like, escape="\\")] + ([User.email.ilike(like, escape="\\")] if is_org else [])
            rq = rq.filter(or_(*cols))
        if status == "checked_in":
            rq = rq.filter(Checkin.id.isnot(None))
        elif status == "pending":
            rq = rq.filter(Checkin.id.is_(None))
        rows = []
        for r, u, c, ws in rq.order_by(Checkin.id.is_(None), Checkin.created_at.desc(), User.name).limit(limit):
            row = dict(registration_id=r.id, name=u.name, session_id=r.session_id, session=ws.title,
                       status="checked_in" if c else "registered", checked_in_at=iso(c.created_at) if c else None)
            if is_org:
                row["email"] = u.email
                row["code_state"] = next((x.state for x in r.codes if not x.revoked), "revoked")
            rows.append(row)
        return jsonify(ok=True, server_time=iso(utcnow()), sessions=sessions, rows=rows,
                       totals=dict(registered=sum(regs.values()), checked_in=sum(chk.values())))

    # ------------------------------------------------------------------ organizer
    @app.get("/organizer")
    @role_required("organizer", "admin")
    def organizer():
        counts = dict(db.session.query(Registration.session_id, func.count(Registration.id))
                      .group_by(Registration.session_id).all())
        page = max(request.args.get("page", 1, type=int), 1)
        pagination = db.paginate(
            select(Event).order_by(Event.id.desc()),
            page=page, per_page=ORGANIZER_EVENT_PAGE_SIZE, error_out=False)
        return render_template("organizer.html", events=pagination.items, event_pagination=pagination,
                               counts=counts)

    @app.post("/organizer/events")
    @role_required("organizer", "admin")
    def create_event():
        title, venue = clean(request.form.get("title"), 3, 120), clean(request.form.get("venue"), 2, 120)
        if not (title and venue):
            flash("Give the event a title (3 to 120 characters) and a venue.", "error")
        else:
            ev = Event(title=title, venue=venue, created_by=g.user.id)
            db.session.add(ev)
            db.session.flush()
            audit("create_event", "event", ev.id, "none", "created", "accepted")
            db.session.commit()
            flash("Event created. Add its first session below.", "ok")
        return redirect(url_for("organizer"))

    def session_form():
        title = clean(request.form.get("title"), 3, 120)
        try:
            starts = datetime.strptime(request.form.get("starts_at", ""), "%Y-%m-%dT%H:%M")
        except ValueError:
            starts = None
        try:
            cap = int(request.form.get("capacity", ""))
        except ValueError:
            cap = 0
        err = None
        if not title:
            err = "Session title must be 3 to 120 characters."
        elif not starts:
            err = "Pick a valid start time."
        elif not 1 <= cap <= MAX_SESSION_CAPACITY:
            err = f"Capacity must be between 1 and {MAX_SESSION_CAPACITY:,}."
        return title, starts, cap, err

    @app.post("/organizer/events/<int:eid>/sessions")
    @role_required("organizer", "admin")
    def create_session(eid):
        ev = db.get_or_404(Event, eid)
        title, starts, cap, err = session_form()
        if err:
            flash(err, "error")
        else:
            ws = WorkshopSession(event_id=ev.id, title=title, starts_at=starts, capacity=cap)
            db.session.add(ws)
            db.session.flush()
            audit("create_session", "session", ws.id, "none", "open", "accepted")
            db.session.commit()
            flash("Session added and open for registration.", "ok")
        return redirect(url_for("organizer"))

    @app.post("/organizer/sessions/<int:sid>/update")
    @role_required("organizer", "admin")
    def update_session(sid):
        ws = db.get_or_404(WorkshopSession, sid)
        title, starts, cap, err = session_form()
        taken = Registration.query.filter_by(session_id=sid).count()
        if not err and cap < taken:
            err = f"Capacity cannot be lower than the {taken} seats already taken."
        if err:
            audit("update_session", "session", sid, "unchanged", "unchanged", "rejected", err)
            db.session.commit()
            flash(err, "error")
        else:
            old = f"cap {ws.capacity}"
            ws.title, ws.starts_at, ws.capacity = title, starts, cap
            audit("update_session", "session", sid, old, f"cap {cap}", "accepted")
            db.session.commit()
            flash("Session saved.", "ok")
        return redirect(url_for("organizer"))

    @app.post("/organizer/sessions/<int:sid>/toggle")
    @role_required("organizer", "admin")
    def toggle_session(sid):
        ws = db.get_or_404(WorkshopSession, sid)
        old, ws.status = ws.status, ("closed" if ws.status == "open" else "open")
        audit("toggle_session", "session", sid, old, ws.status, "accepted")
        db.session.commit()
        flash(f"Session is now {ws.status}.", "ok")
        return redirect(url_for("organizer"))

    @app.post("/organizer/registrations/<int:rid>/revoke")
    @role_required("organizer", "admin")
    def revoke_codes(rid):
        reg = db.get_or_404(Registration, rid)
        active = [c for c in reg.codes if c.state == "active"]
        if reg.checkin or not active:
            flash("Nothing to revoke: already checked in or no active code.", "error")
        else:
            for c in active:
                c.revoked = True
            audit("revoke_code", "registration", rid, "code_active", "revoked", "accepted")
            db.session.commit()
            flash("Code revoked. The participant can request a new one.", "ok")
        return redirect(request.referrer or url_for("live"))

    @app.get("/admin")
    @role_required("admin")
    def admin_panel():
        users = User.query.order_by(User.role, User.name).all()
        totals = {
            role: User.query.filter_by(role=role).count()
            for role in ("admin", "organizer", "checker", "participant")
        }
        return render_template("admin.html", users=users, totals=totals)

    @app.post("/admin/users/<int:uid>/role")
    @role_required("admin")
    def update_user_role(uid):
        u = db.get_or_404(User, uid)
        role = request.form.get("role", "")
        if role not in ("admin", "organizer", "checker", "participant"):
            flash("Choose a valid role.", "error")
            return redirect(url_for("admin_panel"))
        old = u.role
        u.role = role
        audit("change_role", "user", u.id, old, role, "accepted")
        db.session.commit()
        flash(f"{u.name} is now {role}.", "ok")
        return redirect(url_for("admin_panel"))

    @app.get("/audit")
    @role_required("organizer", "admin")
    def audit_log():
        result, action = request.args.get("result", "").strip(), request.args.get("action", "").strip()
        page = max(request.args.get("page", 1, type=int), 1)
        q = AuditEntry.query
        if result:
            q = q.filter_by(result=result)
        if action:
            q = q.filter_by(action=action)
        total = q.count()
        entries = q.order_by(AuditEntry.id.desc()).offset((page - 1) * 50).limit(50).all()
        results = [r[0] for r in db.session.query(AuditEntry.result).distinct().order_by(AuditEntry.result)]
        actions = [r[0] for r in db.session.query(AuditEntry.action).distinct().order_by(AuditEntry.action)]
        return render_template("audit.html", entries=entries, total=total, page=page, result=result, action=action,
                               results=results, actions=actions)

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")),
                     debug=os.environ.get("FLASK_DEBUG") == "1", threaded=True)
