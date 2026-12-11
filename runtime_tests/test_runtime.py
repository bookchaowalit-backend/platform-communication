import io
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from platform_backend_core import Database, MigrationRunner
from platform_backend_core.testing import temporary_database
from psycopg import OperationalError

from platform_communication import __main__ as cli
from platform_communication import _heartbeat
from platform_communication.adapters import (
    DeliveryError,
    FCMAdapter,
    ResendAdapter,
    TelegramAdapter,
    TwilioAdapter,
    render_template,
)
from platform_communication.migrations import MIGRATIONS
from platform_communication.store import Conflict, OutboxStore
from platform_communication.worker import DeliveryWorker


@pytest.fixture
def database():
    dsn=os.environ.get('PLATFORM_TEST_DSN')
    if not dsn: pytest.skip('explicit disposable PostgreSQL DSN required')
    with temporary_database(dsn,prefix='msg_') as temp:
        MigrationRunner(temp.admin_dsn,namespace='communication').apply(MIGRATIONS)
        temp.grant_schema('public')
        db=Database(temp.runtime_dsn)
        yield db,temp
        db.close()

def test_outbox_concurrent_idempotency_and_tenants(database):
    db,_=database;s=OutboxStore(db);w=uuid4()
    def create(_):return s.create(w,'one','email','a@example.invalid','hello','plain')['id']
    with ThreadPoolExecutor(max_workers=4) as p:ids=list(p.map(create,range(4)))
    assert len(set(ids))==1 and s.get(uuid4(),ids[0]) is None
    with pytest.raises(Conflict):s.create(w,'one','email','a@example.invalid','changed','plain')
    assert len(s.list(w))==1

def test_claim_fencing_and_recovery(database):
    db,_=database;s=OutboxStore(db);w=uuid4()
    for i in range(4):s.create(w,str(i),'email','a@example.invalid','hi','plain')
    with ThreadPoolExecutor(max_workers=4) as p:leases=list(p.map(lambda _:s.claim(w),range(4)))
    assert len({x['id'] for x in leases})==4
    old=leases[0]
    with db.transaction(w) as c:c.execute("UPDATE message_outbox SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",(old['id'],))
    fresh=s.claim(w)
    assert fresh['id']==old['id'] and fresh['lease_token']!=old['lease_token']
    assert not s.mark_sending(w,old['id'],old['lease_token'])
    assert s.mark_sending(w,fresh['id'],fresh['lease_token'])
    with db.transaction(w) as c:c.execute("UPDATE message_outbox SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",(fresh['id'],))
    assert s.claim(w) is None
    assert s.get(w,fresh['id'])['status']=='uncertain'

def test_worker_persists_before_send_and_ambiguity_stops_retry(database):
    db,_=database;s=OutboxStore(db);w=uuid4();row=s.create(w,'send','email','a@example.invalid','hi','plain')
    class Adapter:
        configured=True
        def send(self,message):
            assert s.get(w,message['id'])['status']=='sending'
            raise DeliveryError('uncertain')
    worker=DeliveryWorker(s,{'email':Adapter()});assert worker.run_one(w)
    assert s.get(w,row['id'])['status']=='uncertain' and not worker.run_one(w)

def test_retry_dead_and_success(database):
    db,_=database;s=OutboxStore(db);w=uuid4();row=s.create(w,'retry','sms','+12025550123','hi','plain',max_attempts=2)
    class Rejected:
        configured=True
        def send(self,message):raise DeliveryError('retry')
    worker=DeliveryWorker(s,{'sms':Rejected()});worker.run_one(w)
    assert s.get(w,row['id'])['status']=='queued'
    assert s.delivery_alerts(w) == (0, [])
    with db.transaction(w) as c:c.execute('UPDATE message_outbox SET run_at=clock_timestamp()')
    worker.run_one(w);assert s.get(w,row['id'])['status']=='dead'
    assert s.delivery_alerts(w) == (0, [row["id"]])
    class Delivered:
        configured=True
        def send(self,message):return 'provider-fixture-id'
    row=s.create(w,'ok','email','a@example.invalid','hi','plain')
    DeliveryWorker(s,{'email':Delivered()}).run_one(w)
    assert s.get(w,row['id'])['status']=='delivered'


def test_cron_reports_delivery_issues_until_the_monitor_records_them(database, monkeypatch):
    db, temp = database
    store = OutboxStore(db)
    workspace, other_workspace = uuid4(), uuid4()
    uncertain = store.create(workspace, "ambiguous", "telegram", "-123", "synthetic", "plain")
    dead = store.create(workspace, "permanent", "telegram", "-456", "synthetic", "plain")
    foreign = store.create(other_workspace, "other", "telegram", "-789", "synthetic", "plain")
    lease = store.claim(other_workspace)
    assert store.mark_sending(other_workspace, foreign["id"], lease["lease_token"])
    assert store.finish(other_workspace, foreign["id"], lease["lease_token"], "dead")

    class FixtureAdapter:
        configured = True

        def send(self, message):
            if message["id"] == uncertain["id"]:
                raise DeliveryError("uncertain")
            raise DeliveryError("dead")

    attempts = []
    send = _heartbeat.send

    def post(request, timeout):
        attempts.append(json.loads(request.data))
        if len(attempts) == 1:
            raise OSError("monitor unavailable")
        if len(attempts) == 2:
            return io.BytesIO(b"unexpected proxy response")
        return io.BytesIO(b'{"recorded":true}')

    def capture(ok, handled, **delivery):
        return send(
            ok, handled, **delivery,
            env={"HEARTBEAT_URL": "https://monitor.example/heartbeat/communication-worker",
                 "HEARTBEAT_TOKEN": "fixture"},
            opener=post,
        )

    monkeypatch.setattr("platform_communication.adapters.configured_adapters",
                        lambda: {"telegram": FixtureAdapter()})
    monkeypatch.setattr(_heartbeat, "send", capture)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["platform_communication", "worker", "--until-empty"])
    monkeypatch.setenv("DATABASE_URL", temp.runtime_dsn)
    monkeypatch.setenv("COMMUNICATION_WORKSPACE_ID", str(workspace))

    cli.main()
    assert store.get(workspace, uncertain["id"])["status"] == "uncertain"
    assert store.get(workspace, dead["id"])["status"] == "dead"
    assert attempts == [{
        "ok": False, "cron_ok": True, "handled": 2,
        "failed": ["delivery_uncertain", "delivery_dead"],
        "delivery": {"uncertain": 1, "unreported_dead": 1},
    }]
    cli.main()
    assert attempts[-1] == {**attempts[0], "handled": 0}

    def fail_acknowledgement(*_args):
        raise OperationalError("store temporarily unavailable")

    with monkeypatch.context() as ack_failure:
        ack_failure.setattr(OutboxStore, "acknowledge_dead_alerts", fail_acknowledgement)
        cli.main()
    assert attempts[-1] == {**attempts[0], "handled": 0}
    cli.main()
    assert attempts[-1] == {**attempts[0], "handled": 0}
    cli.main()
    assert attempts[-1] == {
        "ok": False, "cron_ok": True, "handled": 0,
        "failed": ["delivery_uncertain"],
        "delivery": {"uncertain": 1, "unreported_dead": 0},
    }
    assert len(attempts) == 5
    assert store.get(workspace, dead["id"])["status"] == "dead"
    assert store.delivery_alerts(other_workspace) == (0, [foreign["id"]])


def test_expired_leases_surface_both_delivery_outcomes(database):
    db, _ = database
    store = OutboxStore(db)
    workspace = uuid4()
    first = store.create(workspace, "expired-sending", "email", "a@example.invalid",
                         "synthetic", "plain", max_attempts=1)
    sending = store.claim(workspace)
    assert store.mark_sending(workspace, first["id"], sending["lease_token"])
    second = store.create(workspace, "expired-lease", "email", "b@example.invalid",
                          "synthetic", "plain", max_attempts=1)
    assert store.claim(workspace)["id"] == second["id"]
    with db.transaction(workspace) as conn:
        conn.execute("UPDATE message_outbox SET lease_until=clock_timestamp()-interval '1 second'")
    assert store.claim(workspace) is None
    assert store.delivery_alerts(workspace) == (1, [second["id"]])


def test_acknowledgement_is_limited_to_the_reported_workspace_and_rows(database):
    db, _ = database
    store = OutboxStore(db)
    workspace, other_workspace = uuid4(), uuid4()

    def produce_dead(workspace, key):
        row = store.create(workspace, key, "telegram", "-123", "synthetic", "plain")
        claim = store.claim(workspace)
        assert store.mark_sending(workspace, row["id"], claim["lease_token"])
        assert store.finish(workspace, row["id"], claim["lease_token"], "dead")
        return row["id"]

    reported = produce_dead(workspace, "reported")
    assert store.delivery_alerts(workspace) == (0, [reported])
    later = produce_dead(workspace, "during-post")
    foreign = produce_dead(other_workspace, "other-workspace")
    store.acknowledge_dead_alerts(workspace, [reported, foreign])
    assert store.delivery_alerts(workspace) == (0, [later])
    assert store.delivery_alerts(other_workspace) == (0, [foreign])


def test_oldest_pending_delivery_failures_are_reported_in_bounded_batches(database):
    db, _ = database
    store, workspace = OutboxStore(db), uuid4()
    with db.transaction(workspace) as conn:
        rows = conn.execute(
            """INSERT INTO message_outbox(
                workspace_id,id,event_key,fingerprint,channel,recipient,body,template,
                max_attempts,status,recipient_hash,created_at,delivery_alert_pending
            )
            SELECT %s,gen_random_uuid(),'alert-'||n,'fingerprint','telegram','-123','synthetic','plain',
                1,'dead','recipient-hash',now()+n*interval '1 second',true
            FROM generate_series(1,501) AS n
            RETURNING id,created_at""",
            (workspace,),
        ).fetchall()
    oldest_first = [row[0] for row in sorted(rows, key=lambda row: row[1])]
    assert store.delivery_alerts(workspace) == (0, oldest_first[:500])
    store.acknowledge_dead_alerts(workspace, oldest_first[:500])
    assert store.delivery_alerts(workspace) == (0, oldest_first[500:])


def test_migration_keeps_old_dead_rows_without_reporting_them_as_new():
    dsn = os.environ.get("PLATFORM_TEST_DSN")
    if not dsn:
        pytest.skip("explicit disposable PostgreSQL DSN required")
    with temporary_database(dsn, prefix="msg_upgrade_") as temp:
        runner = MigrationRunner(temp.admin_dsn, namespace="communication")
        runner.apply(MIGRATIONS[:3])
        temp.grant_schema("public")
        db = Database(temp.runtime_dsn)
        try:
            store, workspace = OutboxStore(db), uuid4()
            old = store.create(workspace, "historic", "telegram", "-123", "archive fixture", "plain")
            with db.transaction(workspace) as conn:
                conn.execute("UPDATE message_outbox SET status='dead' WHERE id=%s", (old["id"],))
            assert not store.ready()
            runner.apply(MIGRATIONS)
            assert store.ready()
            assert store.get(workspace, old["id"])["status"] == "dead"
            assert store.delivery_alerts(workspace) == (0, [])
        finally:
            db.close()


def test_validation_templates_and_disabled_adapters(database):
    db,_=database;s=OutboxStore(db)
    assert render_template('html','<script>')=='<p>&lt;script&gt;</p>'
    with pytest.raises(ValueError):s.create(uuid4(),'x','email','https://evil','hi','plain')
    with pytest.raises(ValueError):render_template('../../file','hi')
    assert not ResendAdapter().configured and not TwilioAdapter().configured and not FCMAdapter().configured and not TelegramAdapter().configured

def test_disabled_provider_send_fails_generic():
    m={'id':uuid4(),'recipient':'a@example.invalid','body':'hi','template':'plain'}
    for adapter in [ResendAdapter(),TwilioAdapter(),FCMAdapter(),TelegramAdapter()]:
        with pytest.raises(DeliveryError,match='Delivery unavailable'):adapter.send(m)

def test_workspace_pending_queue_is_bounded_and_replay_survives_limit(database):
    from platform_communication.store import QueueFull
    db,_=database;w=uuid4();s=OutboxStore(db,max_pending=2)
    s.create(w,'one','email','a@example.invalid','hi','plain')
    s.create(w,'two','email','a@example.invalid','hi','plain')
    assert s.create(w,'one','email','a@example.invalid','hi','plain')['status']=='queued'
    with pytest.raises(QueueFull):s.create(w,'three','email','a@example.invalid','hi','plain')

def test_outbox_force_rls_rejects_foreign_write_and_stale_finish(database):
    import psycopg
    db,_=database;w=uuid4();s=OutboxStore(db)
    with db.transaction(w) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("INSERT INTO message_outbox(workspace_id,id,event_key,fingerprint,channel,recipient,body,template,max_attempts) VALUES (%s,%s,'foreign','fixture','email','a@example.invalid','hi','plain',1)",(uuid4(),uuid4()))
    row=s.create(w,'fenced','email','a@example.invalid','hi','plain');lease=s.claim(w)
    assert s.mark_sending(w,row['id'],lease['lease_token'])
    assert not s.finish(w,row['id'],uuid4(),'delivered')
    assert s.get(w,row['id'])['status']=='sending'
    with db.transaction(w) as c:c.execute("UPDATE message_outbox SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",(row['id'],))
    assert not s.finish(w,row['id'],lease['lease_token'],'delivered')
