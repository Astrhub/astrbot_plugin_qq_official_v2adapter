import asyncio
import json

import pytest
from transport_assembly import event

from v2.errors import V2Error
from v2.protocol import RawEnvelope
from v2.transport.inbox import Ingress, RawInbox


@pytest.fixture
def inbox(tmp_path):
    store = RawInbox(tmp_path / "inbox.sqlite3")
    yield store
    store.close()


async def test_durable_intake_restart_scope_and_capacity(tmp_path):
    path = tmp_path / "inbox.sqlite3"
    store = RawInbox(path, max_rows=2)
    ingress = Ingress(store, "app-production")
    ingress.start()
    raw = RawEnvelope.parse(json.dumps(event()).encode(), now=123)
    try:
        assert await ingress.accept(raw)
        assert not await ingress.accept(raw)
        assert ingress.last_sequence == 2
        assert store.pending("another-app") == []
        assert store.pending("app-production")[0]["payload"] == raw.payload
        assert store.accept("another-app", raw)
        with pytest.raises(V2Error):
            await ingress.accept(RawEnvelope.parse(json.dumps(event("new", 99)).encode()))
        assert ingress.last_sequence == 2
    finally:
        await ingress.close()
        store.close()
    recovered = RawInbox(path)
    try:
        assert recovered.count("app-production") == 1
        fresh = Ingress(recovered, "app-production")
        assert fresh.last_sequence is None  # Never resume from an in-memory reception tail.
        receipt = recovered.pending("app-production")[0]["receipt"]
        recovered.acknowledge("another-app", receipt)
        assert recovered.count("app-production") == 1
        recovered.acknowledge("app-production", receipt)
        assert recovered.count("app-production") == 0
    finally:
        recovered.close()


async def test_queue_full_and_stop_do_not_advance(inbox):
    ingress = Ingress(inbox, "app", capacity=1)
    ingress.worker = asyncio.create_task(asyncio.Event().wait())  # Consumer deliberately stalled.
    raw = RawEnvelope.parse(json.dumps(event()).encode())
    queued = asyncio.create_task(ingress.accept(raw))
    await asyncio.sleep(0)
    with pytest.raises(V2Error) as exc:
        await ingress.accept(raw)
    assert exc.value.code == "queue_full" and ingress.last_sequence is None
    await ingress.close()
    with pytest.raises(V2Error):
        await queued
    assert inbox.queued_bytes == 0 and inbox.count("app") == 0
