-- EventSync schema (SQLite dialect). The app also creates this automatically on first start.

CREATE TABLE users (
	id INTEGER NOT NULL, 
	name VARCHAR(80) NOT NULL, 
	email VARCHAR(120) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	role VARCHAR(20) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_user_role CHECK (role IN ('participant','checker','organizer','admin'))
);

CREATE UNIQUE INDEX ix_users_email ON users (email);

CREATE TABLE audit_entries (
	id INTEGER NOT NULL, 
	ts DATETIME NOT NULL, 
	actor_id INTEGER, 
	action VARCHAR(30) NOT NULL, 
	entity VARCHAR(30) NOT NULL, 
	entity_id INTEGER, 
	old_state VARCHAR(30), 
	new_state VARCHAR(30), 
	result VARCHAR(30) NOT NULL, 
	detail VARCHAR(200), 
	PRIMARY KEY (id), 
	FOREIGN KEY(actor_id) REFERENCES users (id)
);

CREATE INDEX ix_audit_entries_ts ON audit_entries (ts);

CREATE TABLE events (
	id INTEGER NOT NULL, 
	title VARCHAR(120) NOT NULL, 
	venue VARCHAR(120) NOT NULL, 
	created_by INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(created_by) REFERENCES users (id)
);

CREATE INDEX ix_events_title ON events (title);

CREATE TABLE workshop_sessions (
	id INTEGER NOT NULL, 
	event_id INTEGER NOT NULL, 
	title VARCHAR(120) NOT NULL, 
	starts_at DATETIME NOT NULL, 
	capacity BIGINT NOT NULL, 
	status VARCHAR(10) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_capacity_positive CHECK (capacity > 0), 
	CONSTRAINT ck_session_status CHECK (status IN ('open','closed')), 
	FOREIGN KEY(event_id) REFERENCES events (id)
);

CREATE INDEX ix_workshop_sessions_event_id ON workshop_sessions (event_id);

CREATE INDEX ix_workshop_sessions_starts_at ON workshop_sessions (starts_at);

CREATE TABLE registrations (
	id INTEGER NOT NULL, 
	session_id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_reg_session_user UNIQUE (session_id, user_id), 
	FOREIGN KEY(session_id) REFERENCES workshop_sessions (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_registrations_session_id ON registrations (session_id);

CREATE INDEX ix_registrations_user_id ON registrations (user_id);

CREATE TABLE participant_codes (
	id INTEGER NOT NULL, 
	registration_id INTEGER NOT NULL, 
	code VARCHAR(9) NOT NULL, 
	expires_at DATETIME NOT NULL, 
	revoked BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(registration_id) REFERENCES registrations (id)
);

CREATE UNIQUE INDEX ix_participant_codes_code ON participant_codes (code);

CREATE INDEX ix_participant_codes_registration_id ON participant_codes (registration_id);

CREATE TABLE checkins (
	id INTEGER NOT NULL, 
	registration_id INTEGER NOT NULL, 
	code_id INTEGER NOT NULL, 
	checker_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (registration_id), 
	FOREIGN KEY(registration_id) REFERENCES registrations (id), 
	FOREIGN KEY(code_id) REFERENCES participant_codes (id), 
	FOREIGN KEY(checker_id) REFERENCES users (id)
);
