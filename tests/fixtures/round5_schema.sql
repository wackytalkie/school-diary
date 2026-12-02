-- Schema of the round-5 code (the live DB before round 6), derived 2026-11-30 from the current schema
-- minus the round-6 additions. Used by tests/test_round6_core.py (migration).
CREATE TABLE account_prefs (
	email VARCHAR(320) NOT NULL, 
	default_subject_id INTEGER, 
	anonymous_default BOOLEAN NOT NULL, 
	PRIMARY KEY (email)
);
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
CREATE TABLE campaign_readers (
	campaign_id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	granted_at DATETIME NOT NULL, 
	PRIMARY KEY (campaign_id, email), 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id) ON DELETE CASCADE
);
CREATE TABLE campaigns (
	id INTEGER NOT NULL, 
	name JSON NOT NULL, 
	start_date DATE NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	final_thanks JSON NOT NULL, 
	is_legacy BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE entries (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	answers JSON NOT NULL, 
	stage_id INTEGER, 
	period_key VARCHAR(16), 
	observed_on DATE, 
	anonymous BOOLEAN NOT NULL, 
	subject_id INTEGER, 
	author_role VARCHAR(16), 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(stage_id) REFERENCES stages (id)
);
CREATE TABLE list_items (
	id INTEGER NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	labels JSON NOT NULL, 
	position INTEGER NOT NULL, 
	hidden BOOLEAN NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE notify_log (
	id INTEGER NOT NULL, 
	at DATETIME NOT NULL, 
	recipient VARCHAR(320) NOT NULL, 
	entry_id INTEGER, 
	ok BOOLEAN NOT NULL, 
	error TEXT NOT NULL, 
	kind VARCHAR(16), 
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
	stage_id INTEGER, 
	indicator_id INTEGER, 
	max_days_back INTEGER, 
	PRIMARY KEY (id), 
	UNIQUE ("key"), 
	FOREIGN KEY(stage_id) REFERENCES stages (id)
);
CREATE TABLE roles (
	email VARCHAR(320) NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (email)
);
CREATE TABLE sent_mails (
	id INTEGER NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	stage_id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	period_key VARCHAR(16) NOT NULL, 
	sent_at DATETIME NOT NULL, 
	ok BOOLEAN NOT NULL, 
	attempts INTEGER NOT NULL, 
	error TEXT NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ux_sent_mails UNIQUE (kind, campaign_id, stage_id, email, period_key)
);
CREATE TABLE settings (
	"key" VARCHAR(64) NOT NULL, 
	value TEXT NOT NULL, 
	PRIMARY KEY ("key")
);
CREATE TABLE stage_respondents (
	stage_id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	added_at DATETIME NOT NULL, 
	PRIMARY KEY (stage_id, email), 
	FOREIGN KEY(stage_id) REFERENCES stages (id) ON DELETE CASCADE
);
CREATE TABLE stages (
	id INTEGER NOT NULL, 
	campaign_id INTEGER NOT NULL, 
	position INTEGER NOT NULL, 
	name JSON NOT NULL, 
	end_date DATE, 
	periodicity VARCHAR(8) NOT NULL, 
	school_days_only BOOLEAN NOT NULL, 
	reminders_on BOOLEAN NOT NULL, 
	instruction JSON NOT NULL, 
	thanks JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(campaign_id) REFERENCES campaigns (id)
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
CREATE INDEX ix_campaign_readers_email ON campaign_readers (email);
CREATE INDEX ix_entries_created_at ON entries (created_at);
CREATE INDEX ix_entries_stage_id ON entries (stage_id);
CREATE INDEX ix_entries_user_id ON entries (user_id);
CREATE INDEX ix_list_items_kind ON list_items (kind);
CREATE INDEX ix_notify_log_at ON notify_log (at);
CREATE INDEX ix_questions_indicator_id ON questions (indicator_id);
CREATE INDEX ix_questions_position ON questions (position);
CREATE INDEX ix_questions_stage_id ON questions (stage_id);
CREATE INDEX ix_stage_respondents_email ON stage_respondents (email);
CREATE INDEX ix_stages_campaign_id ON stages (campaign_id);
CREATE UNIQUE INDEX ix_users_email ON users (email);
CREATE UNIQUE INDEX ux_entries_period ON entries (stage_id, user_id, period_key) WHERE stage_id IS NOT NULL AND period_key IS NOT NULL AND period_key <> 'free';
