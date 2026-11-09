"""Opt-in, disposable PostgreSQL contracts. Never use a platform database.

Run only against a new database named mtbf_recovery_test. The fixture creates
minimal schemas; it does not read environment DATABASE_URL or application data.
"""
from pathlib import Path
import os
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services.worker import _lock_owned_job, _requeue_changed_inputs, fail_job

URL = os.getenv("MTBF_RECOVERY_TEST_URL", "")
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not URL, reason="dedicated disposable MTBF database required")]


@pytest.fixture(scope="module")
def engine():
    engine = create_engine(URL)
    assert engine.url.database == "mtbf_recovery_test", "Refuse non-test database"
    with engine.begin() as db:
        db.execute(text("""
            CREATE SCHEMA reliability;
            CREATE SCHEMA iam;
            CREATE FUNCTION iam.is_internal_service() RETURNS boolean LANGUAGE sql AS 'SELECT true';
            CREATE FUNCTION iam.can_access_campaign(bigint, boolean) RETURNS boolean LANGUAGE sql AS 'SELECT true';
            CREATE TABLE reliability.recompute_job (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                campaign_id bigint, scope_id bigint, job_key text NOT NULL,
                resource_kind text NOT NULL, resource_key text NOT NULL,
                reason text NOT NULL, payload jsonb NOT NULL DEFAULT '{}',
                status text NOT NULL DEFAULT 'PENDING', attempts integer NOT NULL DEFAULT 0,
                max_attempts integer NOT NULL DEFAULT 5, priority integer NOT NULL DEFAULT 100,
                requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                locked_by text, locked_at timestamptz, completed_at timestamptz,
                last_error text NOT NULL DEFAULT '', updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
            );
            CREATE UNIQUE INDEX active_job ON reliability.recompute_job(job_key)
                WHERE job_key <> '' AND status IN ('PENDING', 'PROCESSING');
        """))
        source = Path(__file__).resolve().parents[2] / "database/sql/062_mtbf_job_recovery.sql"
        # Repository root may be mounted separately from the backend test root.
        if not source.exists():
            source = Path('/repo/database/sql/062_mtbf_job_recovery.sql')
        db.exec_driver_sql(source.read_text())
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def empty_queue(engine):
    with engine.begin() as db:
        db.execute(text("TRUNCATE reliability.recompute_job RESTART IDENTITY"))


def enqueue(engine, key=None):
    with engine.begin() as db:
        return dict(db.execute(text("SELECT * FROM reliability.enqueue_campaign_recompute(1, 1, 'test', :key)"), {"key": key}).mappings().one())


def claim(engine, worker="worker-a"):
    with engine.begin() as db:
        row = db.execute(text("SELECT * FROM reliability.claim_recompute_job(:worker)"), {"worker": worker}).mappings().first()
        return dict(row) if row else None


def current(engine):
    with engine.connect() as db:
        return dict(db.execute(text("SELECT * FROM reliability.recompute_job ORDER BY id DESC LIMIT 1")).mappings().one())


def expire(engine):
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET locked_at=clock_timestamp()-interval '16 minutes'"))


def test_crash_claim_recovered_and_stale_failure_fenced(engine):
    enqueue(engine)
    old = claim(engine)
    expire(engine)
    new = claim(engine, "worker-b")
    assert new["id"] == old["id"] and new["attempts"] == 2
    with Session(engine) as session, session.begin():
        assert _lock_owned_job(session, old) is None
        fail_job(session, old, RuntimeError("late failure"))
    assert current(engine)["locked_by"] == "worker-b"
    with Session(engine) as session, session.begin():
        assert _lock_owned_job(session, new)["id"] == new["id"]


def test_long_live_calculation_not_reclaimed_and_crash_releases_lock(engine):
    enqueue(engine)
    job = claim(engine)
    expire(engine)
    with engine.connect() as active:
        tx = active.begin()
        assert active.execute(text("SELECT pg_try_advisory_xact_lock(hashtextextended('mtbf-job:' || CAST(:id AS text),0))"), {"id":job["id"]}).scalar_one()
        assert claim(engine, "other") is None
        tx.rollback()  # equivalent to connection loss for transaction locks
    assert claim(engine, "other")["attempts"] == 2


def test_new_input_during_calculation_is_requeued(engine):
    enqueue(engine)
    job = claim(engine)
    assert enqueue(engine)["input_generation"] == job["input_generation"] + 1
    with Session(engine) as session, session.begin():
        now = _lock_owned_job(session, job)
        assert _requeue_changed_inputs(session, job, now)
    assert current(engine)["status"] == "PENDING"
    next_job = claim(engine)
    with Session(engine) as session, session.begin():
        assert not _requeue_changed_inputs(session, next_job, _lock_owned_job(session, next_job))


def test_idempotent_retry_does_not_invent_new_input(engine):
    first = enqueue(engine, "request-1")
    assert enqueue(engine, "request-1")["input_generation"] == first["input_generation"]
    assert enqueue(engine, "request-2")["input_generation"] == 2
    assert enqueue(engine, "request-2")["input_generation"] == 2


def test_failed_stale_input_requeues_instead_of_dead_letter(engine):
    enqueue(engine)
    job = claim(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts"))
    job = current(engine)
    enqueue(engine)
    with Session(engine) as session, session.begin():
        fail_job(session, job, ValueError("old input"))
    assert current(engine)["status"] == "PENDING" and current(engine)["attempts"] == 0


def test_retry_limit_is_explicit_dead_letter(engine):
    enqueue(engine)
    claim(engine)
    expire(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts"))
    assert claim(engine) is None
    assert current(engine)["status"] == "DEAD_LETTER"
    assert "lease expired" in current(engine)["last_error"]


def test_enqueue_during_publication_creates_successor(engine):
    enqueue(engine)
    job = claim(engine)
    started = threading.Event()
    result = []
    def append():
        started.set()
        result.append(enqueue(engine))
    with Session(engine) as session, session.begin():
        assert _lock_owned_job(session, job)
        thread = threading.Thread(target=append)
        thread.start()
        assert started.wait(2)
        session.execute(text("UPDATE reliability.recompute_job SET status='SUCCEEDED' WHERE id=:id"), {"id":job["id"]})
    thread.join(5)
    assert not thread.is_alive()
    assert result[0]["status"] == "PENDING" and result[0]["id"] != job["id"]


def test_parallel_claims_do_not_own_same_job(engine):
    enqueue(engine)
    barrier = threading.Barrier(2)
    jobs = []
    def take(worker):
        barrier.wait()
        jobs.append(claim(engine, worker))
    threads = [threading.Thread(target=take, args=(str(i),)) for i in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(5)
    assert sum(job is not None for job in jobs) == 1


def test_final_attempt_new_input_then_crash_receives_fresh_budget(engine):
    enqueue(engine)
    job = claim(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts"))
    enqueue(engine)
    expire(engine)
    recovered = claim(engine, "recovery")
    assert recovered is not None
    assert recovered["input_generation"] == job["input_generation"] + 1
    assert recovered["claimed_generation"] == recovered["input_generation"]
    assert recovered["attempts"] == 1 and recovered["completed_at"] is None
    # The new generation gets its own bounded budget, not unlimited retries.
    for expected in range(2, recovered["max_attempts"] + 1):
        expire(engine)
        assert claim(engine, "recovery")["attempts"] == expected
    expire(engine)
    assert claim(engine, "recovery") is None
    assert current(engine)["status"] == "DEAD_LETTER"


def test_pending_retry_new_generation_gets_fresh_budget(engine):
    enqueue(engine)
    job = claim(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts-1"))
    job = current(engine)
    with Session(engine) as session, session.begin():
        fail_job(session, job, ValueError("transient"))
    enqueue(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET available_at=clock_timestamp()"))
    retry = claim(engine)
    assert retry["attempts"] == 1 and retry["claimed_generation"] == retry["input_generation"]


def test_concurrent_enqueue_and_final_attempt_recovery_keeps_latest_input(engine):
    enqueue(engine)
    claim(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts"))
    expire(engine)
    barrier = threading.Barrier(2)
    outcomes = []
    def add():
        barrier.wait()
        outcomes.append(enqueue(engine))
    def recover():
        barrier.wait()
        outcomes.append(claim(engine, "recovery"))
    threads = [threading.Thread(target=add), threading.Thread(target=recover)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(5)
    assert len(outcomes) == 2
    latest = current(engine)
    # Either recover the changed generation or create a successor to the old
    # dead letter. Both serializations retain a runnable latest request.
    assert latest["status"] in {"PENDING", "PROCESSING"}
    if latest["status"] == "PENDING":
        latest = claim(engine, "recovery")
    assert latest["attempts"] == 1
    assert latest["claimed_generation"] == latest["input_generation"]


def test_superseded_claim_exits_before_loading_calculation_inputs(engine):
    from app.services.worker import process_job
    enqueue(engine)
    old = claim(engine)
    expire(engine)
    new = claim(engine, "new-worker")
    with Session(engine) as session, session.begin():
        # Minimal schema intentionally has no input tables: reading inputs fails.
        process_job(session, old)
    assert current(engine)["locked_by"] == new["locked_by"]


def test_current_claim_lock_contention_defers_without_spending_attempt(engine):
    from app.services.worker import process_job
    enqueue(engine)
    job = claim(engine)
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET attempts=max_attempts"))
    job = current(engine)
    with engine.begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mtbf-job:' || CAST(:id AS text),0))"), {"id": job["id"]})
        with Session(engine) as session, session.begin():
            process_job(session, job)
    now = current(engine)
    assert now["status"] == "PENDING" and now["attempts"] == job["attempts"] - 1
    with engine.begin() as db:
        db.execute(text("UPDATE reliability.recompute_job SET available_at=clock_timestamp()"))
    retry = claim(engine)
    assert retry["attempts"] == job["attempts"]


def test_superseded_claim_lock_contention_does_not_release_new_owner(engine):
    from app.services.worker import process_job
    enqueue(engine)
    old = claim(engine)
    expire(engine)
    new = claim(engine, "new-worker")
    with engine.begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mtbf-job:' || CAST(:id AS text),0))"), {"id": old["id"]})
        with Session(engine) as session, session.begin():
            process_job(session, old)
    assert current(engine)["status"] == "PROCESSING"
    assert current(engine)["locked_by"] == new["locked_by"]


def test_recovery_scan_uses_processing_partial_index_with_history(engine):
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO reliability.recompute_job(job_key,resource_kind,resource_key,reason,status)
            SELECT 'history-'||i, 'test', i::text, 'synthetic index test', 'SUCCEEDED'
            FROM generate_series(1,10000) AS i;
            INSERT INTO reliability.recompute_job(job_key,resource_kind,resource_key,reason,status,locked_at)
            VALUES ('expired','test','expired','synthetic index test','PROCESSING',clock_timestamp()-interval '16 minutes');
            ANALYZE reliability.recompute_job;
        """))
        plan = db.execute(text("""
            EXPLAIN SELECT id FROM reliability.recompute_job
            WHERE status='PROCESSING'
              AND (locked_at IS NULL OR locked_at < statement_timestamp()-interval '15 minutes')
              AND pg_try_advisory_xact_lock(hashtextextended('mtbf-job:' || id::text,0))
            FOR UPDATE SKIP LOCKED
        """)).scalars().all()
        assert 'idx_recompute_processing_lease' in '\n'.join(plan)
