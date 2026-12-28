import json

import pytest
from qq_v2_sdk import RawEnvelope, V2Error
from transport_assembly import event

from v2.transport.inbox import INBOX_SCHEMA_VERSION, RawInbox


def test_inbox_migration_and_byte_limit(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE inbox(row_id INTEGER PRIMARY KEY,owner TEXT,event_id TEXT,body TEXT,received REAL,delivered REAL,UNIQUE(owner,event_id)); PRAGMA user_version=1;")
    payload = json.dumps(event())
    db.execute("INSERT INTO inbox VALUES (1,'app','outer',?,100,NULL)", (payload,))
    db.commit()
    db.close()
    inbox = RawInbox(path, max_bytes=len(payload.encode()) + 1)
    try:
        assert inbox.db.execute("PRAGMA user_version").fetchone()[0] == INBOX_SCHEMA_VERSION
        assert inbox.diagnostics("app") == {"pending": 1}
        assert path.stat().st_mode & 0o777 == 0o600
        assert inbox.pending("app")[0]["payload"] == event()
        with pytest.raises(V2Error) as exc:
            inbox.accept("app", RawEnvelope.parse(json.dumps(event("more")).encode()))
        assert exc.value.code == "inbox_full" and inbox.count("app") == 1
    finally:
        inbox.close()
