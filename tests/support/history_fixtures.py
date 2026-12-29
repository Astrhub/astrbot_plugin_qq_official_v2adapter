from support.payloads import NOW, observed

from v2.messaging.history import HistoryStore


def history_store(tmp_path, clock=None):
    ticks = clock or [NOW]
    store = HistoryStore(tmp_path / "history.sqlite3", clock=lambda: ticks[0])
    return store, ticks


def recorded(config, store, **kwargs):
    chat = observed(config, **kwargs)
    assert store.record(chat) is True
    return chat


def owner_key(chat):
    return chat.identity.settings_key
