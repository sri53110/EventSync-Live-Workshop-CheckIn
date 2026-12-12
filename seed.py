"""Synthetic demo data. Usage: python seed.py (set SEED_PASSWORD or a random one is printed)."""
import os
import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, insert

from app import create_app
from models import (Checkin, Event, ParticipantCode, Registration, User, WorkshopSession,
                    NO_CODE_EXPIRY, db, unique_code, utcnow)

PEOPLE = [
    ("Aisha Grant", "admin@eventsync.example", "admin"),
    ("Meera Nair", "organizer@eventsync.example", "organizer"),
    ("Kiran Das", "checker1@eventsync.example", "checker"),
    ("Isha Roy", "checker2@eventsync.example", "checker"),
    ("Aarav Menon", "p1@eventsync.example", "participant"),
    ("Diya Iyer", "p2@eventsync.example", "participant"),
    ("Rohan Patel", "p3@eventsync.example", "participant"),
    ("Sana Khan", "p4@eventsync.example", "participant"),
    ("Vikram Rao", "p5@eventsync.example", "participant"),
    ("Nisha Pillai", "p6@eventsync.example", "participant"),
]

DEMO_CAPACITIES = {
    "Flask Foundations": 1_745_155_629,
    "Realtime with Polling and SSE": 1_745_155_628,
    "Testing Concurrency": 1_745_155_628,
}
DEMO_EVENT_TITLES = {
    "Flask Foundations": "Web Development Studio",
    "Realtime with Polling and SSE": "Live Systems Lab",
    "Testing Concurrency": "Reliable Software Workshop",
}
SAMPLE_EVENT_COUNT = 265_621
SAMPLE_BATCH_SIZE = 5_000
SAMPLE_EVENT_PREFIX = "Sample Event #"
SAMPLE_EVENT_TYPES = (
    "Python Data Lab",
    "Cloud Engineering Summit",
    "Applied AI Workshop",
    "Modern Web Studio",
    "Secure Software Forum",
    "Open Source Meetup",
    "Realtime Systems Lab",
    "Developer Tools Conference",
    "Product Design Workshop",
    "Data Visualization Studio",
    "Concurrency Engineering Lab",
    "API Development Workshop",
)
SAMPLE_SESSION_TITLES = (
    "Building Reliable Python APIs",
    "Practical Cloud Deployment",
    "Designing Useful AI Products",
    "Modern JavaScript Applications",
    "Security Patterns for Web Apps",
    "Collaborative Open Source",
    "Realtime Messaging with SSE",
    "Improving Developer Workflows",
    "Prototyping Accessible Interfaces",
    "Working with Data Dashboards",
    "Testing Concurrent Services",
    "Designing Stable APIs",
)
SAMPLE_VENUES = (
    "Innovation Lab, Block B",
    "North Hall, Room 204",
    "Riverside Technology Center",
    "Central Library, Workshop Room",
    "Foundry Campus, Studio 3",
    "City Conference Hall",
    "West Wing, Collaboration Space",
    "University Engineering Center",
)
SAMPLE_TIME_SLOTS = (0, 3, 5, 7, 9)


def seed_sample_events(organizer_id, total=SAMPLE_EVENT_COUNT):
    last_title = (db.session.query(Event.title)
                  .filter(Event.title.like(f"{SAMPLE_EVENT_PREFIX}%"))
                  .order_by(Event.id.desc()).first())
    last_sequence = 0
    if last_title:
        last_sequence = int(last_title[0].split("#", 1)[1].split(":", 1)[0])
    start_sequence = last_sequence + 1
    if start_sequence > total:
        return 0

    next_event_id = (db.session.query(func.max(Event.id)).scalar() or 0) + 1
    next_session_id = (db.session.query(func.max(WorkshopSession.id)).scalar() or 0) + 1
    schedule_start = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=7)
    added = 0

    for batch_start in range(start_sequence, total + 1, SAMPLE_BATCH_SIZE):
        batch_end = min(batch_start + SAMPLE_BATCH_SIZE, total + 1)
        event_rows, session_rows = [], []
        created_at = utcnow()
        for sequence in range(batch_start, batch_end):
            offset = sequence - start_sequence
            theme_index = (sequence - 1) % len(SAMPLE_EVENT_TYPES)
            start_at = schedule_start + timedelta(
                days=(sequence - 1) % 730,
                hours=SAMPLE_TIME_SLOTS[(sequence - 1) % len(SAMPLE_TIME_SLOTS)],
            )
            event_rows.append({
                "id": next_event_id + offset,
                "title": f"{SAMPLE_EVENT_PREFIX}{sequence:06d}: {SAMPLE_EVENT_TYPES[theme_index]}",
                "venue": SAMPLE_VENUES[(sequence - 1) % len(SAMPLE_VENUES)],
                "created_by": organizer_id,
                "created_at": created_at,
            })
            session_rows.append({
                "id": next_session_id + offset,
                "event_id": next_event_id + offset,
                "title": SAMPLE_SESSION_TITLES[theme_index],
                "starts_at": start_at,
                "capacity": 40 + (sequence * 37) % 461,
                "status": "open",
                "created_at": created_at,
            })
        db.session.execute(insert(Event), event_rows)
        db.session.execute(insert(WorkshopSession), session_rows)
        db.session.commit()
        added += batch_end - batch_start
        if added % 50_000 == 0:
            print(f"Added {added:,} of {total - start_sequence + 1:,} sample listings.")

    return added


def seed(password):
    organizer = User.query.filter_by(email=PEOPLE[1][1]).first()
    created_base_data = organizer is None

    if created_base_data:
        users = {}
        for name, email, role in PEOPLE:
            user = User(name=name, email=email, role=role)
            user.set_password(password)
            db.session.add(user)
            users[email] = user
        db.session.flush()
        organizer = users[PEOPLE[1][1]]
        day = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=1)
        sessions = []
        for title, offset, capacity in (
            ("Flask Foundations", timedelta(0), DEMO_CAPACITIES["Flask Foundations"]),
            ("Realtime with Polling and SSE", timedelta(hours=4),
             DEMO_CAPACITIES["Realtime with Polling and SSE"]),
            ("Testing Concurrency", timedelta(days=1), DEMO_CAPACITIES["Testing Concurrency"]),
        ):
            event = Event(title=DEMO_EVENT_TITLES[title], venue="Innovation Lab, Block B",
                          created_by=organizer.id)
            db.session.add(event)
            db.session.flush()
            sessions.append(WorkshopSession(event_id=event.id, title=title,
                                             starts_at=day + offset, capacity=capacity))
        db.session.add_all(sessions)
        db.session.flush()
        plan = [(0, "p1"), (0, "p2"), (0, "p3"), (0, "p4"), (0, "p5"), (1, "p6"), (1, "p1")]
        registrations = {}
        for session_index, participant in plan:
            registration = Registration(
                session_id=sessions[session_index].id,
                user_id=users[f"{participant}@eventsync.example"].id,
            )
            db.session.add(registration)
            db.session.flush()
            db.session.add(ParticipantCode(
                registration_id=registration.id,
                code=unique_code(),
                expires_at=NO_CODE_EXPIRY,
            ))
            registrations[(session_index, participant)] = registration
        db.session.flush()
        checker = users["checker1@eventsync.example"]
        for key, minutes in [((0, "p1"), 12), ((0, "p2"), 5)]:
            registration = registrations[key]
            db.session.add(Checkin(
                registration_id=registration.id,
                code_id=registration.codes[0].id,
                checker_id=checker.id,
                created_at=utcnow() - timedelta(minutes=minutes),
            ))
    else:
        for name, email, role in PEOPLE:
            if not User.query.filter_by(email=email).first():
                user = User(name=name, email=email, role=role)
                user.set_password(password)
                db.session.add(user)
        db.session.flush()
        organizer = User.query.filter_by(email=PEOPLE[1][1]).one()
        base_sessions = (WorkshopSession.query.join(Event)
                         .filter(Event.title.in_(tuple(DEMO_EVENT_TITLES.values())),
                                 WorkshopSession.title.in_(tuple(DEMO_CAPACITIES)))
                         .all())
        events_by_title = {event.title: event for event in Event.query
                           .filter(Event.title.in_(tuple(DEMO_EVENT_TITLES.values()))).all()}
        for session in base_sessions:
            session.capacity = DEMO_CAPACITIES[session.title]
            event_title = DEMO_EVENT_TITLES[session.title]
            event = events_by_title.get(event_title)
            if not event:
                event = Event(title=event_title, venue="Innovation Lab, Block B",
                              created_by=organizer.id)
                db.session.add(event)
                db.session.flush()
                events_by_title[event_title] = event
            session.event_id = event.id

    db.session.commit()
    added_samples = seed_sample_events(organizer.id)
    return created_base_data, added_samples


if __name__ == "__main__":
    password = os.environ.get("SEED_PASSWORD") or secrets.token_urlsafe(9)
    with create_app().app_context():
        created_base_data, added_samples = seed(password)
        if created_base_data:
            print("Seeded. Password for every demo account:", password)
            for name, email, role in PEOPLE:
                print(f"  {role:<12} {email}")
        if added_samples:
            print(f"Added {added_samples:,} sample event listings.")
        if not created_base_data and not added_samples:
            print("Demo data already present; nothing changed.")
