"""Worker-local voice results. Discovery windows come from the shared broker."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

WEEK_MS = 7 * 24 * 60 * 60 * 1000


@dataclass
class Entry:
    matches: list[dict]
    broker_key: str | None
    expires_at: int


@dataclass
class MediaResultCache:
    entries: dict = field(default_factory=dict)
    offset: int = 0

    def probe_keys(self, limit: int = 128) -> list[str]:
        keys = list(dict.fromkeys(e.broker_key for e in self.entries.values() if e.broker_key))
        if len(keys) <= limit:
            return keys
        batch = [keys[(self.offset + i) % len(keys)] for i in range(limit)]
        self.offset = (self.offset + limit) % len(keys)
        return batch

    def sync(self, windows: dict) -> None:
        now = time.time_ns() // 1_000_000
        for key, entry in list(self.entries.items()):
            window = windows.get(entry.broker_key)
            if window and entry.expires_at > window["since"]:
                entry.expires_at = window["until"]
            elif window:
                del self.entries[key]
                continue
            if entry.expires_at <= now:
                del self.entries[key]

    def get(self, key) -> list[dict] | None:
        entry = self.entries.get(key)
        if entry and entry.expires_at > time.time_ns() // 1_000_000:
            return entry.matches
        self.entries.pop(key, None)
        return None

    def put(self, key, matches: list[dict], broker_key: str | None, windows: dict) -> None:
        expiry = windows.get(broker_key, {}).get("until", time.time_ns() // 1_000_000 + WEEK_MS)
        self.entries[key] = Entry(matches, broker_key, expiry)
