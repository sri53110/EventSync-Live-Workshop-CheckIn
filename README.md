# EventSync - Live Workshop Check-In
Cybernaut Flask SRS 03 assigned project. Participants register for workshop sessions and receive a check-in code that remains valid until replaced or revoked; volunteers check people in on a kiosk; organizers watch a live arrivals board and an audit log. Nobody is ever counted twice.

## Run it (Windows PowerShell shown; macOS/Linux use `source .venv/bin/activate`)
```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env          # then set SECRET_KEY to a long random string
python seed.py                  # synthetic demo data; prints the demo password once
python seed.py --reset-demo-password  # rotate demo accounts and print Admin/Organizer logins
python app.py                   # http://127.0.0.1:5000
python -m pytest                # 21 tests
```
Demo accounts (password printed by `seed.py`): `admin@eventsync.example`, `organizer@eventsync.example`, `checker1@eventsync.example`, `p1@eventsync.example` to `p6@eventsync.example`. The three original demo sessions have 5,235,466,885 seats in total; seeding adds 265,621 sample event listings. Event, session-selector, and organizer lists are paginated. To reset everything, delete `instance/eventsync.db`.

## Roles and permissions
| Action | Participant | Checker | Organizer | Admin |
|---|---|---|---|---|
| Register, take a seat, get or refresh own code | yes | no | no | no |
| Kiosk check-in, arrivals board | no | yes (names only) | yes (names and emails) | yes (names and emails) |
| Create/edit sessions, open/close, revoke codes, audit log | no | no | yes | yes |
| Manage all user roles | no | no | no | yes |

Admin, checker and organizer accounts are seeded; only participants self-register, which keeps privilege escalation out of the public form.

## How the SRS is met
| SRS | Where |
|---|---|
| FR-01 role screens, validated create/read/update | `/my`, `/kiosk`, `/organizer` (create event and session, edit session) |
| FR-02 normalized DB, IDs, timestamps | `models.py`, `schema.sql` |
| FR-03 two users on shared records | seats, check-ins and sessions are shared; each change is role-checked by `role_required` |
| FR-04 live update | `static/app.js` polls `/api/live` every 3 s and shows "last updated" |
| FR-05 conflict and idempotency | `UNIQUE(checkins.registration_id)`, atomic seat `INSERT ... WHERE count < capacity`, `process_checkin` |
| FR-06 filters, empty/denied/disconnected states | `/api/live?session_id=&q=&status=`, 403 page, sign-in banner, "Disconnected" bar |
| FR-07 audit | `audit_entries` table and `/audit` (actor, time, old/new state, result) |
| FR-08 tests, seed, instructions | `tests/`, `seed.py`, this README |

**Why polling instead of SSE or WebSockets:** a 3-second poll works through any proxy and free hosting tier, needs no extra server, and the stale-data banner makes failures visible. SSE is the upgrade path.

## Concurrency design (viva notes)
- **Same code on two kiosks at once:** both requests try to insert a `checkins` row; the unique constraint lets exactly one win, and the other catches `IntegrityError` and returns `duplicate` with the original time. Test: `test_two_kiosks_same_code_counted_once` (8 simultaneous requests, 1 accepted).
- **Last seat:** capacity is checked inside the single `INSERT ... SELECT ... WHERE (count) < capacity` statement. Test: 6 users race for 3 seats and exactly 3 succeed.
- **Code replacement:** replaced or revoked codes are rejected. Valid codes have no time limit, and repeat scans are always safe.
- **Who can change a record:** every route has a server-side role check and a CSRF token; the browser never decides.
- **Client disconnects:** the board keeps the last data, turns the bar red, and retries; a check-in request that never arrived can be repeated safely.

## Security and privacy
Hashed passwords (scrypt), CSRF tokens on every POST, HttpOnly and SameSite cookies, CSP and security headers, safe error pages with details only in server logs, an open-redirect guard, and no secrets in the repo (`.env` is git-ignored). Only name, email and check-in times are stored.

## Deploy notes
Set `SECRET_KEY` and `COOKIE_SECURE=1`. To provision the production Admin and Organizer accounts on first startup, set `EVENTSYNC_ADMIN_PASSWORD` and `EVENTSYNC_ORGANIZER_PASSWORD` as secrets in your hosting provider; the login IDs are `admin.new@eventsync.example` and `organizer.new@eventsync.example`. Passwords must be 8-128 characters. Provisioning is one-time and refuses to overwrite an account if either email already exists. Do not put passwords in source control; because the supplied passwords were shared in chat, rotate them before adding them to your host's secret settings, then redeploy/restart the app. SQLite is for demos: run a single process, e.g. `gunicorn -w 1 --threads 8 "app:create_app()"`. For several processes use PostgreSQL through `DATABASE_URL`, and run the seat statement in a serializable transaction.

## Mentor demo script
1. Seed, then sign in as `p1` in one browser and `organizer` in another; open the arrivals board.
2. Sign in as `checker1` and scan a code: the organizer's board flips within 3 seconds. Scan it again from a second browser: "Already counted", total unchanged.
3. Stop the server: the board shows "Disconnected. Showing stale data". Restart it: the board recovers.
