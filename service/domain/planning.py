"""Save recommendations along with the evidence and usage claims each proposes."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds, operations


COMMON = ("plan_id", "known_at", "start_at", "end_at")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS business_plans (
            plan_id TEXT PRIMARY KEY, version INTEGER NOT NULL REFERENCES feed_publications(version),
            digest TEXT NOT NULL, request TEXT NOT NULL, options TEXT NOT NULL, omissions TEXT NOT NULL,
            known_at INTEGER NOT NULL, start_at INTEGER NOT NULL, end_at INTEGER NOT NULL
        )
    """)


def claim(subject, start, end):
    return {"subject": feeds.token(subject, "subject"), "start_at": start, "end_at": end}


def option(identity, score, claims, evidence, states):
    return {"id": identity, "score": score, "claims": claims, "evidence": evidence,
            "facts": {subject: fact.number for subject, fact in sorted(states.items()) if fact is not None}}


def conflicts(claims, booked):
    return sorted({candidate["subject"] for candidate in claims for taken in booked
                   if candidate["subject"] == taken["subject"] and candidate["start_at"] < taken["end_at"]
                   and taken["start_at"] < candidate["end_at"]})


def evaluate(db, rules, request, known_at, start, end, bookings):
    active = feeds.active(db)
    rows = feeds.rows(db, active["feed"])
    states = operations.snapshot(db, known_at, start)
    options, omissions = rules.propose(rows, request, states, start, end, bookings)
    identities = set()
    for item in options:
        identity = item["id"]
        if not isinstance(identity, str) or not 1 <= len(identity) <= 300 or identity in identities:
            raise RuntimeError("Invalid recommendation identity")
        identities.add(identity)
        for proposed in item["claims"]:
            if not start <= proposed["start_at"] < proposed["end_at"] <= end:
                raise RuntimeError("Recommendation claim falls outside request window")
        if conflicts(item["claims"], bookings):
            raise RuntimeError("Candidate has a resource conflict")
    return active, options, omissions


def get(db, plan_id):
    plan = db.execute("""
        SELECT p.*, s.label AS feed FROM business_plans p JOIN feed_publications s USING(version)
        WHERE p.plan_id=?
    """, (plan_id,)).fetchone()
    if not plan:
        raise ServiceError(404, "plan_unknown", "No saved plan with this identifier")
    return plan


def present(plan):
    options = json.loads(plan["options"])
    return {"plan_id": plan["plan_id"], "version": plan["version"], "feed": plan["feed"], "known_at": plan["known_at"],
            "start_at": plan["start_at"], "end_at": plan["end_at"], "options": options,
            "omissions": json.loads(plan["omissions"]), "status": "recommendations" if options else "no_match"}


def make(db, data, rules, occupied):
    feeds.fields(data, (*COMMON, *rules.REQUIRED), rules.OPTIONAL)
    identity = feeds.token(data["plan_id"], "plan_id")
    known = feeds.timestamp(data["known_at"], "known_at")
    start, end = feeds.interval(data)
    if known > start:
        raise ValueError("Plan timestamp cannot follow the start of the proposed window")
    query = rules.query({key: value for key, value in data.items() if key not in COMMON})
    checksum = payload_hash(data)
    previous = db.execute("SELECT digest FROM business_plans WHERE plan_id=?", (identity,)).fetchone()
    if previous:
        if previous["digest"] != checksum:
            raise ServiceError(409, "plan_conflict", "Use a different identifier for a new request")
        return present(get(db, identity))
    active, options, omissions = evaluate(db, rules, query, known, start, end, occupied(db, start, end))
    db.execute("INSERT INTO business_plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (identity, active["version"], checksum, encode(query), encode(options), encode(omissions), known, start, end))
    return present(get(db, identity))


def inspect(db, data):
    feeds.fields(data, ("plan_id",))
    row = get(db, feeds.token(data["plan_id"], "plan_id"))
    live = feeds.active(db)
    return present(row) | {"request": json.loads(row["request"]), "live_version": live["version"]}


def selected(plan, option_id):
    if not isinstance(option_id, str) or not 1 <= len(option_id) <= 300:
        raise ValueError("option_id must identify one recommendation")
    for option in json.loads(plan["options"]):
        if option["id"] == option_id:
            return option
    raise ServiceError(404, "option_unknown", "Option was not in the recorded plan")


def recheck(db, plan, option_id, at, rules, booked):
    source = selected(plan, option_id)
    if at < plan["known_at"]:
        raise ValueError("Review time cannot predate the recorded plan")
    if at > plan["start_at"]:
        return "window_started", source
    if feeds.active(db)["version"] != plan["version"]:
        return "feed_changed", source
    if conflicts(source["claims"], booked):
        return "capacity_taken", source
    query = json.loads(plan["request"])
    active, options, omissions = evaluate(db, rules, query, at, plan["start_at"], plan["end_at"], booked)
    refreshed = next((item for item in options if item["id"] == option_id), None)
    if refreshed is None:
        return "no_longer_recommended", source
    if refreshed != source:
        return "evidence_changed", refreshed
    return "current", refreshed


def compare(db, data, rules, occupied):
    feeds.fields(data, ("plan_id", "option_id", "known_at"))
    plan = get(db, feeds.token(data["plan_id"], "plan_id"))
    at = feeds.timestamp(data["known_at"], "known_at")
    busy = occupied(db, plan["start_at"], plan["end_at"])
    validity, candidate = recheck(db, plan, data["option_id"], at, rules, busy)
    return {"plan_id": plan["plan_id"], "version": plan["version"], "validity": validity, "option": candidate}


def review_queue(db, data):
    feeds.fields(data, (), ("needs_refresh", "limit"))
    stale_only = feeds.boolean(data.get("needs_refresh", False), "needs_refresh")
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    active = feeds.active(db, required=False)
    results = db.execute("""
        SELECT p.plan_id, p.version, s.label AS feed, p.start_at, p.end_at,
               CASE WHEN p.options='[]' THEN 0 ELSE 1 END AS has_options
        FROM business_plans p JOIN feed_publications s USING(version)
        WHERE (?=0 OR p.version<>?) ORDER BY p.start_at, p.plan_id LIMIT ?
    """, (stale_only, active["version"], limit))
    return {"live_version": active["version"], "plans": [dict(row) | {
        "needs_refresh": row["version"] != active["version"], "has_options": bool(row["has_options"])} for row in results]}
