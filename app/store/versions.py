"""Rule-set versions: atomic publish and an in-memory compiled cache.

Publish = insert the new immutable version AND move the active pointer in
one transaction. Readers either see the old pointer or the new one, never a
half-published set.

Compiled indexes are cached per version forever (versions are immutable), so
pricing never parses or queries rules on the hot path. A quote resolves the
active version once at its start and uses that single index object for the
whole computation, so one quote can never mix rules from two versions.
"""
from __future__ import annotations

import threading

from psycopg.types.json import Jsonb

from app.engine.index import RuleIndex
from app.engine.rules import parse_rule_set


class NoActiveVersion(LookupError):
    pass


def publish(conn, rules_json: list[dict]) -> int:
    parse_rule_set(rules_json)  # validate before touching the database
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7)")  # publishes are rare; serialize them
        row = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM rule_sets").fetchone()
        version = row["v"]
        conn.execute("INSERT INTO rule_sets (version, rules) VALUES (%s, %s)", (version, Jsonb(rules_json)))
        conn.execute(
            """INSERT INTO active_rule_set (singleton, version) VALUES (TRUE, %s)
               ON CONFLICT (singleton) DO UPDATE SET version = EXCLUDED.version, published_at = now()""",
            (version,))
    return version


def active_version(conn) -> int:
    row = conn.execute("SELECT version FROM active_rule_set").fetchone()
    if row is None:
        raise NoActiveVersion("no rule set has been published yet")
    return row["version"]


class VersionCache:
    """version -> compiled RuleIndex. Thread-safe; entries never change."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict[int, RuleIndex] = {}

    def get(self, conn, version: int) -> RuleIndex:
        idx = self._cache.get(version)
        if idx is not None:
            return idx
        row = conn.execute("SELECT rules FROM rule_sets WHERE version = %s", (version,)).fetchone()
        if row is None:
            raise NoActiveVersion(f"rule set version {version} not found")
        idx = RuleIndex(parse_rule_set(row["rules"]))
        with self._lock:
            self._cache.setdefault(version, idx)
        return self._cache[version]
