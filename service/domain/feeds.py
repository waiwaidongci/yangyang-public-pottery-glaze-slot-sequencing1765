"""Compile source rows into immutable releases and activate them conditionally."""
import json
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
MAX_AT = 4102444799


def fields(data, need, may=()):
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    missing = sorted(set(need) - data.keys())
    extra = sorted(data.keys() - set(need) - set(may))
    if missing or extra:
        raise ValueError(f"Missing fields {missing}; unsupported fields {extra}")


def token(value, name):
    if not isinstance(value, str) or TOKEN.fullmatch(value) is None:
        raise ValueError(f"{name} needs a short stable identifier")
    return value


def number(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def timestamp(value, name):
    return number(value, name, 0, MAX_AT)


def text(value, name, limit):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.strip():
        raise ValueError(f"{name} requires 1–{limit} characters of text")
    return value.strip()


def boolean(value, name):
    if type(value) is not bool:
        raise ValueError(f"{name} must be true or false")
    return value


def tags(value, name, cap):
    if not isinstance(value, list) or not 1 <= len(value) <= cap:
        raise ValueError(f"{name} requires a list of at most {cap} identifiers")
    parsed = [token(entry, name).lower() for entry in value]
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"Duplicate {name} after case normalization")
    return parsed


def interval(data, left="start_at", right="end_at"):
    start, end = timestamp(data[left], left), timestamp(data[right], right)
    if not 0 < end - start <= 86400 * 90:
        raise ValueError("Supply a nonempty interval of at most 90 days")
    return start, end


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS source_feeds (
            label TEXT PRIMARY KEY, digest TEXT NOT NULL, accepted INTEGER NOT NULL, rejected TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS feed_rows (
            label TEXT NOT NULL REFERENCES source_feeds(label), identity TEXT NOT NULL, row TEXT NOT NULL,
            PRIMARY KEY(label, identity)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS feed_publications (
            version INTEGER PRIMARY KEY, label TEXT NOT NULL REFERENCES source_feeds(label), reason TEXT NOT NULL
        )
    """)


def stage(db, data, normalize):
    fields(data, ("feed", "rows"))
    label = token(data["feed"], "feed")
    incoming = data["rows"]
    if not isinstance(incoming, list) or not 1 <= len(incoming) <= 100:
        raise ValueError("rows must be an array of 1–100 records")
    digest = payload_hash(incoming)
    before = db.execute("SELECT * FROM source_feeds WHERE label=?", (label,)).fetchone()
    if before and before["digest"] != digest:
        raise ServiceError(409, "feed_conflict", "Existing feed identifier has a different payload")
    if before:
        quarantined = json.loads(before["rejected"])
        return {"feed": label, "digest": digest, "accepted": before["accepted"], "quarantined": quarantined}
    seen, valid, rejected = set(), {}, []
    for offset, row in enumerate(incoming, 1):
        try:
            identity = token(row.get("id") if isinstance(row, dict) else None, "id")
            if identity in seen:
                raise ServiceError(422, "duplicate_id", f"Source repeats identifier {identity}")
            seen.add(identity)
            valid[identity] = normalize(row)
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"line": offset, "reason": str(exc)})
    if not valid:
        raise ServiceError(422, "empty_feed", "All feed rows were quarantined")
    db.execute("INSERT INTO source_feeds VALUES (?, ?, ?, ?)", (label, digest, len(valid), encode(rejected)))
    db.executemany("INSERT INTO feed_rows VALUES (?, ?, ?)",
                   [(label, identity, encode(row)) for identity, row in sorted(valid.items())])
    return {"feed": label, "digest": digest, "accepted": len(valid), "quarantined": rejected}


def active(db, required=True):
    row = db.execute("SELECT version, label AS feed FROM feed_publications ORDER BY version DESC LIMIT 1").fetchone()
    if row:
        return dict(row)
    if required:
        raise ServiceError(409, "feed_unavailable", "Activate a feed before planning")
    return {"version": 0, "feed": None}


def publish(db, data):
    fields(data, ("feed", "expected_version", "reason"))
    label = token(data["feed"], "feed")
    expected = number(data["expected_version"], "expected_version", 0, 2**62)
    reason = text(data["reason"], "reason", 180)
    before = active(db, required=False)
    if expected != before["version"]:
        raise ServiceError(409, "publication_moved", "Feed was updated since the last review")
    if label == before["feed"]:
        return before
    if not db.execute("SELECT 1 FROM source_feeds WHERE label=?", (label,)).fetchone():
        raise ServiceError(404, "feed_unknown", "Import this feed before publishing")
    version = expected + 1
    db.execute("INSERT INTO feed_publications VALUES (?, ?, ?)", (version, label, reason))
    return {"version": version, "feed": label}


def rows(db, label):
    return [json.loads(row[0]) for row in db.execute("SELECT row FROM feed_rows WHERE label=? ORDER BY identity", (label,))]


def history(db, data):
    fields(data, (), ("limit",))
    limit = number(data.get("limit", 25), "limit", 1, 100)
    logs = db.execute("""
        SELECT version, label AS feed, reason, accepted FROM feed_publications JOIN source_feeds USING(label)
        ORDER BY version DESC LIMIT ?
    """, (limit,))
    return {"active": active(db, required=False), "releases": [dict(row) for row in logs]}
