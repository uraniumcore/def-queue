-- =====================================================================
-- @def_queue_bot v2 — Hardened Supabase Schema (Postgres + RLS + RPC)
-- Paste & run once in Supabase Dashboard -> SQL Editor
-- =====================================================================

BEGIN;

-- 1. Core tables
CREATE TABLE IF NOT EXISTS public.bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.users (
    user_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT NOT NULL,
    last_name TEXT,
    full_name TEXT NOT NULL,
    dm_chat_id BIGINT,
    notify_turn BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_users_username_lower
    ON public.users (lower(username));

CREATE TABLE IF NOT EXISTS public.moderators (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT UNIQUE,
    username TEXT UNIQUE,
    label TEXT,
    added_by BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_mod_target CHECK (user_id IS NOT NULL OR username IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS public.day_unlocks (
    target_date DATE PRIMARY KEY,
    unlock_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.queues (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    thread_id BIGINT,
    message_id BIGINT,
    course TEXT NOT NULL CHECK (course IN ('ISF', 'CDC', 'SVV', 'GM', 'PM')),
    session_date DATE NOT NULL,
    session_start TIMESTAMPTZ NOT NULL,
    session_end TIMESTAMPTZ NOT NULL,
    room TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '' CHECK (char_length(label) <= 40),
    title TEXT NOT NULL CHECK (char_length(title) <= 160),
    is_locked BOOLEAN NOT NULL DEFAULT FALSE,
    is_archived BOOLEAN NOT NULL DEFAULT FALSE,
    creator_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_queues_active_session
    ON public.queues (is_archived, session_date, session_start);

CREATE TABLE IF NOT EXISTS public.queue_entries (
    id BIGSERIAL PRIMARY KEY,
    queue_id BIGINT NOT NULL REFERENCES public.queues(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT,
    full_name TEXT NOT NULL,
    username TEXT,
    status TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'done')),
    sort_key DOUBLE PRECISION NOT NULL,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    done_at TIMESTAMPTZ,
    CONSTRAINT uq_queue_user UNIQUE (queue_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_queue_entries_order
    ON public.queue_entries (queue_id, status, sort_key);

CREATE TABLE IF NOT EXISTS public.swap_requests (
    id BIGSERIAL PRIMARY KEY,
    queue_id BIGINT NOT NULL REFERENCES public.queues(id) ON DELETE CASCADE,
    from_user_id BIGINT NOT NULL,
    to_user_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'declined')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Single-row pulse table (zero PII) so GitHub Pages gets instant Realtime triggers
CREATE TABLE IF NOT EXISTS public.public_pulse (
    id INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO public.public_pulse (id, updated_at)
VALUES (1, now())
ON CONFLICT (id) DO NOTHING;

-- Seed default moderators for IT-2406 (Aliya @liiyalish, Nurdaulet @nurrrd4ulet)
INSERT INTO public.moderators (user_id, username, label, added_by)
VALUES
    (NULL, 'liiyalish', 'Aliya (Head Student)', 839329360),
    (6338788301, 'nurrrd4ulet', 'Nurdaulet', 839329360)
ON CONFLICT DO NOTHING;

-- 2. Trigger to bump public_pulse whenever queues or entries change
CREATE OR REPLACE FUNCTION public.bump_public_pulse()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    UPDATE public.public_pulse SET updated_at = now() WHERE id = 1;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_pulse_queues ON public.queues;
CREATE TRIGGER trg_pulse_queues
AFTER INSERT OR UPDATE OR DELETE ON public.queues
FOR EACH STATEMENT EXECUTE FUNCTION public.bump_public_pulse();

DROP TRIGGER IF EXISTS trg_pulse_entries ON public.queue_entries;
CREATE TRIGGER trg_pulse_entries
AFTER INSERT OR UPDATE OR DELETE ON public.queue_entries
FOR EACH STATEMENT EXECUTE FUNCTION public.bump_public_pulse();

-- 3. Strict Row Level Security (lock down ALL base tables from anon/authenticated)
ALTER TABLE public.bot_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.moderators ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.day_unlocks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.queues ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.queue_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.swap_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.public_pulse ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON public.bot_settings FROM anon, authenticated;
REVOKE ALL ON public.users FROM anon, authenticated;
REVOKE ALL ON public.moderators FROM anon, authenticated;
REVOKE ALL ON public.day_unlocks FROM anon, authenticated;
REVOKE ALL ON public.queues FROM anon, authenticated;
REVOKE ALL ON public.queue_entries FROM anon, authenticated;
REVOKE ALL ON public.swap_requests FROM anon, authenticated;
REVOKE ALL ON public.public_pulse FROM anon, authenticated;

-- Allow anon read-only access ONLY to public_pulse (for Realtime WebSocket notifications)
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO service_role;

GRANT SELECT ON public.public_pulse TO anon;
DROP POLICY IF EXISTS allow_anon_read_pulse ON public.public_pulse;
CREATE POLICY allow_anon_read_pulse
    ON public.public_pulse
    FOR SELECT
    TO anon
    USING (true);

-- 4. Sanitized Read-Only RPC for GitHub Pages Calendar
--    - Never exposes unlock_at, user_id, @username, last_name, dm_chat_id, or chat_id!
--    - Returns first_name only (appending 1-letter last initial ONLY on same-queue first_name collision).
CREATE OR REPLACE FUNCTION public.get_public_calendar_state()
RETURNS JSONB
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
WITH open_days AS (
    SELECT COALESCE(jsonb_agg(target_date::text ORDER BY target_date), '[]'::jsonb) AS dates
    FROM public.day_unlocks
    WHERE unlock_at <= now()
),
formatted_entries AS (
    SELECT
        e.queue_id,
        e.status,
        e.sort_key,
        e.done_at,
        e.id,
        CASE
            WHEN COUNT(*) OVER (
                PARTITION BY e.queue_id, lower(btrim(e.first_name))
            ) > 1 AND COALESCE(btrim(e.last_name), '') <> ''
            THEN btrim(e.first_name) || ' ' || left(btrim(e.last_name), 1) || '.'
            ELSE btrim(e.first_name)
        END AS public_name
    FROM public.queue_entries e
    JOIN public.queues q ON q.id = e.queue_id
    WHERE q.session_date >= ((now() AT TIME ZONE 'Asia/Almaty')::date - INTERVAL '14 days')
),
queue_json AS (
    SELECT
        q.id,
        q.course,
        q.session_date::text AS session_date,
        q.session_start,
        q.session_end,
        q.room,
        q.label,
        q.is_locked,
        q.is_archived,
        COALESCE(
            (
                SELECT jsonb_agg(fe.public_name ORDER BY fe.sort_key ASC, fe.id ASC)
                FROM formatted_entries fe
                WHERE fe.queue_id = q.id AND fe.status = 'waiting'
            ),
            '[]'::jsonb
        ) AS waiting,
        COALESCE(
            (
                SELECT jsonb_agg(fe.public_name ORDER BY fe.done_at ASC NULLS LAST, fe.id ASC)
                FROM formatted_entries fe
                WHERE fe.queue_id = q.id AND fe.status = 'done'
            ),
            '[]'::jsonb
        ) AS done
    FROM public.queues q
    WHERE q.session_date >= ((now() AT TIME ZONE 'Asia/Almaty')::date - INTERVAL '14 days')
    ORDER BY q.session_start ASC, q.id ASC
)
SELECT jsonb_build_object(
    'server_time', now(),
    'open_dates', (SELECT dates FROM open_days),
    'queues', COALESCE((SELECT jsonb_agg(to_jsonb(qj)) FROM queue_json qj), '[]'::jsonb)
);
$$;

REVOKE ALL ON FUNCTION public.get_public_calendar_state() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.get_public_calendar_state() TO anon, authenticated, service_role;

COMMIT;

-- Enable Supabase Realtime on public_pulse (ignore error if already added)
DO $$
BEGIN
    ALTER PUBLICATION supabase_realtime ADD TABLE public.public_pulse;
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;
