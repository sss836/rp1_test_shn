-- Additive migration. Stop old MTBF workers before applying, then start new workers.
-- No acquisition, approval or exposure-eligibility rules change.
ALTER TABLE reliability.recompute_job
    ADD COLUMN input_generation bigint NOT NULL DEFAULT 1 CHECK (input_generation > 0),
    ADD COLUMN claimed_generation bigint NOT NULL DEFAULT 0 CHECK (claimed_generation >= 0);

CREATE INDEX idx_recompute_processing_lease
    ON reliability.recompute_job(locked_at, id) WHERE status = 'PROCESSING';

CREATE OR REPLACE FUNCTION reliability.enqueue_campaign_recompute(
    p_campaign_id bigint,
    p_scope_id bigint,
    p_reason text,
    p_idempotency_key text DEFAULT NULL
)
RETURNS reliability.recompute_job
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, reliability, iam
AS $$
DECLARE
    v_job reliability.recompute_job;
    v_key text := 'campaign:' || p_campaign_id::text || ':scope:' || p_scope_id::text;
BEGIN
    IF NOT (iam.is_internal_service() OR iam.can_access_campaign(p_campaign_id, true)) THEN
        RAISE EXCEPTION 'campaign write access denied' USING ERRCODE = '42501';
    END IF;

    IF p_idempotency_key IS NOT NULL AND btrim(p_idempotency_key) <> '' THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(
            p_campaign_id::text || ':' || p_scope_id::text || ':' || p_idempotency_key, 0
        ));
        SELECT * INTO v_job
        FROM reliability.recompute_job
        WHERE campaign_id = p_campaign_id
          AND scope_id = p_scope_id
          AND (
              payload ->> 'idempotency_key' = p_idempotency_key
              OR coalesce(payload -> 'idempotency_keys', '[]'::jsonb) ? p_idempotency_key
          )
        ORDER BY id DESC
        LIMIT 1;
        IF v_job.id IS NOT NULL THEN
            RETURN v_job;
        END IF;
    END IF;

    INSERT INTO reliability.recompute_job (
        campaign_id, scope_id, job_key, resource_kind, resource_key,
        reason, payload, status, available_at
    ) VALUES (
        p_campaign_id, p_scope_id, v_key,
        'test.test_campaign', p_campaign_id::text,
        p_reason,
        jsonb_strip_nulls(jsonb_build_object(
            'campaign_id', p_campaign_id,
            'scope_id', p_scope_id,
            'idempotency_key', nullif(btrim(p_idempotency_key), '')
        )),
        'PENDING', clock_timestamp()
    )
    ON CONFLICT (job_key) WHERE job_key <> '' AND status IN ('PENDING', 'PROCESSING')
    DO UPDATE SET
        reason = EXCLUDED.reason,
        input_generation = reliability.recompute_job.input_generation + 1,
        requested_at = clock_timestamp(),
        updated_at = clock_timestamp(),
        payload = CASE
            WHEN EXCLUDED.payload ? 'idempotency_key' THEN
                reliability.recompute_job.payload || jsonb_build_object(
                    'idempotency_keys',
                    coalesce(reliability.recompute_job.payload -> 'idempotency_keys', '[]'::jsonb)
                    || jsonb_build_array(EXCLUDED.payload ->> 'idempotency_key')
                )
            ELSE reliability.recompute_job.payload
        END
    RETURNING * INTO v_job;

    RETURN v_job;
END;
$$;

-- Expired claims are reclaimed without waiting on active publication transactions.
CREATE OR REPLACE FUNCTION reliability.claim_recompute_job(p_worker_id text)
RETURNS SETOF reliability.recompute_job
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, reliability
AS $$
BEGIN
    UPDATE reliability.recompute_job j
    SET status = CASE WHEN j.input_generation = j.claimed_generation
                              AND j.attempts >= j.max_attempts THEN 'DEAD_LETTER' ELSE 'PENDING' END,
        attempts = CASE WHEN j.input_generation <> j.claimed_generation THEN 0 ELSE j.attempts END,
        available_at = clock_timestamp(),
        completed_at = CASE WHEN j.input_generation = j.claimed_generation
                                    AND j.attempts >= j.max_attempts THEN clock_timestamp() ELSE NULL END,
        locked_by = NULL, locked_at = NULL,
        last_error = 'Worker lease expired; recovery scheduled', updated_at = clock_timestamp()
    WHERE j.id IN (
        SELECT id FROM reliability.recompute_job
        WHERE status = 'PROCESSING'
          AND (locked_at IS NULL OR locked_at < statement_timestamp() - interval '15 minutes')
          -- A live calculation holds this transaction lock, but never a job row lock.
          AND pg_try_advisory_xact_lock(hashtextextended('mtbf-job:' || id::text, 0))
        FOR UPDATE SKIP LOCKED
    );
    RETURN QUERY
    UPDATE reliability.recompute_job
    SET status = 'PROCESSING',
        attempts = CASE WHEN input_generation <> claimed_generation THEN 1 ELSE attempts + 1 END,
        claimed_generation = input_generation,
        locked_by = p_worker_id, locked_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE id = (
        SELECT id FROM reliability.recompute_job
        WHERE status = 'PENDING' AND available_at <= clock_timestamp()
        ORDER BY priority, requested_at, id
        FOR UPDATE SKIP LOCKED LIMIT 1
    ) RETURNING *;
END;
$$;
