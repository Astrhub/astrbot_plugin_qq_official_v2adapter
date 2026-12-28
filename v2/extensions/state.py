"""Robot-scoped mutation fences without credentials, presigned URLs or stream text."""
import asyncio
import json
import sqlite3


from qq_v2_sdk import V2Error, digest

from ..messaging.store import robot_key
from ..models import text_id


EXTENSION_SCHEMA_VERSION = 4

class ExtensionStore:
    def __init__(self, messages, *, capacity=2048):
        self.messages, self.db, self.capacity = messages, messages.db, capacity
        self.tasks = set()
        self.priority_tasks = set()
        self._panel_locks = {}
        self.closed = False
        self.storage_failed = False
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='extension_schema'").fetchone():
            if self.db.execute("SELECT version FROM extension_schema").fetchone()[0] not in (1, 2, 3, EXTENSION_SCHEMA_VERSION):
                raise V2Error("extension_state_corrupt", "Unsupported extension schema; nothing was reset.", status=503)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS extension_schema (version INTEGER NOT NULL);
            INSERT INTO extension_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM extension_schema);
            CREATE TABLE IF NOT EXISTS extension_ops(robot TEXT, op_id TEXT, kind TEXT, binding TEXT,
                state TEXT NOT NULL, updated REAL NOT NULL, result TEXT, error TEXT, PRIMARY KEY(robot,op_id));
            CREATE INDEX IF NOT EXISTS extension_ops_age ON extension_ops(state,updated);
            CREATE TABLE IF NOT EXISTS extension_rates(robot TEXT, bucket TEXT, stamp REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS extension_ops_expiry ON extension_ops(updated)
                WHERE state NOT IN ('reserved','in_flight','unknown');
            CREATE INDEX IF NOT EXISTS extension_ops_history_age ON extension_ops(updated)
                WHERE state IN ('succeeded','partial','not_sent','rejected');
            CREATE INDEX IF NOT EXISTS extension_rate_count ON extension_rates(robot,bucket,stamp);
            CREATE TABLE IF NOT EXISTS extension_events(robot TEXT,event_key TEXT,name TEXT,received REAL,metadata TEXT,
                ack TEXT,business TEXT,error TEXT,updated REAL,PRIMARY KEY(robot,event_key));
        """)
        with self.db:
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(extension_ops)")}
            if "context" not in columns:
                self.db.execute("ALTER TABLE extension_ops ADD COLUMN context TEXT")
            if self.db.execute("SELECT version FROM extension_schema").fetchone()[0] < EXTENSION_SCHEMA_VERSION:
                self.db.execute("""CREATE TABLE IF NOT EXISTS tool_ops(
                robot TEXT NOT NULL, op_id TEXT NOT NULL, platform_id TEXT NOT NULL, scope TEXT NOT NULL,
                actor TEXT NOT NULL, umo TEXT NOT NULL, kind TEXT NOT NULL, request_hash TEXT NOT NULL,
                request TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(robot,op_id))""")
                self.db.execute("CREATE INDEX IF NOT EXISTS tool_ops_age ON tool_ops(created)")
                self.db.execute(f"UPDATE extension_schema SET version={EXTENSION_SCHEMA_VERSION}")
        with self.messages.transaction():
            recovered = [
                (row["robot"], row["op_id"], "unknown")
                for row in self.db.execute("SELECT robot,op_id FROM extension_ops WHERE state='in_flight'").fetchall()
            ]
            recovered.extend(
                (row["robot"], row["op_id"], "not_sent")
                for row in self.db.execute("SELECT robot,op_id FROM extension_ops WHERE state='reserved'").fetchall()
            )
            self.db.execute("UPDATE extension_ops SET state='unknown' WHERE state='in_flight'")
            self.db.execute("UPDATE extension_ops SET state='not_sent' WHERE state='reserved'")
            self.db.execute("UPDATE extension_events SET ack='unknown' WHERE ack='pending'")
            self.db.execute("UPDATE extension_events SET business='unknown' WHERE business IN ('pending','queued','admitted')")
            for robot, op_id, state in recovered:
                attempt = self.messages.delivery_attempts(robot, op_id, "extension")
                self.messages.record_delivery_audit(
                    robot, op_id, lane="extension", stage="recovered", state=state, attempt=attempt,
                )

    def prune(self):
        now = self.messages.now()
        self.db.execute("DELETE FROM extension_rates WHERE stamp<=?", (now - 60,))
        self.db.execute("DELETE FROM extension_ops WHERE updated<=? AND state NOT IN ('reserved','in_flight','unknown')", (now - 86400,))
        self.db.execute("DELETE FROM tool_ops WHERE created<? AND NOT EXISTS (SELECT 1 FROM extension_ops e WHERE e.robot=tool_ops.robot AND e.op_id=tool_ops.op_id AND e.state IN ('reserved','in_flight','unknown'))", (now - 86400,))
        self.db.execute("UPDATE extension_ops SET result=NULL,error=NULL,context=NULL,state='history_evicted' WHERE rowid IN (SELECT rowid FROM extension_ops WHERE state IN ('succeeded','partial','not_sent','rejected') ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET ?)", (self.capacity,))

    def begin(self, robot, op_id, kind, binding, *, context=None):
        if self.storage_failed:
            raise V2Error("extension_storage_unavailable", "Restore storage and reload before further extension writes.", status=503)
        if self.closed:
            raise V2Error("service_stopped", "Extension operations are stopped.", status=503)
        key = robot_key(robot), text_id(op_id)
        context = json.dumps(context, ensure_ascii=False, allow_nan=False) if context is not None else None
        if context and len(context.encode()) > 16384:
            raise V2Error("extension_context_too_large", "The diagnostic scope exceeds its bounded storage budget.", status=413)
        with self.messages.transaction():
            self.prune()
            row = self.db.execute("SELECT * FROM extension_ops WHERE robot=? AND op_id=?", key).fetchone()
            self.messages._bind_operation(robot, op_id, "extension", digest([kind, binding]))
            if row:
                if (row["kind"], row["binding"]) != (kind, binding):
                    raise V2Error("operation_conflict", "This operation is bound to another extension request.", status=409)
                if row["state"] == "succeeded":
                    return False, json.loads(row["result"]) if row["result"] else None
                raise V2Error("extension_result_unknown" if row["state"] == "unknown" else "operation_already_attempted", "The retained extension operation cannot be replayed.", status=409, operation_id=op_id,
                              phase="result_unknown" if row["state"] in {"unknown", "in_flight"} else "partial" if row["state"] == "partial" else "not_sent")
            ack = int(kind == "interaction_ack")
            count = self.db.execute("SELECT count(*) FROM extension_ops WHERE state IN ('reserved','in_flight','unknown') AND (kind='interaction_ack')=?", (ack,)).fetchone()[0]
            if count >= (128 if ack else self.capacity):
                raise V2Error("extension_state_full", "Unknown or unfinished operations hold this lane's capacity.", status=503)
            # Compact replay fences retain their TTL; the database byte limit bounds them.
            self.db.execute(
                "INSERT INTO extension_ops(robot,op_id,kind,binding,state,updated,result,error,context) VALUES(?,?,?,?,?,?,?,?,?)",
                (*key, kind, binding, "reserved", self.messages.now(), None, None, context),
            )
            self.messages.reserve_delivery(robot, op_id, lane="extension")
        return True, None

    def attempt(self, robot, op_id, *, count_retry=True):
        with self.messages.transaction():
            row = self.db.execute("UPDATE extension_ops SET state='in_flight',updated=? WHERE robot=? AND op_id=? AND state IN ('reserved','in_flight')", (self.messages.now(), robot_key(robot), op_id))
            if row.rowcount != 1:
                raise V2Error("operation_already_attempted", "This extension operation is no longer writable.", status=409)
            attempt = self.messages.next_delivery_attempt(robot, op_id, "extension", count_retry=count_retry)
            self.messages.record_delivery_audit(robot, op_id, lane="extension", stage="attempt", state="in_flight", attempt=attempt)

    def finish(self, robot, op_id, state, *, result=None, error=None):
        if state not in {"succeeded", "partial", "unknown", "not_sent", "rejected"}:
            raise ValueError("extension outcome")
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False) if result is not None else None
        if encoded and len(encoded.encode()) > 65536:
            raise V2Error("extension_result_too_large", "Extension result exceeds its retained limit.", status=502, phase="result_unknown")
        with self.messages.transaction():
            row = self.db.execute(
                "UPDATE extension_ops SET state=?,updated=?,result=?,error=? WHERE robot=? AND op_id=? AND state IN ('reserved','in_flight')",
                (state, self.messages.now(), encoded, json.dumps(error) if error else None, robot_key(robot), op_id),
            )
            if row.rowcount:
                attempt = self.messages.delivery_attempts(robot, op_id, "extension")
                self.messages.record_delivery_audit(robot, op_id, lane="extension", stage="finished", state=state, attempt=attempt, error=error)
            if state == "not_sent":
                self.db.execute("DELETE FROM sdk_sequences WHERE robot=? AND op_id=?", (robot_key(robot), op_id))
            self.prune()

    def recent(self, robot, limit=10):
        if type(limit) is not int or not 1 <= limit <= 32:
            raise V2Error("invalid_limit", "Read at most 32 operation summaries.")
        return [{**dict(row), "context": json.loads(row["context"]) if row["context"] else None} for row in self.db.execute(
            "SELECT op_id,kind,state,updated,context FROM extension_ops WHERE robot=? ORDER BY (state='unknown') DESC,updated DESC,rowid DESC LIMIT ?", (robot_key(robot), limit))]

    def safe_recent(self, robot, limit=10):
        if type(limit) is not int or not 1 <= limit <= 32:
            raise V2Error("invalid_limit", "Read at most 32 operation summaries.")
        key = robot_key(robot)
        rows = self.db.execute(
            "SELECT e.op_id,e.kind,e.state,e.updated,e.error,b.attempts,b.retries "
            "FROM extension_ops e LEFT JOIN sdk_bindings b "
            "ON b.robot=e.robot AND b.op_id=e.op_id AND b.lane='extension' "
            "WHERE e.robot=? ORDER BY (e.state='unknown') DESC,e.updated DESC,e.rowid DESC LIMIT ?", (key, limit)
        )
        result = []
        for row in rows:
            error = json.loads(row["error"]) if row["error"] else None
            result.append({"op_id": digest(row["op_id"]), "kind": row["kind"], "state": row["state"],
                           "updated": row["updated"], "attempts": row["attempts"], "retry_count": row["retries"],
                           "error": self.messages._safe_delivery_error(error)})
        return result

    def operation(self, robot, op_id):
        row = self.db.execute("SELECT op_id,kind,state,updated,result,error,context FROM extension_ops WHERE robot=? AND op_id=?", (robot_key(robot), text_id(op_id))).fetchone()
        if not row:
            raise V2Error("operation_not_found", "No extension operation belongs to this robot.", status=404)
        return {**dict(row), "result": json.loads(row["result"]) if row["result"] else None,
                "error": json.loads(row["error"]) if row["error"] else None, "context": json.loads(row["context"]) if row["context"] else None}

    def confirmed_ack(self, robot, op_id, spec, code):
        """Read only a successful ACK with the exact original robot, request and result."""
        if self.closed or self.messages.closed:
            raise V2Error("service_stopped", "Extension operations are stopped.", status=503)
        if self.storage_failed:
            raise V2Error("extension_storage_unavailable", "ACK state is not reliable.", status=503)
        binding = digest([spec.method, spec.path, spec.params, spec.json_body])
        result = json.dumps({"code": code}, ensure_ascii=False, allow_nan=False)
        return self.db.execute("SELECT 1 FROM extension_ops WHERE robot=? AND op_id=? AND kind='interaction_ack' "
                               "AND binding=? AND state='succeeded' AND result=?",
                               (robot_key(robot), text_id(op_id), binding, result)).fetchone() is not None

    def panel_write_result(self, robot, op_id, kind, binding, *, missing_ok=False, payload=False):
        """Inspect one exact native panel mutation without scheduling a write."""
        if self.closed or self.messages.closed:
            raise V2Error("service_stopped", "Extension operations are stopped.", status=503)
        if self.storage_failed:
            raise V2Error("extension_storage_unavailable", "Panel operation state is not reliable.", status=503)
        row = self.db.execute("SELECT kind,binding,state,result,error FROM extension_ops WHERE robot=? AND op_id=?",
                              (robot_key(robot), text_id(op_id))).fetchone()
        if row is None:
            if missing_ok:
                return "missing"
            raise V2Error("panel_result_unknown", "The manual panel operation has no retained result.", status=409, phase="result_unknown")
        if (row["kind"], row["binding"]) != (kind, binding):
            raise V2Error("operation_conflict", "The retained operation belongs to a different panel request.", status=409)
        result = json.loads(row["result"]) if row["result"] else None
        if row["state"] == "succeeded" and isinstance(result, dict) and result.get("state") == "succeeded":
            # Managed sync and native panel creates/updates retain panel_id/version; manual writes without them keep only the marker.
            return {"outcome": "succeeded", "result": result} if payload else "succeeded"
        if row["state"] in {"not_sent", "rejected"}:
            if payload:
                return {"outcome": row["state"], "error": json.loads(row["error"]) if row["error"] else None}
            return row["state"]
        raise V2Error("panel_result_unknown", "The manual panel result cannot be proven; do not recreate or replay it.",
                      status=409, phase="result_unknown")


    def claim_tool(self, robot, op_id, platform, scope, actor, umo, kind, request, *, logical=None):
        """Freeze a caller-visible tool request before any management side effect."""
        key = robot_key(robot), text_id(op_id)
        metadata = [text_id(value) for value in (platform, scope, actor, umo, kind)]
        try:
            serialized = json.dumps(request, sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise V2Error("invalid_tool_request", "Tool arguments must be finite JSON values.") from None
        if len(serialized.encode()) > 16384:
            raise V2Error("invalid_tool_request", "Tool request exceeds 16 KiB.", status=413)
        fingerprint = digest([*metadata, request if logical is None else logical])
        with self.messages.transaction():
            self.prune()
            row = self.db.execute("SELECT platform_id,scope,actor,umo,kind,request_hash,request FROM tool_ops WHERE robot=? AND op_id=?", key).fetchone()
            if row:
                if tuple(row[:6]) != (*metadata, fingerprint):
                    raise V2Error("operation_conflict", "Tool operation was already bound to a different actor or request.", status=409)
                return json.loads(row["request"])
            if self.db.execute("SELECT count(*) FROM tool_ops WHERE robot=?", (key[0],)).fetchone()[0] >= self.capacity:
                raise V2Error("tool_capacity", "Retained tool operations are at capacity.", status=503)
            self.db.execute("INSERT INTO tool_ops VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (*key, *metadata, fingerprint, serialized, self.messages.now()))
        return request

    def tool_owner(self, robot, op_id, platform, scope, actor, umo):
        """Return only the same event-session actor's retained tool operation kind."""
        values = robot_key(robot), text_id(op_id), *(text_id(value) for value in (platform, scope, actor, umo))
        row = self.db.execute("SELECT kind FROM tool_ops WHERE robot=? AND op_id=? AND platform_id=? AND scope=? AND actor=? AND umo=?", values).fetchone()
        if row is None:
            raise V2Error("operation_not_found", "No tool operation belongs to this actor and session.", status=404)
        return row["kind"]


    async def execute(self, *args, **kwargs):
        if self.storage_failed:
            raise V2Error("extension_storage_unavailable", "Restore storage and reload before further extension writes.", status=503)
        try:
            return await self._execute(*args, **kwargs)
        except sqlite3.Error:
            self.storage_failed = True
            raise V2Error("extension_storage_unavailable", "Operation state could not be finalized; preserve the database and inspect this operation before retrying.",
                          status=503, phase="result_unknown", operation_id=kwargs.get("op_id")) from None

    async def _execute(self, http, spec, *, op_id, kind, validate=lambda data: data, before_send=lambda: None, ambiguous_codes=(50001,), priority=False, context=None):
        robot = http.identity.robot
        spec.url  # Validate the canonical API path before retaining diagnostic scope.
        context = {**(context or {}), "method": spec.method, "path": spec.path}
        fresh, cached = self.begin(robot, op_id, kind, digest([spec.method, spec.path, spec.params, spec.json_body]), context=context)
        if not fresh:
            return cached
        tasks = self.priority_tasks if priority else self.tasks
        if len(tasks) >= (8 if priority else 32):
            self.finish(robot, op_id, "not_sent")
            raise V2Error("extension_capacity", "Too many pending extension writes.", status=429)
        task = asyncio.current_task()
        tasks.add(task)
        attempted = received = False
        try:
            def prepare():
                nonlocal attempted
                before_send()
                # Stream retries are already counted on the logical send.
                self.attempt(robot, op_id, count_retry=kind != "stream_frame")
                attempted = True
            response = await http.request(spec, before_send=prepare)
            received = True
            result = validate(response.data)
            self.finish(robot, op_id, "succeeded", result=result)
            return result
        except asyncio.CancelledError as exc:
            phase = getattr(exc, "phase", "result_unknown" if attempted else "not_sent")
            self.finish(robot, op_id, "unknown" if phase == "result_unknown" else "not_sent")
            raise
        except V2Error as exc:
            phase = exc.phase
            if attempted and exc.business_code in ambiguous_codes:
                phase = "result_unknown"
            if received and phase != "partial" or attempted and exc.http_status is not None and (exc.http_status == 408 or exc.http_status >= 500) and exc.code != "token_refresh_failed":
                phase = "result_unknown"
            state = {"not_sent": "not_sent", "rejected": "rejected", "partial": "partial"}.get(phase, "unknown")
            error = V2Error(exc.code, str(exc), retcode=exc.retcode, status=exc.status, business_code=exc.business_code,
                            trace_id=exc.trace_id, retry_after=exc.retry_after, http_status=exc.http_status, phase=phase, operation_id=op_id, details=exc.details)
            self.finish(robot, op_id, state, error=error.as_dict())
            raise error from None
        except Exception:
            self.finish(robot, op_id, "unknown" if attempted else "not_sent")
            raise V2Error("extension_state_failure", "Extension state could not be finalized; inspect its operation.", status=503,
                          phase="result_unknown" if attempted else "not_sent", operation_id=op_id) from None
        finally:
            tasks.discard(task)

    def panel_lock(self, robot):
        if self.closed:
            raise V2Error("service_stopped", "Extension operations are stopped.", status=503)
        key = robot_key(robot)
        lock = self._panel_locks.get(key)
        if lock is None:
            if len(self._panel_locks) >= 256:
                raise V2Error("panel_capacity", "Too many robot panel coordinators.", status=429)
            lock = self._panel_locks[key] = asyncio.Lock()
        return lock

    async def close(self):
        self.closed = True
        tasks = (self.tasks | self.priority_tasks) - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
