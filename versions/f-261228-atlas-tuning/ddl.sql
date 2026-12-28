-- PostgreSQL 17 首次部署基线，需在独立空库执行。重复执行会回滚，禁止覆盖已有表。

BEGIN;

CREATE TABLE atlas_accounts (
    id VARCHAR(64) NOT NULL,
    username VARCHAR(100) NOT NULL,
    name VARCHAR(120) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    role VARCHAR(24) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    enabled BOOLEAN NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (username)
);

CREATE TABLE atlas_audit (
    id VARCHAR(40) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    user_id VARCHAR(128) NOT NULL,
    action VARCHAR(160) NOT NULL,
    resource VARCHAR(512) NOT NULL,
    detail JSON NOT NULL,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_atlas_audit_shop_id ON atlas_audit (shop_id);

CREATE TABLE atlas_login_rate (
    key VARCHAR(64) NOT NULL,
    hits INTEGER NOT NULL,
    until BIGINT NOT NULL,
    PRIMARY KEY (key)
);

CREATE INDEX ix_atlas_login_rate_until ON atlas_login_rate (until);

CREATE TABLE tuning_splits (
    shop_id VARCHAR(100) NOT NULL,
    revision INTEGER NOT NULL,
    registry JSON NOT NULL,
    PRIMARY KEY (shop_id)
);

CREATE TABLE tuning_snapshots (
    id VARCHAR(32) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    name VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    digest VARCHAR(64) NOT NULL,
    stats JSON NOT NULL,
    exports JSON NOT NULL,
    rows JSON NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_tuning_snapshots_recent ON tuning_snapshots (shop_id, created_at);

CREATE TABLE tuning_runs (
    id VARCHAR(32) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    request_id VARCHAR(80) NOT NULL,
    dataset_id VARCHAR(32) NOT NULL,
    digest VARCHAR(64) NOT NULL,
    stage VARCHAR NOT NULL,
    backend VARCHAR(24) DEFAULT 'cpu' NOT NULL,
    manifest JSON DEFAULT '{}' NOT NULL,
    parent_id VARCHAR(32),
    epochs INTEGER NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    status VARCHAR NOT NULL,
    attempt INTEGER NOT NULL,
    lease_until DOUBLE PRECISION NOT NULL,
    metrics JSON NOT NULL,
    logs JSON NOT NULL,
    error VARCHAR,
    artifact VARCHAR,
    weights JSON NOT NULL,
    safety_passed BOOLEAN NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tuning_request UNIQUE (shop_id, request_id)
);

CREATE INDEX ix_tuning_pick_job ON tuning_runs (backend, status, created_at);

CREATE INDEX ix_tuning_runs_recent ON tuning_runs (shop_id, created_at);

CREATE TABLE tuning_studies (
    id VARCHAR(32) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    result JSON NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_tuning_study_latest ON tuning_studies (shop_id, created_at);

CREATE TABLE tuning_ballots (
    id VARCHAR(32) NOT NULL,
    shop_id VARCHAR(100) NOT NULL,
    run_id VARCHAR(32) NOT NULL,
    reviewer VARCHAR(128) NOT NULL,
    sample_id VARCHAR(32) NOT NULL,
    variants JSON NOT NULL,
    scores JSON NOT NULL,
    submitted VARCHAR,
    PRIMARY KEY (id),
    CONSTRAINT uq_tuning_vote UNIQUE (shop_id, run_id, reviewer, sample_id)
);

CREATE TABLE tuning_deployments (
    shop_id VARCHAR(100) NOT NULL,
    revision INTEGER NOT NULL,
    run_id VARCHAR NOT NULL,
    previous_id VARCHAR,
    study_id VARCHAR(32),
    model VARCHAR NOT NULL,
    action VARCHAR NOT NULL,
    safety_passed BOOLEAN NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (shop_id, revision)
);

CREATE TABLE tuning_evaluations (
    shop_id VARCHAR(100) NOT NULL,
    run_id VARCHAR(32) NOT NULL,
    case_id VARCHAR,
    status VARCHAR NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    comparison JSON NOT NULL,
    diagnostic JSON NOT NULL,
    PRIMARY KEY (shop_id, run_id)
);

CREATE TABLE atlas_sessions (
    digest VARCHAR(64) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    expires BIGINT NOT NULL,
    PRIMARY KEY (digest),
    FOREIGN KEY(user_id) REFERENCES atlas_accounts (id) ON DELETE CASCADE
);

CREATE INDEX ix_atlas_sessions_user_id ON atlas_sessions (user_id);

CREATE INDEX ix_atlas_sessions_expires ON atlas_sessions (expires);

COMMIT;
