-- 精量位补训：残墨档抽签 + 袋装分歧选版 + 量液牌领牌/实耗/封批回读。
CREATE TABLE metering_batches (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    name text,
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    created_by uuid REFERENCES users(id),
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 200),
    bucket_width integer NOT NULL DEFAULT 20 CHECK (bucket_width BETWEEN 5 AND 100),
    seed bigint NOT NULL,
    parameters jsonb NOT NULL CHECK (jsonb_typeof(parameters) = 'object'),
    candidate_rows jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(candidate_rows) = 'array'),
    known_tiers jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(known_tiers) = 'array'),
    arrival_seq integer NOT NULL DEFAULT 0 CHECK (arrival_seq >= 0),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','sealed')),
    shift_label text,
    sealed_at timestamptz,
    training_dataset_id uuid REFERENCES datasets(id),
    training_run_id uuid REFERENCES runs(id),
    training_submitted_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'sealed') = (sealed_at IS NOT NULL)),
    CHECK ((training_run_id IS NOT NULL) = (training_submitted_at IS NOT NULL))
);

CREATE TABLE metering_cards (
    id uuid PRIMARY KEY,
    batch_id uuid NOT NULL REFERENCES metering_batches(id) ON DELETE CASCADE,
    position integer NOT NULL CHECK (position BETWEEN 1 AND 200),
    sample_id text NOT NULL,
    tier_key text NOT NULL,
    tier_index integer NOT NULL CHECK (tier_index >= 0),
    tier_label text NOT NULL,
    selection text NOT NULL CHECK (selection IN ('lottery','disagreement')),
    disagreement_score double precision,
    draw_detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(draw_detail) = 'object'),
    state text NOT NULL DEFAULT 'offered' CHECK (state IN ('offered','claimed','measured','void')),
    claim_key text,
    claim_token uuid,
    claim_shift text,
    claimed_by uuid REFERENCES users(id),
    claimed_at timestamptz,
    actual_strip_ml double precision CHECK (actual_strip_ml IS NULL OR actual_strip_ml BETWEEN 0 AND 650),
    measurement_note text CHECK (measurement_note IS NULL OR char_length(measurement_note) <= 300),
    measured_by uuid REFERENCES users(id),
    measured_at timestamptz,
    void_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state IN ('claimed','measured')) = (claimed_at IS NOT NULL AND claimed_by IS NOT NULL AND claim_token IS NOT NULL)),
    CHECK ((state = 'measured') = (measured_at IS NOT NULL AND measured_by IS NOT NULL AND actual_strip_ml IS NOT NULL))
);

-- 未作废的牌：同一批内位置与网版都不得重复占用（并发领牌的数据库兜底）。
CREATE UNIQUE INDEX metering_cards_position_active
    ON metering_cards (batch_id, position) WHERE state <> 'void';
CREATE UNIQUE INDEX metering_cards_sample_active
    ON metering_cards (batch_id, sample_id) WHERE state <> 'void';
CREATE INDEX metering_cards_batch_position ON metering_cards (batch_id, position);
CREATE INDEX metering_cards_state ON metering_cards (state, created_at);

CREATE TABLE metering_deferred_tiers (
    id uuid PRIMARY KEY,
    batch_id uuid NOT NULL REFERENCES metering_batches(id) ON DELETE CASCADE,
    tier_key text NOT NULL,
    tier_index integer NOT NULL CHECK (tier_index >= 0),
    tier_low double precision NOT NULL,
    tier_high double precision NOT NULL,
    reason text NOT NULL CHECK (reason IN ('capacity_shortage','slots_full_claimed')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','allocated')),
    resolved_batch_id uuid REFERENCES metering_batches(id),
    resolved_card_id uuid REFERENCES metering_cards(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE INDEX metering_deferred_pending ON metering_deferred_tiers (status, created_at, id);
CREATE INDEX metering_batches_recent ON metering_batches (created_at DESC, id DESC);
