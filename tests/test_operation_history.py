import json
import sqlite3

import pytest
from qq_v2_sdk import V2Error, digest
from support.delivery_fixtures import sending as sending
from support.payloads import NOW, observed

from v2.extensions.state import ExtensionStore
from v2.messaging.store import MESSAGE_POLICY_DEFAULTS, MessageStore, robot_key
from v2.models import RobotKey


@pytest.fixture
def ledger(tmp_path):
    clock = [NOW]
    store = MessageStore(tmp_path / "operations.db", clock=lambda: clock[0], operation_capacity=2)
    yield store, clock
    store.close()


def finish_send(store, chat, op_id, outcome="sent"):
    store.reserve(chat.route, None, "digest", op_id)
    if outcome != "not_sent":
        store.mark_in_flight(chat.route.robot, op_id)
    store.finish(chat.route.robot, op_id, outcome,
                 result={"message_id": "result-" + op_id} if outcome == "sent" else None)


def test_delivery_audit_tracks_attempts_without_sensitive_fields(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    store.reserve(chat.route, None, "digest", "audit-op")
    store.prepare_attempt(chat.route, None, "audit-op")
    store.finish(chat.route.robot, "audit-op", "rejected", error={
        "code": "qq_api_error", "phase": "rejected", "http_status": 403,
        "business_code": 40034105, "message": "secret-body", "details": {"openid": "user-openid"},
    })

    audit = store.delivery_audit(chat.route.robot)
    operation = next(row for row in audit["operations"] if row["operation_id"] == digest("audit-op"))
    assert audit["summary"]["rejected"] == 1
    assert operation["attempts"] == 1 and operation["retry_count"] == 0
    assert operation["error"] == {"code": "qq_api_error", "phase": "rejected", "http_status": 403, "business_code": 40034105}
    assert audit["debug_log"][0]["stage"] == "finished"
    dumped = json.dumps(audit)
    assert "secret-body" not in dumped and "user-openid" not in dumped


def test_delivery_audit_failure_does_not_rollback_send_ledger(ledger, config):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    store.db.execute(
        "CREATE TRIGGER fail_delivery_audit BEFORE INSERT ON delivery_audit "
        "BEGIN SELECT RAISE(ROLLBACK, 'audit failure'); END"
    )
    store.reserve(chat.route, None, "digest", "audit-failure")
    store.prepare_attempt(chat.route, None, "audit-failure")
    store.finish(chat.route.robot, "audit-failure", "sent", result={"message_id": "audit-result"})
    robot = chat.route.robot
    assert store.operation(robot, "audit-failure")["state"] == "sent"
    audit = store.delivery_audit(robot)
    assert audit["available"] and not audit["debug_log_complete"] and audit["debug_log"] == []
    assert audit["summary"]["sent"] == 1 and audit["retry_count_total"] == 0
    assert store.delivery_audit(RobotKey("other-app"))["debug_log_complete"]
    store.db.execute("DROP TRIGGER fail_delivery_audit")
    store.close()
    reopened = MessageStore(store.path, clock=lambda: clock[0])
    try:
        assert not reopened.delivery_audit(robot)["debug_log_complete"]
        clock[0] += reopened.retention_seconds
        assert reopened.delivery_audit(robot)["debug_log_complete"]
    finally:
        reopened.close()


def test_failed_diagnostics_cannot_turn_started_attempts_into_zero(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    robot = chat.route.robot
    store.reserve(chat.route, None, "digest", "started", allow_active=True)
    for table in ("delivery_counters", "delivery_audit", "delivery_gaps"):
        store.db.execute(
            f"CREATE TRIGGER fail_{table} BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ROLLBACK, 'diagnostic failure'); END"
        )
    store.prepare_attempt(chat.route, None, "started")
    store.prepare_attempt(chat.route, None, "started")
    store.finish(robot, "started", "not_sent")
    assert not store.db.in_transaction
    audit = store.delivery_audit(robot)
    assert audit["operations"][0]["attempts"] == 2
    assert audit["operations"][0]["retry_count"] == 1
    assert audit["retry_count_total"] is None and not audit["debug_log_complete"]
    store.db.execute("DROP TRIGGER fail_delivery_gaps")
    store.db.execute("DROP TRIGGER fail_delivery_audit")
    finish_send(store, chat, "fresh", "not_sent")
    assert store.db.execute("SELECT stamp FROM delivery_gaps WHERE robot=?", (robot_key(robot),)).fetchone()


def test_delivery_audit_counter_failure_is_incomplete(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    store.db.execute(
        "CREATE TRIGGER fail_delivery_counter BEFORE INSERT ON delivery_counters "
        "BEGIN SELECT RAISE(ABORT, 'counter failure'); END"
    )

    store.reserve(chat.route, None, "digest", "incomplete-audit")
    store.prepare_attempt(chat.route, None, "incomplete-audit")
    store.finish(chat.route.robot, "incomplete-audit", "sent", result={"message_id": "result"})

    audit = store.delivery_audit(chat.route.robot)
    operation = next(row for row in audit["operations"] if row["operation_id"] == digest("incomplete-audit"))
    assert audit["summary"]["sent"] == 1
    assert audit["retry_count_total"] is None and audit["retry_count_complete"] is False
    assert operation["attempts"] == 1 and operation["retry_count"] == 0


def test_not_sent_without_wire_attempt_is_complete(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    store.reserve(chat.route, None, "digest", "preflight-not-sent", allow_active=True)
    store.finish(chat.route.robot, "preflight-not-sent", "not_sent")

    audit = store.delivery_audit(chat.route.robot)
    assert audit["retry_count_total"] == 0 and audit["retry_count_complete"] is True


def test_delivery_cleanup_failure_does_not_rollback_send_ledger(ledger, config):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    store.db.execute(
        "INSERT INTO delivery_audit(robot,op_id,lane,scene,stage,state,attempt,stamp,error) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (robot_key(chat.route.robot), "expired-audit", "send", "group", "finished", "sent", 1,
         NOW - store.retention_seconds - 1, None),
    )
    clock[0] += store.retention_seconds + 1
    store.db.execute(
        "CREATE TRIGGER fail_delivery_cleanup BEFORE DELETE ON delivery_audit "
        "BEGIN SELECT RAISE(ABORT, 'cleanup failure'); END"
    )

    store.reserve(chat.route, None, "digest", "cleanup-failure")
    assert store.operation(chat.route.robot, "cleanup-failure")["state"] == "reserved"
    assert store.db.execute(
        "SELECT count(*) FROM delivery_audit WHERE op_id='expired-audit'"
    ).fetchone()[0] == 1
    store.prepare_attempt(chat.route, None, "cleanup-failure")
    store.finish(chat.route.robot, "cleanup-failure", "sent", result={"message_id": "cleanup-result"})
    assert store.operation(chat.route.robot, "cleanup-failure")["state"] == "sent"


def test_delivery_counter_gap_is_incomplete(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    store.reserve(chat.route, None, "digest", "counter-gap")
    store.prepare_attempt(chat.route, None, "counter-gap")
    store.db.execute(
        "CREATE TRIGGER fail_delivery_counter_update BEFORE UPDATE ON delivery_counters "
        "BEGIN SELECT RAISE(ABORT, 'counter update failure'); END"
    )
    store.prepare_attempt(chat.route, None, "counter-gap")

    audit = store.delivery_audit(chat.route.robot)
    operation = next(row for row in audit["operations"] if row["operation_id"] == digest("counter-gap"))
    assert operation["attempts"] == 2 and operation["retry_count"] == 1
    assert audit["retry_count_total"] is None and audit["retry_count_complete"] is False
    with store.db:
        store.db.execute("DELETE FROM delivery_audit")
    assert store.delivery_audit(chat.route.robot)["retry_count_total"] is None
    store.db.execute("DROP TRIGGER fail_delivery_counter_update")
    store.prepare_attempt(chat.route, None, "counter-gap")
    assert store.delivery_audit(chat.route.robot)["retry_count_total"] == 2


def test_orphan_delivery_counter_marks_audit_incomplete(ledger, config):
    store, _ = ledger
    chat = observed(config)
    robot = robot_key(chat.route.robot)
    with store.transaction():
        store.db.execute(
            "INSERT INTO delivery_counters VALUES(?,?,?,?,?)",
            (robot, "orphan-counter", "send", 2, store.now()),
        )

    audit = store.delivery_audit(chat.route.robot)
    assert audit["retry_count_total"] is None and audit["retry_count_complete"] is False


def test_orphan_delivery_audit_marks_audit_incomplete(ledger, config):
    store, _ = ledger
    chat = observed(config)
    robot = robot_key(chat.route.robot)
    with store.transaction():
        store.db.execute(
            "INSERT INTO delivery_audit(robot,op_id,lane,scene,stage,state,attempt,stamp,error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (robot, "orphan-audit", "send", "group", "attempt", "in_flight", 2, store.now(), None),
        )

    audit = store.delivery_audit(chat.route.robot)
    assert audit["retry_count_total"] is None and audit["retry_count_complete"] is False


def test_extension_recovery_records_audit_transition(ledger, config):
    store, _ = ledger
    chat = observed(config)
    extension = ExtensionStore(store)
    extension.begin(chat.route.robot, "recovered-extension", "panel_sync", "binding")
    extension.attempt(chat.route.robot, "recovered-extension")

    ExtensionStore(store)

    audit = store.delivery_audit(chat.route.robot)
    recovered = next(row for row in audit["debug_log"] if row["stage"] == "recovered")
    assert recovered["operation_id"] == digest("recovered-extension")
    assert recovered["attempt"] == 1
    assert recovered["state"] == "unknown"


@pytest.mark.parametrize("outcome", ["rejected", "not_sent"])
@pytest.mark.parametrize("counter_gap", [False, True])
def test_trimmed_attempts_need_matching_counters(ledger, config, outcome, counter_gap):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    robot = chat.route.robot
    store.reserve(chat.route, None, "digest", "trimmed")
    store.prepare_attempt(chat.route, None, "trimmed")
    if counter_gap:
        store.db.execute(
            "CREATE TRIGGER fail_update BEFORE UPDATE ON delivery_counters "
            "BEGIN SELECT RAISE(ROLLBACK, 'counter update failure'); END"
        )
    clock[0] += 61
    store.prepare_attempt(chat.route, None, "trimmed")
    store.finish(robot, "trimmed", outcome)
    finish_send(store, chat, "other-1")
    finish_send(store, chat, "other-2")
    with pytest.raises(V2Error) as expired:
        store.operation(robot, "trimmed")
    assert expired.value.code == "operation_not_found"
    audit = store.delivery_audit(robot)
    assert any(entry["operation_id"] == digest("trimmed") and entry["attempt"] == 2 for entry in audit["debug_log"])
    assert audit["retry_count_total"] == (None if counter_gap else 1)
    assert audit["retry_count_complete"] is not counter_gap


def test_extension_receipt_expiry_keeps_retry_evidence(ledger, config):
    store, clock = ledger
    robot = observed(config).route.robot
    extension = ExtensionStore(store)
    extension.begin(robot, "aborted", "panel_sync", "binding")
    extension.finish(robot, "aborted", "not_sent")
    audit = store.delivery_audit(robot)
    assert audit["retry_count_total"] == 0
    assert audit["operations"][0]["attempts"] == 0
    extension.begin(robot, "attempted", "panel_sync", "binding")
    extension.attempt(robot, "attempted")
    extension.attempt(robot, "attempted")
    extension.finish(robot, "attempted", "not_sent")
    clock[0] += 86401
    extension.begin(robot, "new", "panel_sync", "binding")
    with pytest.raises(V2Error) as reused:
        extension.begin(robot, "attempted", "panel_sync", "binding")
    assert reused.value.code == "operation_history_evicted"
    audit = store.delivery_audit(robot)
    assert audit["summary"]["not_sent"] == 0
    assert audit["retry_count_total"] == 1
    assert any(e["operation_id"] == digest("attempted") for e in audit["debug_log"])
    clock[0] += store.retention_seconds
    store.prune()
    assert store.delivery_audit(robot)["retry_count_total"] == 0


def test_operation_id_cannot_be_reused_after_history_eviction(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    finish_send(store, chat, "evicted", "rejected")
    finish_send(store, chat, "other-1")
    finish_send(store, chat, "other-2")
    with pytest.raises(V2Error) as reused:
        store.reserve(chat.route, None, "digest", "evicted")
    assert reused.value.code == "operation_history_evicted"


def test_pre_upgrade_unknown_keeps_its_fence_without_inventing_counts(ledger, config):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    robot = chat.route.robot
    store.reserve(chat.route, None, "digest", "legacy")
    store.mark_in_flight(robot, "legacy")
    store.close()
    with sqlite3.connect(store.path) as db:
        db.execute("ALTER TABLE sdk_bindings DROP COLUMN attempts")
        db.execute("ALTER TABLE sdk_bindings DROP COLUMN retries")
        db.execute("DROP TABLE delivery_counters")
        db.execute("UPDATE delivery_audit SET attempt=0 WHERE stage='in_flight'")
    db.close()
    reopened = MessageStore(store.path, clock=lambda: clock[0])
    try:
        audit = reopened.delivery_audit(robot)
        assert audit["summary"]["unknown"] == 1
        assert audit["operations"][0]["attempts"] is None
        assert audit["debug_log"][0]["attempt"] is None
        assert audit["debug_log"][1]["stage"] == "in_flight" and audit["debug_log"][1]["attempt"] is None
        assert audit["retry_count_total"] is None
        with pytest.raises(V2Error) as replay:
            reopened.reserve(chat.route, None, "digest", "legacy")
        assert replay.value.code == "send_result_unknown"
    finally:
        reopened.close()


@pytest.mark.parametrize("outcome", ["sent", "rejected", "not_sent"])
def test_terminal_history_does_not_fill_pending_budget(ledger, config, outcome):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    for index in range(12):
        finish_send(store, chat, f"op-{index}", outcome)
        clock[0] += 61
    assert store.db.execute("SELECT count(*) FROM operations WHERE state IN ('sent','rejected','not_sent')").fetchone()[0] == 2
    assert store.operation(chat.route.robot, "op-11")["state"] == outcome
    assert store.db.execute("SELECT count(*) FROM charges").fetchone()[0] == 0
    with pytest.raises(V2Error) as exc:
        store.operation(chat.route.robot, "op-0")
    assert exc.value.code == ("operation_history_evicted" if outcome == "sent" else "operation_not_found")


async def test_offline_failures_release_capacity_for_recovery(sending):
    s = sending
    s.store.operation_capacity = 2
    chat, _ = s.observe()
    s.core.is_online = lambda: False
    for index in range(8):
        with pytest.raises(V2Error) as exc:
            await s.core.send(chat.route, "offline", operation_id=f"offline-{index}")
        assert exc.value.code == "transport_not_ready" and exc.value.phase == "not_sent"
    assert not s.calls and not s.core.storage_failed
    assert s.store.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 2
    s.core.is_online = lambda: True
    result = await s.core.send(chat.route, "recovered", operation_id="recovered")
    assert result["state"] == "sent" and len(s.calls) == 1


async def test_compacted_success_cannot_replay_or_change_binding(sending):
    s = sending
    s.store.operation_capacity = 1
    chat, _ = s.observe()
    await s.core.send(chat.route, "once", source=chat.source, operation_id="original")
    await s.core.send(chat.route, "second", source=chat.source, operation_id="new")
    for content, code in [("once", "operation_history_evicted"), ("changed", "operation_conflict")]:
        with pytest.raises(V2Error) as exc:
            await s.core.send(chat.route, content, source=chat.source, operation_id="original")
        assert exc.value.code == code
    s.clock[0] += 61
    s.store.prune()
    with pytest.raises(V2Error) as exc:
        await s.core.send(chat.route, "once", source=chat.source, operation_id="original")
    assert exc.value.code == "operation_history_evicted"
    assert len(s.calls) == 2 and not s.core.storage_failed
    assert tuple(s.store.db.execute("SELECT seq,used FROM sources").fetchone()) == (2, 2)


def test_history_compaction_keeps_replay_fences_without_local_quota(ledger, config):
    store, clock = ledger
    chat = observed(config)
    other = observed({**config, "appid": "second-app"})
    store.observe(chat)
    store.observe(other)
    for index in range(20):
        finish_send(store, chat, f"op-{index}")
        clock[0] += 2
    assert store.db.execute("SELECT count(*) FROM charges").fetchone()[0] == 0
    robot = robot_key(chat.route.robot)
    with store.transaction():
        store.db.executemany("INSERT INTO charges VALUES(?,?,?,?,?)",
            ((robot, f"op-{index}", "active_target", "group:group-one", clock[0] + 60) for index in range(20)))
    assert store.db.execute("SELECT count(*) FROM charges").fetchone()[0] == 20
    finish_send(store, chat, "over-quota")
    finish_send(store, other, "op-0")
    assert store.operation(other.route.robot, "op-0")["state"] == "sent"
    with pytest.raises(V2Error) as exc:
        store.reserve(chat.route, None, "digest", "op-0")
    assert exc.value.code == "operation_history_evicted"


def test_nonterminal_budget_and_restart_keep_unknown_and_compacted_fences(ledger, config, tmp_path):
    store, clock = ledger
    chat = observed(config)
    store.observe(chat)
    for index in range(5):
        finish_send(store, chat, f"done-{index}")
        clock[0] += 61
    store.reserve(chat.route, None, "digest", "unknown")
    store.mark_in_flight(chat.route.robot, "unknown")
    store.finish(chat.route.robot, "unknown", "unknown")
    store.reserve(chat.route, None, "digest", "reserved")
    with pytest.raises(V2Error) as exc:
        store.reserve(chat.route, None, "digest", "overflow")
    assert exc.value.code == "message_state_full"
    store.close()
    restored = MessageStore(tmp_path / "operations.db", clock=lambda: clock[0], operation_capacity=2)
    try:
        assert restored.operation(chat.route.robot, "reserved")["state"] == "not_sent"
        assert restored.operation(chat.route.robot, "unknown")["state"] == "unknown"
        with pytest.raises(V2Error) as exc:
            restored.reserve(chat.route, None, "digest", "done-0")
        assert exc.value.code == "operation_history_evicted"
        clock[0] += MESSAGE_POLICY_DEFAULTS["retention_seconds"] + 1
        restored.prune()
        assert restored.operation(chat.route.robot, "unknown")["state"] == "unknown"
        assert restored.db.execute("SELECT count(*) FROM operations WHERE state='history_evicted'").fetchone()[0] == 0
    finally:
        restored.close()


def test_finishing_transaction_rolls_back_compaction_on_failure(ledger, config):
    store, _ = ledger
    chat = observed(config)
    store.observe(chat)
    finish_send(store, chat, "first")
    finish_send(store, chat, "second")
    store.reserve(chat.route, None, "digest", "third")
    before = [tuple(row) for row in store.db.execute("SELECT * FROM operations ORDER BY rowid")]
    store.db.execute("CREATE TRIGGER fail_finish BEFORE UPDATE ON operations WHEN NEW.op_id='third' AND NEW.state='sent' BEGIN SELECT RAISE(ABORT, 'fixture finish failure'); END")
    with pytest.raises(sqlite3.Error):
        store.finish(chat.route.robot, "third", "sent", result={"message_id": "third-result"})
    assert [tuple(row) for row in store.db.execute("SELECT * FROM operations ORDER BY rowid")] == before


@pytest.mark.parametrize("outcome", ["sent", "not_sent"])
def test_terminal_result_limit_evicts_oldest_by_outcome(ledger, config, outcome):
    store, _ = ledger
    store.operation_capacity = 3
    assert MESSAGE_POLICY_DEFAULTS["operation_capacity"] == 32768
    chat = observed(config)
    store.observe(chat)
    robot = robot_key(chat.route.robot)
    with store.transaction():
        store.db.executemany("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ((robot, f"old-{i}", "group", chat.route.target, None, "old-digest", None, outcome, NOW - 600, NOW - 600,
              json.dumps({"message_id": f"historical-{i}"}) if outcome == "sent" else None, None) for i in range(3)))
    finish_send(store, chat, "next")
    assert store.operation(chat.route.robot, "next")["state"] == "sent"
    assert store.db.execute("SELECT count(*) FROM operations WHERE state IN ('sent','rejected','not_sent')").fetchone()[0] == 3
    assert store.db.execute("SELECT count(*) FROM operations WHERE state='history_evicted'").fetchone()[0] == (1 if outcome == "sent" else 0)
