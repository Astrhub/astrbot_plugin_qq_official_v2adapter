import time

from qq_v2_sdk import RawEnvelope



async def exercise_inbox_recovery(owner, instance, client, prefix, headers, boot, api_key, auth):
    """Keep one real retained-inbox HTTP smoke; detailed matrix coverage lives in the web API group."""
    inbox, key = owner.inbox, instance.identity.settings_key
    configs = owner.context.get_config()["platform"]
    original_secret = configs[0]["secret"]
    try:
        retained = {"op": 0, "id": "recovery-retained", "t": "UNSUPPORTED_EVENT", "d": {}}
        pending = {"op": 0, "id": "do-not-discard-pending", "t": "GROUP_MESSAGE_CREATE", "d": {}}
        assert inbox.accept(key, RawEnvelope(retained, time.time()))
        receipt = inbox.pending(key)[0]["receipt"]
        inbox.retain(key, receipt, "fixture_unknown", invalid=True)
        assert inbox.accept(key, RawEnvelope(pending, time.time()))

        route = prefix + "/inbox/retained"
        params = {"platform_id": instance.identity.platform_id}
        assert (await client.get(route, params=params)).status_code == 401
        response = await client.get(route, params=params, headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()
        assert len(data["entries"]) == 1 and data["counts"] == {"invalid": 1, "pending": 1}
        assert '"payload"' not in response.text

        body = {**params, "fingerprint": data["fingerprint"], "csrf": boot["csrf"], "confirm": True,
                "entries": data["entries"], "expires": data["expires"]}
        discard = await client.post(prefix + "/inbox/discard", json=body, headers=headers)
        assert discard.status_code == 200 and discard.json()["discarded"] == 1
        assert inbox.count(key) == 1 and inbox.pending(key)[0]["payload"] == pending
    finally:
        with inbox.db:
            inbox.db.execute(
                "DELETE FROM inbox WHERE owner=? AND event_id IN ('recovery-retained','do-not-discard-pending')",
                (key,),
            )
        configs[0]["secret"] = original_secret
