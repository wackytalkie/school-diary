-- Schema created by the round-4 code (before round 5), captured 2026-11-30. Used by test_migration5.
CREATE TABLE auth_accounts (
	id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	lang VARCHAR(8) NOT NULL, 
	password_hash VARCHAR(255), 
	google_sub VARCHAR(255), 
	status VARCHAR(16) NOT NULL, 
	blocked BOOLEAN NOT NULL, 
	session_version INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_login_at DATETIME, 
	password_changed_at DATETIME, 
	email_verified_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (google_sub)
);
CREATE TABLE auth_altcha_used (
	salt VARCHAR(128) NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (salt)
);
CREATE TABLE auth_attempts (
	id INTEGER NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	"key" VARCHAR(64) NOT NULL, 
	at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE auth_tokens (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	purpose VARCHAR(16) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
	password_hash VARCHAR(255), 
	name VARCHAR(200), 
	lang VARCHAR(8), 
	PRIMARY KEY (id), 
	FOREIGN KEY(account_id) REFERENCES auth_accounts (id) ON DELETE CASCADE, 
	UNIQUE (token_hash)
);
CREATE TABLE entries (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	answers JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE notify_log (
	id INTEGER NOT NULL, 
	at DATETIME NOT NULL, 
	recipient VARCHAR(320) NOT NULL, 
	entry_id INTEGER, 
	ok BOOLEAN NOT NULL, 
	error TEXT NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE notify_recipients (
	id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	lang VARCHAR(2) NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (email)
);
CREATE TABLE questions (
	id INTEGER NOT NULL, 
	"key" VARCHAR(64) NOT NULL, 
	type VARCHAR(16) NOT NULL, 
	required BOOLEAN NOT NULL, 
	position INTEGER NOT NULL, 
	hidden BOOLEAN NOT NULL, 
	labels JSON NOT NULL, 
	min INTEGER, 
	max INTEGER, 
	min_label JSON, 
	max_label JSON, 
	max_length INTEGER, 
	options JSON, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE ("key")
);
CREATE TABLE settings (
	"key" VARCHAR(64) NOT NULL, 
	value TEXT NOT NULL, 
	PRIMARY KEY ("key")
);
CREATE TABLE users (
	id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	first_seen DATETIME NOT NULL, 
	last_seen DATETIME NOT NULL, 
	blocked BOOLEAN NOT NULL, 
	session_version INTEGER NOT NULL, 
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_auth_accounts_email ON auth_accounts (email);
CREATE INDEX ix_auth_altcha_used_expires_at ON auth_altcha_used (expires_at);
CREATE INDEX ix_auth_attempts_kind_key_at ON auth_attempts (kind, "key", at);
CREATE INDEX ix_auth_tokens_account_id ON auth_tokens (account_id);
CREATE INDEX ix_entries_created_at ON entries (created_at);
CREATE INDEX ix_entries_user_id ON entries (user_id);
CREATE INDEX ix_notify_log_at ON notify_log (at);
CREATE INDEX ix_questions_position ON questions (position);
CREATE UNIQUE INDEX ix_users_email ON users (email);
