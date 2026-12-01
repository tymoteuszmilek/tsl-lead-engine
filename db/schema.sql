CREATE TABLE IF NOT EXISTS companies (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    place_id TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    website TEXT,
    domain TEXT,
    maps_url TEXT,
    address TEXT,
    country_code TEXT,
    category_id TEXT,
    categories TEXT[],
    phone_maps TEXT,
    phones_website TEXT[] DEFAULT '{}',
    contacts_json JSONB NOT NULL DEFAULT '[]'::jsonb,

    website_text TEXT,
    website_scraped_at TIMESTAMPTZ,
    scraped_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Pipeline (Krok 1a + Krok 2 z TTL 60 dni)
    pipeline_status TEXT NOT NULL DEFAULT 'RAW',
    reject_reason TEXT,
    is_road_tsl BOOLEAN,
    estimated_employees INTEGER,
    estimated_dispatchers INTEGER,
    transport_type TEXT,
    static_score NUMERIC(5, 2),

    hiring_signal TEXT,
    dispatcher_openings_count INTEGER NOT NULL DEFAULT 0,
    intent_score NUMERIC(5, 2),
    total_score NUMERIC(5, 2),
    call_hook TEXT,
    ai_notes TEXT,
    intent_sources TEXT[] DEFAULT '{}',
    intent_checked_at TIMESTAMPTZ,
    intent_expires_at TIMESTAMPTZ,

    -- Custom CRM (dialer / kolejka / notatki)
    crm_status TEXT NOT NULL DEFAULT 'NEW',
    next_call_at TIMESTAMPTZ,
    user_notes TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_companies_status ON companies (pipeline_status);
CREATE INDEX IF NOT EXISTS idx_companies_crm_queue ON companies (pipeline_status, crm_status, next_call_at);
CREATE INDEX IF NOT EXISTS idx_companies_total_score ON companies (total_score DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_companies_intent_expires ON companies (intent_expires_at);
CREATE INDEX IF NOT EXISTS idx_companies_domain ON companies (domain);

CREATE TABLE IF NOT EXISTS script_versions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_tag TEXT UNIQUE NOT NULL,
    script_body TEXT NOT NULL,
    icp_weights_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    change_reason TEXT,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS call_logs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    script_version_id BIGINT REFERENCES script_versions(id) ON DELETE SET NULL,
    called_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    outcome TEXT NOT NULL,
    contact_persona TEXT NOT NULL DEFAULT 'OTHER',
    anonymized_transcript TEXT,
    voice_summary TEXT,
    ai_feedback TEXT,
    recording_name TEXT,
    analyzed_in_version_id BIGINT REFERENCES script_versions(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_call_logs_company ON call_logs (company_id, called_at DESC);
CREATE INDEX IF NOT EXISTS idx_call_logs_pending_carbon ON call_logs (analyzed_in_version_id, outcome);

CREATE TABLE IF NOT EXISTS tasks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    due_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'OPEN',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tasks_open ON tasks (status, due_at ASC NULLS LAST);

CREATE TABLE IF NOT EXISTS usage_logs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    company_id BIGINT REFERENCES companies(id) ON DELETE SET NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    search_queries INTEGER NOT NULL DEFAULT 0,
    audio_seconds NUMERIC(8, 2) NOT NULL DEFAULT 0,
    cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
    meta_json JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_usage_logs_created ON usage_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_logs_source ON usage_logs (source);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);