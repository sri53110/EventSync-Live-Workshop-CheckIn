import re
import threading
from datetime import timedelta

import pytest

from app import create_app
from models import AuditEntry, Checkin, Event, ParticipantCode, Registration, User, WorkshopSession, db, utcnow
from seed import seed_sample_events

PW = "test-pass-123"


def add_user(name, email, role="participant"):
    u = User(name=name, email=email, role=role)
    u.set_password(PW)
    db.session.add(u)
    db.session.commit()
    return u.id


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "SECRET_KEY": "test", "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 't.db'}"})
    with app.app_context():
        org = add_user("Org", "org@t.example", "organizer")
        add_user("Chk", "chk@t.example", "checker")
        for i in range(1, 7):
            add_user(f"Person {i}", f"p{i}@t.example")
        ev = Event(title="Ev", venue="Hall", created_by=org)
        db.session.add(ev)
        db.session.flush()
        s1 = WorkshopSession(event_id=ev.id, title="Alpha", starts_at=utcnow(), capacity=3)
        s2 = WorkshopSession(event_id=ev.id, title="Beta", starts_at=utcnow(), capacity=2)
        db.session.add_all([s1, s2])
        db.session.commit()
        app.s1, app.s2 = s1.id, s2.id
    return app


def token(c):
    return re.search(r'name="csrf-token" content="([^"]+)"', c.get("/").get_data(as_text=True)).group(1)


def client_as(app, email):
    c = app.test_client()
    r = c.post("/login", data={"email": email, "password": PW, "csrf_token": token(c)})
    assert r.status_code == 302, r.data
    return c


def post(c, url, **data):
    return c.post(url, data={**data, "csrf_token": token(c)}, follow_redirects=True)


def scan(c, sid, code):
    return c.post("/api/checkin", json={"session_id": sid, "code": code}, headers={"X-CSRF-Token": token(c)})


def join(app, n, sid):
    c = client_as(app, f"p{n}@t.example")
    post(c, f"/sessions/{sid}/join")
    with app.app_context():
        reg = Registration.query.filter_by(session_id=sid, user_id=User.query.filter_by(email=f"p{n}@t.example").one().id).first()
        return c, reg.id, reg.codes[0].code


def race(app, emails, action):
    clients = [client_as(app, e) for e in emails]
    toks = [token(c) for c in clients]
    barrier, out = threading.Barrier(len(clients)), [None] * len(clients)

    def run(i):
        barrier.wait()
        out[i] = action(clients[i], toks[i], i)
    ts = [threading.Thread(target=run, args=(i,)) for i in range(len(clients))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


# ---------------------------------------------------------------- security
def test_password_is_hashed(app):
    with app.app_context():
        u = User.query.filter_by(email="p1@t.example").one()
        assert PW not in u.password_hash and u.password_hash.startswith(("scrypt", "pbkdf2"))


def test_csrf_required(app):
    assert app.test_client().post("/login", data={"email": "p1@t.example", "password": PW}).status_code == 400


def test_wrong_password_rejected(app):
    c = app.test_client()
    r = c.post("/login", data={"email": "p1@t.example", "password": "nope", "csrf_token": token(c)})
    assert r.status_code == 401 and b"incorrect" in r.data


def test_register_validates_and_creates_participant(app):
    c = app.test_client()
    bad = c.post("/register", data={"name": "A", "email": "x", "password": "123", "csrf_token": token(c)})
    assert bad.status_code == 400
    ok = c.post("/register", data={"name": "New Person", "email": "new@t.example", "password": PW, "csrf_token": token(c)})
    assert ok.status_code == 302
    with app.app_context():
        assert User.query.filter_by(email="new@t.example").one().role == "participant"


def test_open_redirect_blocked(app):
    c = app.test_client()
    r = c.post("/login?next=//evil.example", data={"email": "p1@t.example", "password": PW, "csrf_token": token(c)})
    assert "evil.example" not in r.headers["Location"]


def test_role_permissions(app):
    anon, p, k, o = app.test_client(), client_as(app, "p1@t.example"), client_as(app, "chk@t.example"), client_as(app, "org@t.example")
    assert anon.get("/my").status_code == 302
    assert anon.get("/api/live").status_code == 401
    assert p.get("/api/live").status_code == 403 and p.get("/organizer").status_code == 403 and p.get("/audit").status_code == 403
    assert k.get("/organizer").status_code == 403 and k.get("/audit").status_code == 403 and k.get("/api/live").status_code == 200
    assert o.get("/organizer").status_code == 200 and o.get("/audit").status_code == 200
    assert scan(p, app.s1, "AAAA-BBBB").status_code == 403


def test_every_page_renders(app):
    join(app, 1, app.s1)
    pages = {"p1@t.example": ["/my", "/dashboard"], "chk@t.example": ["/kiosk", "/live"],
             "org@t.example": ["/organizer", "/kiosk", "/live", "/audit", "/audit?result=accepted"]}
    for email, urls in pages.items():
        c = client_as(app, email)
        for u in urls:
            assert c.get(u, follow_redirects=True).status_code == 200, u
    anon = app.test_client()
    assert all(anon.get(u).status_code == 200 for u in ("/", "/login", "/register", "/healthz"))
    assert anon.get("/nope").status_code == 404 and b"Page not found" in anon.get("/nope").data


def test_event_discovery_offers_direct_seat_reservation(app):
    p = client_as(app, "p1@t.example")
    response = p.get("/events")
    assert response.status_code == 200 and b"Reserve my seat" in response.data
    assert b"Seats remaining" in response.data
    assert b"What happens after you book?" in response.data
    assert b"Find your check-in code" in response.data
    post(p, f"/sessions/{app.s1}/join")
    assert b"View my ticket" in p.get("/events").data


def test_event_and_session_lists_are_paginated(app):
    with app.app_context():
        event_id = db.session.get(WorkshopSession, app.s1).event_id
        db.session.add_all([
            WorkshopSession(event_id=event_id, title=f"Paged session {i}",
                            starts_at=utcnow() + timedelta(days=i + 5), capacity=20)
            for i in range(55)
        ])
        db.session.commit()
    anon = app.test_client()
    first = anon.get("/events")
    second = anon.get("/events?page=2")
    assert b"Page 1 of 3" in first.data and b"Page 2 of 3" in second.data

    checker = client_as(app, "chk@t.example")
    first_live = checker.get("/api/live").json
    second_live = checker.get("/api/live?session_page=2").json
    assert len(first_live["sessions"]) == 50 and len(second_live["sessions"]) == 7


def test_sample_event_seeding_is_idempotent(app):
    with app.app_context():
        organizer_id = User.query.filter_by(email="org@t.example").one().id
        assert seed_sample_events(organizer_id, total=3) == 3
        assert seed_sample_events(organizer_id, total=3) == 0
        assert Event.query.filter(Event.title.like("Sample Event #%")).count() == 3
        assert WorkshopSession.query.count() == 5


# -------------------------------------------------------------- registration
def test_capacity_and_idempotent_join(app):
    clients = [client_as(app, f"p{n}@t.example") for n in (1, 2, 3)]
    for c in clients:
        post(c, f"/sessions/{app.s2}/join")
    assert b"full" in post(clients[2], f"/sessions/{app.s2}/join").data
    post(clients[0], f"/sessions/{app.s2}/join")  # repeat: no extra seat
    with app.app_context():
        assert Registration.query.filter_by(session_id=app.s2).count() == 2
        assert AuditEntry.query.filter_by(action="register", result="session_full").count() >= 1


def test_concurrent_join_never_overbooks(app):
    race(app, [f"p{i}@t.example" for i in range(1, 7)], lambda c, t, i: c.post(f"/sessions/{app.s1}/join", data={"csrf_token": t}))
    with app.app_context():
        assert Registration.query.filter_by(session_id=app.s1).count() == 3
        assert ParticipantCode.query.count() == 3


# ------------------------------------------------------------------ check-in
def test_accept_then_duplicate_counts_once(app):
    _, _, code = join(app, 1, app.s1)
    k = client_as(app, "chk@t.example")
    a, b = scan(k, app.s1, code), scan(k, app.s1, code.lower().replace("-", " "))
    assert (a.status_code, a.json["result"]) == (201, "accepted")
    assert (b.status_code, b.json["result"]) == (200, "duplicate") and b.json["checked_in_at"] == a.json["checked_in_at"]
    with app.app_context():
        assert Checkin.query.count() == 1


def test_invalid_wrong_session_and_closed(app):
    _, _, code = join(app, 1, app.s1)
    k, o = client_as(app, "chk@t.example"), client_as(app, "org@t.example")
    assert scan(k, app.s1, "ZZZZ-ZZZZ").json["result"] == "invalid_code"
    assert scan(k, app.s2, code).json["result"] == "wrong_session"
    post(o, f"/organizer/sessions/{app.s1}/toggle")
    assert scan(k, app.s1, code).json["result"] == "session_closed"
    with app.app_context():
        assert Checkin.query.count() == 0


def test_code_does_not_expire_and_checked_in_stays_idempotent(app):
    participant, _, code = join(app, 1, app.s1)
    ticket_page = participant.get("/my").data
    assert b"Valid until replaced" in ticket_page and b"data-expires" not in ticket_page
    k = client_as(app, "chk@t.example")
    with app.app_context():
        pc = ParticipantCode.query.filter_by(code=code).one()
        pc.expires_at = utcnow() - timedelta(seconds=20)
        db.session.commit()
        assert pc.state == "active"
    accepted = scan(k, app.s1, code)
    duplicate = scan(k, app.s1, code)
    assert (accepted.status_code, accepted.json["result"]) == (201, "accepted")
    assert (duplicate.status_code, duplicate.json["result"]) == (200, "duplicate")


def test_reissue_revokes_old_code(app):
    c, rid, old = join(app, 1, app.s1)
    post(c, f"/registrations/{rid}/reissue")
    with app.app_context():
        new = db.session.get(Registration, rid).codes[0].code
    k = client_as(app, "chk@t.example")
    assert new != old and scan(k, app.s1, old).json["result"] == "revoked"
    assert scan(k, app.s1, new).json["result"] == "accepted"


def test_organizer_revoke(app):
    _, rid, code = join(app, 1, app.s1)
    post(client_as(app, "org@t.example"), f"/organizer/registrations/{rid}/revoke")
    assert scan(client_as(app, "chk@t.example"), app.s1, code).json["result"] == "revoked"


def test_two_kiosks_same_code_counted_once(app):
    _, _, code = join(app, 1, app.s1)
    out = race(app, ["chk@t.example"] * 6 + ["org@t.example"] * 2,
               lambda c, t, i: c.post("/api/checkin", json={"session_id": app.s1, "code": code}, headers={"X-CSRF-Token": t}).json["result"])
    assert sorted(out) == ["accepted"] + ["duplicate"] * 7
    with app.app_context():
        assert Checkin.query.count() == 1
        assert AuditEntry.query.filter_by(action="checkin", result="accepted").count() == 1


# ---------------------------------------------------------- audit and live API
def test_audit_records_actor_and_states(app):
    _, _, code = join(app, 1, app.s1)
    k = client_as(app, "chk@t.example")
    scan(k, app.s1, code), scan(k, app.s1, code), scan(k, app.s1, "BAD0-CODE")
    with app.app_context():
        chk = User.query.filter_by(role="checker").one().id
        acc = AuditEntry.query.filter_by(action="checkin", result="accepted").one()
        assert (acc.actor_id, acc.old_state, acc.new_state) == (chk, "registered", "checked_in")
        assert AuditEntry.query.filter_by(action="checkin", result="duplicate").count() == 1
        assert AuditEntry.query.filter_by(action="checkin", result="invalid_code").count() == 1
        assert AuditEntry.query.filter_by(action="register", result="accepted").count() == 1


def test_live_api_filters_and_totals_reconcile(app):
    codes = [join(app, n, app.s1)[2] for n in (1, 2, 3)]
    k, o = client_as(app, "chk@t.example"), client_as(app, "org@t.example")
    scan(k, app.s1, codes[0]), scan(k, app.s1, codes[1])
    d = k.get("/api/live").json
    assert d["totals"] == {"registered": 3, "checked_in": 2}
    assert sum(s["checked_in"] for s in d["sessions"]) == d["totals"]["checked_in"] == len([r for r in d["rows"] if r["status"] == "checked_in"])
    assert all("email" not in r for r in d["rows"])  # checkers never see emails
    assert len(k.get("/api/live?status=pending").json["rows"]) == 1
    assert [r["name"] for r in k.get("/api/live?q=person 1").json["rows"]] == ["Person 1"]
    assert k.get("/api/live?q=%25").json["rows"] == []  # wildcard is escaped, not a match-all
    assert o.get(f"/api/live?session_id={app.s2}").json["rows"] == []
    assert "email" in o.get("/api/live").json["rows"][0]


def test_session_update_validation(app):
    join(app, 1, app.s1), join(app, 2, app.s1)
    o = client_as(app, "org@t.example")
    form = dict(title="Alpha", starts_at="2026-12-20T10:00", capacity="1")
    assert b"cannot be lower" in post(o, f"/organizer/sessions/{app.s1}/update", **form).data
    assert b"between 1 and 5,235,466,885" in post(o, f"/organizer/sessions/{app.s1}/update", **{**form, "capacity": "0"}).data
    assert b"Session saved" in post(o, f"/organizer/sessions/{app.s1}/update", **{**form, "capacity": "9"}).data
    with app.app_context():
        assert db.session.get(WorkshopSession, app.s1).capacity == 9
        assert AuditEntry.query.filter_by(action="update_session", result="rejected").count() == 2
