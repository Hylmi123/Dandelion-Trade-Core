-- TimescaleDB / PostgreSQL append-only schema for dandelion-trade-core (Phase 3B)
-- Financial rule: ALL monetary, price, quantity, fee, and rate columns use NUMERIC (never FLOAT).

CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE OR REPLACE FUNCTION prevent_audit_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Table % is append-only; % operations are prohibited.', TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

-- Envelope-encrypted API credentials (ZERO plaintext secret columns)
CREATE TABLE IF NOT EXISTS encrypted_credentials (
    account_id              TEXT        NOT NULL,
    exchange_id             TEXT        NOT NULL,
    schema_version          INTEGER     NOT NULL CHECK (schema_version >= 1),
    key_version             TEXT        NOT NULL,
    wrapped_dek_b64         TEXT        NOT NULL,
    payload_nonce_b64       TEXT        NOT NULL,
    ciphertext_b64          TEXT        NOT NULL,
    api_key_fingerprint     CHAR(12)    NOT NULL,
    whitelisted_ips         TEXT[]      NOT NULL CHECK (array_length(whitelisted_ips, 1) >= 1),
    permissions_verified_at TIMESTAMPTZ NOT NULL,
    created_at              TIMESTAMPTZ NOT NULL,
    rotated_at              TIMESTAMPTZ NULL,
    revoked                 BOOLEAN     NOT NULL DEFAULT FALSE,
    PRIMARY KEY (account_id, exchange_id)
);

-- Immutable strategy signal decision log
CREATE TABLE IF NOT EXISTS decision_log (
    decision_id          UUID            NOT NULL,
    timestamp            TIMESTAMPTZ     NOT NULL,
    market_type          TEXT            NOT NULL,
    symbol               TEXT            NOT NULL,
    regime               TEXT            NOT NULL,
    action               TEXT            NOT NULL,
    total_score          NUMERIC(10, 4)  NOT NULL,
    activation_threshold NUMERIC(10, 4)  NOT NULL,
    breakdown            JSONB           NOT NULL,
    rejection_reason     TEXT            NULL,
    PRIMARY KEY (decision_id, timestamp)
);
SELECT create_hypertable('decision_log', 'timestamp', if_not_exists => TRUE);

CREATE TRIGGER trg_decision_log_immutable
BEFORE UPDATE OR DELETE ON decision_log
FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();

-- Immutable multi-account wave allocation log
CREATE TABLE IF NOT EXISTS wave_allocation_log (
    wave_id                      TEXT            NOT NULL,
    created_at                   TIMESTAMPTZ     NOT NULL,
    symbol                       TEXT            NOT NULL,
    side                         TEXT            NULL,
    approved                     BOOLEAN         NOT NULL,
    reference_price              NUMERIC(28, 10) NOT NULL,
    entry_side_liquidity_usdt    NUMERIC(28, 10) NOT NULL,
    exit_side_liquidity_usdt     NUMERIC(28, 10) NOT NULL,
    aggregate_liquidity_cap_usdt NUMERIC(28, 10) NOT NULL,
    total_desired_notional_usdt  NUMERIC(28, 10) NOT NULL,
    total_approved_notional_usdt NUMERIC(28, 10) NOT NULL,
    total_approved_quantity      NUMERIC(28, 10) NOT NULL,
    regime_label                 TEXT            NOT NULL,
    risk_multiplier              NUMERIC(10, 6)  NOT NULL,
    rejection_reason             TEXT            NULL,
    PRIMARY KEY (wave_id, created_at)
);
SELECT create_hypertable('wave_allocation_log', 'created_at', if_not_exists => TRUE);

CREATE TRIGGER trg_wave_allocation_log_immutable
BEFORE UPDATE OR DELETE ON wave_allocation_log
FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();

-- Immutable live execution telemetry log (training fuel for Tri-Layer V3.5)
CREATE TABLE IF NOT EXISTS execution_telemetry_log (
    client_order_id         TEXT            NOT NULL,
    recorded_at             TIMESTAMPTZ     NOT NULL,
    wave_id                 TEXT            NOT NULL,
    account_id              TEXT            NOT NULL,
    sleeve                  TEXT            NOT NULL,
    symbol                  TEXT            NOT NULL,
    side                    TEXT            NOT NULL,
    outcome                 TEXT            NOT NULL,
    exchange_order_id       TEXT            NULL,
    requested_quantity      NUMERIC(28, 10) NOT NULL,
    filled_quantity         NUMERIC(28, 10) NOT NULL,
    fill_ratio              NUMERIC(12, 8)  NOT NULL,
    intended_price          NUMERIC(28, 10) NOT NULL,
    avg_fill_price          NUMERIC(28, 10) NULL,
    mark_price_at_entry     NUMERIC(28, 10) NULL,
    funding_rate_at_entry   NUMERIC(18, 10) NULL,
    spread_pct_at_submit    NUMERIC(18, 10) NOT NULL,
    realized_slippage_bps   NUMERIC(18, 6)  NULL,
    entry_role              TEXT            NOT NULL,
    maker_assumed           BOOLEAN         NOT NULL,
    estimated_fee_usdt      NUMERIC(28, 10) NOT NULL,
    submit_to_terminal_ms   INTEGER         NOT NULL CHECK (submit_to_terminal_ms >= 0),
    sl_order_id             TEXT            NULL,
    tp_order_id             TEXT            NULL,
    sl_protected            BOOLEAN         NOT NULL,
    emergency_close_order_id TEXT           NULL,
    note                    TEXT            NOT NULL DEFAULT '',
    PRIMARY KEY (client_order_id, recorded_at)
);
SELECT create_hypertable('execution_telemetry_log', 'recorded_at', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS idx_exec_tel_account_time
ON execution_telemetry_log (account_id, recorded_at DESC);

CREATE TRIGGER trg_execution_telemetry_log_immutable
BEFORE UPDATE OR DELETE ON execution_telemetry_log
FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();

-- Immutable zero-trust security audit log (ZERO secret material)
CREATE TABLE IF NOT EXISTS security_audit_log (
    event_id            UUID        NOT NULL,
    timestamp           TIMESTAMPTZ NOT NULL,
    action              TEXT        NOT NULL,
    account_id          TEXT        NOT NULL,
    exchange_id         TEXT        NOT NULL,
    actor               TEXT        NOT NULL,
    key_version         TEXT        NULL,
    api_key_fingerprint CHAR(12)    NULL,
    success             BOOLEAN     NOT NULL,
    detail              TEXT        NOT NULL DEFAULT '',
    PRIMARY KEY (event_id, timestamp)
);
SELECT create_hypertable('security_audit_log', 'timestamp', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS idx_sec_audit_account_time
ON security_audit_log (account_id, timestamp DESC);

CREATE TRIGGER trg_security_audit_log_immutable
BEFORE UPDATE OR DELETE ON security_audit_log
FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();