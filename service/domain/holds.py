"""Rack reservations (holds) with margin readback and same-shift rescheduling.

A hold is a front-desk intention to keep one drying rack for one clay piece
inside a service shift.  Approved or completed handoffs and closed racks never
count as remaining margin.  A rack can carry at most one live hold per shift;
retrying the same request never creates a second one.  When two desks report
the same rack, a deterministic award keeps the original rack (collected ten
minutes earlier) and moves the other party to a backup rack that needs one
additional review.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import feeds, handoffs, operations, planning, pottery_turnover as rules

EARLY_PICKUP_SECONDS = 600
ACTIVE_STATES = ("reserved", "contended")
TERMINAL_STATES = ("released", "expired", "confirmed")

RESERVE_FIELDS = ("hold_id", "plan_id", "option_id", "rack_id", "actor", "at",
                  "shift_start", "shift_end")
RESCHEDULE_FIELDS = ("hold_id", "expected_sequence", "target_rack_id", "actor", "at", "reason")
CONTEND_FIELDS = ("rack_id", "shift_start", "shift_end", "actor", "at", "reason")
RELEASE_FIELDS = ("hold_id", "expected_sequence", "actor", "at", "reason")
READBACK_FIELDS = ("room", "piece", "finish", "ware_cm", "dry_minimum", "known_at",
                   "shift_start", "shift_end")
SWEEP_FIELDS = ("at",)
INSPECT_FIELDS = ("hold_id",)
LIST_FIELDS = ()
LIST_OPTIONAL = ("state", "shift_start", "limit")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rack_holds (
            hold_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            option_id TEXT NOT NULL,
            piece_id TEXT NOT NULL,
            room TEXT NOT NULL,
            rack_id TEXT NOT NULL,
            bench_id TEXT NOT NULL,
            shift_start INTEGER NOT NULL,
            shift_end INTEGER NOT NULL,
            state TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            extra_review INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            touched_at INTEGER NOT NULL,
            option_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            claim_json TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rack_hold_events (
            hold_id TEXT NOT NULL REFERENCES rack_holds(hold_id),
            sequence INTEGER NOT NULL,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            at INTEGER NOT NULL,
            note TEXT NOT NULL,
            to_state TEXT NOT NULL,
            rack_id TEXT NOT NULL,
            PRIMARY KEY(hold_id, sequence)
        )
    """)
    # Same-shift uniqueness for live holds is enforced inside each BEGIN IMMEDIATE
    # transaction (reserve, reschedule and the contention ruling); this index keeps
    # rack/shift lookups cheap while a ruling briefly keeps two holds on one rack.
    db.execute("""
        CREATE INDEX IF NOT EXISTS rack_hold_live_rack
        ON rack_holds(rack_id, shift_start) WHERE state IN ('reserved', 'contended')
    """)
    db.execute("CREATE INDEX IF NOT EXISTS rack_hold_piece ON rack_holds(piece_id, shift_start)")


def _note(data, name="reason", limit=200):
    return feeds.text(data[name], name, limit)


def _option_rack(option):
    racks = [claim for claim in option["claims"] if claim["subject"].startswith("rack-")]
    if len(racks) != 1:
        raise ValueError("The selected option must reserve exactly one rack")
    return racks[0]["subject"]


def _rack_row(db, rack_id, room):
    active = feeds.active(db)
    for row in feeds.rows(db, active["feed"]):
        if row["id"] == rack_id:
            if row["kind"] != "rack":
                raise ServiceError(422, "rack_invalid", "The named slot is not a drying rack")
            if row["room"] != room:
                raise ServiceError(422, "rack_room_mismatch", "The rack belongs to a different room")
            return row
    raise ServiceError(404, "rack_unknown", "No rack with this identifier in the active feed")


def _bench_row(db, bench_id):
    active = feeds.active(db)
    for row in feeds.rows(db, active["feed"]):
        if row["id"] == bench_id:
            return row
    raise ServiceError(404, "bench_unknown", "The bench referenced by the hold is no longer in the feed")


def _record_event(db, hold, action, actor, at, note, rack_id):
    sequence = db.execute("SELECT COALESCE(MAX(sequence), 0) + 1 FROM rack_hold_events WHERE hold_id=?",
                          (hold,)).fetchone()[0]
    state = db.execute("SELECT state FROM rack_holds WHERE hold_id=?", (hold,)).fetchone()["state"]
    db.execute("INSERT INTO rack_hold_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (hold, sequence, action, actor, at, note, state, rack_id))


def get_hold(db, hold_id):
    row = db.execute("SELECT * FROM rack_holds WHERE hold_id=?", (hold_id,)).fetchone()
    if not row:
        raise ServiceError(404, "hold_unknown", "No rack hold with this identifier")
    return row


def present(row, events=None):
    payload = {key: row[key] for key in row.keys()}
    payload["option"] = json.loads(payload.pop("option_json"))
    payload["evidence"] = json.loads(payload.pop("evidence_json"))
    payload["claim"] = json.loads(payload.pop("claim_json"))
    payload["extra_review"] = bool(payload["extra_review"])
    if events is not None:
        payload["history"] = events
    return payload


def _history(db, hold_id):
    rows = db.execute("""
        SELECT sequence, action, actor, at, note, to_state, rack_id
        FROM rack_hold_events WHERE hold_id=? ORDER BY sequence
    """, (hold_id,))
    return [dict(row) for row in rows]


def _ready_piece(states, piece_id):
    fact = states.get(piece_id)
    if not fact or fact.state["kind"] != "piece" or fact.state["status"] != "ready":
        return None
    if fact.state["ready_at"] > fact.recorded_at:
        raise ServiceError(422, "completion_timestamp_in_future",
                           "Completion reported in the future cannot hold a rack")
    return fact


def _default_expiry(at, shift_start, shift_end):
    # Holds placed before the shift open expire at open time so walk-in guests
    # still find a rack once the shift begins.
    return max(at + 1, shift_start) if at < shift_start else shift_end


def _expire_if_due(db, row, at):
    if row["state"] in ACTIVE_STATES and row["expires_at"] <= at:
        db.execute("UPDATE rack_holds SET state='expired', touched_at=? WHERE hold_id=?",
                   (at, row["hold_id"]))
        _record_event(db, row["hold_id"], "expire", "system", at,
                      "留位到期自动释放", row["rack_id"])
        return True
    return False


def _active_holds(db, shift_start, at):
    rows = db.execute("""
        SELECT * FROM rack_holds WHERE shift_start=? AND state IN ('reserved', 'contended')
        ORDER BY hold_id
    """, (shift_start,)).fetchall()
    live = []
    for row in rows:
        if _expire_if_due(db, row, at):
            continue
        live.append(row)
    return live


def _insert_hold(db, hold_id, plan, option, rack, shift_start, shift_end, expires_at, at, note, actor):
    piece_id = option_piece_id(option)
    bench_id = next(claim["subject"] for claim in option["claims"]
                    if claim["subject"].startswith("bench-"))
    db.execute("""
        INSERT INTO rack_holds(hold_id, plan_id, option_id, piece_id, room, rack_id, bench_id,
            shift_start, shift_end, state, sequence, expires_at, extra_review, created_at,
            touched_at, option_json, evidence_json, claim_json, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', 1, ?, 0, ?, ?, ?, ?, ?, ?)
    """, (hold_id, plan["plan_id"], option["id"], piece_id, rack["room"], rack["id"], bench_id,
          shift_start, shift_end, expires_at, at, at, encode(option), encode(option["evidence"]),
          encode(rack_claim(option, rack["id"])), note))
    _record_event(db, hold_id, "reserve", actor, at, note, rack["id"])


def reserve(db, data):
    feeds.fields(data, RESERVE_FIELDS, ("expires_at", "note"))
    hold_id = feeds.token(data["hold_id"], "hold_id")
    plan_id = feeds.token(data["plan_id"], "plan_id")
    rack_id = feeds.token(data["rack_id"], "rack_id")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    shift_start, shift_end = feeds.interval(data, "shift_start", "shift_end")
    note = _note(data, "note", 200) if "note" in data else ""
    if "expires_at" in data:
        expires_at = feeds.timestamp(data["expires_at"], "expires_at")
        if not shift_start <= expires_at <= shift_end:
            raise ValueError("expires_at must fall inside the shift window")
    else:
        expires_at = _default_expiry(at, shift_start, shift_end)
    if expires_at <= at:
        raise ServiceError(422, "hold_already_expired", "The hold would expire immediately")

    existing = db.execute("SELECT * FROM rack_holds WHERE hold_id=?", (hold_id,)).fetchone()
    if existing:
        if existing["state"] in TERMINAL_STATES:
            raise ServiceError(409, "hold_closed", "This hold identifier is already closed")
        same = (existing["plan_id"], existing["option_id"], existing["rack_id"], existing["piece_id"],
                existing["shift_start"], existing["shift_end"])
        if same != (plan_id, data["option_id"], rack_id, shift_start, shift_end):
            raise ServiceError(409, "hold_conflict", "Hold identifier already names a different reservation")
        return present(existing, _history(db, hold_id))

    plan = planning.get(db, plan_id)
    option = planning.selected(plan, data["option_id"])
    piece_id = option_piece_id(option)
    piece_duplicate = db.execute("""
        SELECT hold_id FROM rack_holds
        WHERE piece_id=? AND shift_start=? AND state IN ('reserved', 'contended')
    """, (piece_id, shift_start)).fetchone()
    if piece_duplicate:
        raise ServiceError(409, "piece_already_held",
                           "The piece already has a live hold in this shift")

    if _option_rack(option) != rack_id:
        raise ServiceError(422, "rack_not_in_option", "The selected option does not reserve this rack")
    rack = _rack_row(db, rack_id, plan_row_room(plan))
    states = operations.snapshot(db, at, shift_start)
    if _ready_piece(states, piece_id) is None:
        raise ServiceError(422, "ready_completion_unconfirmed",
                           "Confirm the piece completion before holding a rack")

    clash = db.execute("""
        SELECT hold_id FROM rack_holds
        WHERE rack_id=? AND shift_start=? AND state IN ('reserved', 'contended')
    """, (rack_id, shift_start)).fetchone()
    if clash:
        raise ServiceError(409, "rack_already_held",
                           "Rack already has a live hold in this shift; run the contention action")

    _insert_hold(db, hold_id, plan, option, rack, shift_start, shift_end, expires_at, at, note, actor)
    return present(get_hold(db, hold_id), _history(db, hold_id))


def option_piece_id(option):
    return option["evidence"]["piece"]


def plan_row_room(plan):
    return json.loads(plan["request"])["room"]


def rack_claim(option, rack_id):
    return next(claim for claim in option["claims"] if claim["subject"] == rack_id)


def rules_timeline(bench, rack, request, ready_at, start, end):
    return rules.timeline(bench, rack, request, ready_at, start, end)


def _shift_rack_earlier(option, bench, rack, request, shift_end, delta):
    """Move rack entry and earliest collection earlier, keeping the bench plan.

    The transfer buffer is a minimum, so the bench-to-rack gap may grow; the
    winning party enters and collects ``-delta`` seconds earlier on the same
    rack while the glazing bench reservation stays untouched.
    """
    evidence = option["evidence"]
    rack_start = evidence["rack_start"] + delta
    if rack_start < rack["start_at"]:
        return None
    collection = rack_start + request["dry_minimum"]
    latest = min(rack_start + request["dry_maximum"], rack["end_at"], shift_end)
    if not rack["start_at"] <= rack_start < collection <= latest:
        return None
    assay = {**evidence, "rack_start": rack_start, "earliest_collect": collection,
             "latest_collect": latest,
             "collection_buffer_seconds": latest - collection}
    bench_claim = next(claim for claim in option["claims"]
                       if claim["subject"].startswith("bench-"))
    claims = [bench_claim,
              planning.claim(rack["id"], rack_start, latest),
              planning.claim(request["piece"], bench_claim["start_at"], latest)]
    wait = latest - collection
    score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
    return {"id": option["id"], "score": score, "claims": claims,
            "evidence": assay, "facts": option["facts"]}


def _build_option(option, rack, bench, request, assay):
    if assay is None:
        return None
    claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
              planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
              planning.claim(request["piece"], assay["bench_start"], assay["latest_collect"])]
    wait = assay["latest_collect"] - assay["earliest_collect"]
    score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
    identity = f'{bench["id"]}+{rack["id"]}'
    evidence = assay | {"piece": request["piece"], "finish": request["finish"],
                        "collection_buffer_seconds": wait}
    return {"id": identity, "score": score, "claims": claims, "evidence": evidence,
            "facts": option["facts"]}


def _recompute_option(db, hold, target_rack):
    plan = planning.get(db, hold["plan_id"])
    request = json.loads(plan["request"])
    option = json.loads(hold["option_json"])
    bench = _bench_row(db, hold["bench_id"])
    states = operations.snapshot(db, hold["touched_at"], hold["shift_start"])
    ready_at = states[request["piece"]].state["ready_at"]
    assay = rules_timeline(bench, target_rack, request, ready_at, hold["shift_start"], hold["shift_end"])
    rebuilt = _build_option(option, target_rack, bench, request, assay)
    if rebuilt is None:
        raise ServiceError(409, "rack_not_schedulable",
                           "The target rack cannot carry the same turnover in this shift")
    return rebuilt


def reschedule(db, data):
    feeds.fields(data, RESCHEDULE_FIELDS)
    hold_id = feeds.token(data["hold_id"], "hold_id")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    reason = _note(data)
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    target = feeds.token(data["target_rack_id"], "target_rack_id")
    current = get_hold(db, hold_id)
    if current["sequence"] != sequence:
        raise ServiceError(409, "hold_moved", "Review the most recent hold sequence")
    if current["state"] not in ACTIVE_STATES:
        raise ServiceError(409, "hold_not_reschedulable", "Only live holds can be rescheduled")
    if _expire_if_due(db, current, at):
        raise ServiceError(409, "hold_expired", "The hold expired before the reschedule")
    if target == current["rack_id"]:
        raise ServiceError(422, "rack_unchanged", "Choose a different rack for the reschedule")
    if at < current["touched_at"]:
        raise ServiceError(409, "clock_conflict", "Reschedule predates the current hold state")

    target_row = _rack_row(db, target, current["room"])
    clash = db.execute("""
        SELECT hold_id FROM rack_holds
        WHERE rack_id=? AND shift_start=? AND state IN ('reserved', 'contended')
    """, (target, current["shift_start"])).fetchone()
    if clash:
        raise ServiceError(409, "rack_already_held", "The target rack already has a live hold")
    request = json.loads(planning.get(db, current["plan_id"])["request"])
    states = operations.snapshot(db, at, current["shift_start"])
    rejected = rack_eligible(target_row, request, states.get(target), current["shift_start"],
                             current["shift_end"])
    if rejected:
        raise ServiceError(409, "rack_not_eligible", f"The target rack is not eligible: {rejected}")
    if any(item["subject"] == target for item in
           handoffs.occupied(db, current["shift_start"], current["shift_end"])):
        raise ServiceError(409, "rack_booked", "An approved handoff already occupies the target rack")
    rebuilt = _recompute_option(db, current, target_row)

    db.execute("""
        UPDATE rack_holds SET rack_id=?, option_id=?, option_json=?, evidence_json=?, claim_json=?,
            state='reserved', sequence=sequence+1, extra_review=0, touched_at=?, reason=?
        WHERE hold_id=?
    """, (target, rebuilt["id"], encode(rebuilt), encode(rebuilt["evidence"]),
          encode(rack_claim(rebuilt, target)), at, reason, hold_id))
    _record_event(db, hold_id, "reschedule", actor, at, reason, target)
    return present(get_hold(db, hold_id), _history(db, hold_id))


def _award_early(db, hold, rack, at, reason, actor):
    plan = planning.get(db, hold["plan_id"])
    request = json.loads(plan["request"])
    option = json.loads(hold["option_json"])
    bench = _bench_row(db, hold["bench_id"])
    rebuilt = _shift_rack_earlier(option, bench, rack, request, hold["shift_end"],
                                  -EARLY_PICKUP_SECONDS)
    if rebuilt is None:
        raise ServiceError(409, "early_pickup_unschedulable",
                           "The ten-minute early pickup does not fit this rack's window")
    db.execute("""
        UPDATE rack_holds SET option_id=?, option_json=?, evidence_json=?, claim_json=?,
            state='reserved', sequence=sequence+1, touched_at=? WHERE hold_id=?
    """, (rebuilt["id"], encode(rebuilt), encode(rebuilt["evidence"]),
          encode(rack_claim(rebuilt, rack["id"])), at, hold["hold_id"]))
    _record_event(db, hold["hold_id"], "early-pickup", actor, at, reason, rack["id"])


def _admit_contender(db, contender, rack_id, shift_start, shift_end, at, actor):
    """Create the second desk's hold on the contested rack inside the same transaction."""
    feeds.fields(contender, ("hold_id", "plan_id", "option_id"), ("expires_at", "note"))
    hold_id = feeds.token(contender["hold_id"], "hold_id")
    plan = planning.get(db, feeds.token(contender["plan_id"], "plan_id"))
    option = planning.selected(plan, contender["option_id"])
    if _option_rack(option) != rack_id:
        raise ServiceError(422, "rack_not_in_option", "The contender option does not reserve this rack")
    rack = _rack_row(db, rack_id, plan_row_room(plan))
    piece_id = option_piece_id(option)
    states = operations.snapshot(db, at, shift_start)
    if _ready_piece(states, piece_id) is None:
        raise ServiceError(422, "ready_completion_unconfirmed",
                           "Confirm the contender piece completion before the ruling")
    existing = db.execute("SELECT * FROM rack_holds WHERE hold_id=?", (hold_id,)).fetchone()
    if existing:
        if existing["state"] in TERMINAL_STATES:
            raise ServiceError(409, "hold_closed", "The contender identifier is already closed")
        if (existing["plan_id"], existing["option_id"], existing["rack_id"]) != (
                plan["plan_id"], option["id"], rack_id):
            raise ServiceError(409, "hold_conflict",
                               "Contender identifier already names a different reservation")
        return existing
    if db.execute("""
        SELECT 1 FROM rack_holds
        WHERE piece_id=? AND shift_start=? AND state IN ('reserved', 'contended')
    """, (piece_id, shift_start)).fetchone():
        raise ServiceError(409, "piece_already_held",
                           "The contender piece already has a live hold in this shift")
    expires_at = (feeds.timestamp(contender["expires_at"], "expires_at")
                  if "expires_at" in contender else _default_expiry(at, shift_start, shift_end))
    if expires_at <= at:
        raise ServiceError(422, "hold_already_expired", "The contender hold would expire immediately")
    note = contender.get("note", "")
    if note:
        feeds.text(note, "note", 200)
    _insert_hold(db, hold_id, plan, option, rack, shift_start, shift_end, expires_at, at, note, actor)
    return get_hold(db, hold_id)


def contend(db, data):
    feeds.fields(data, CONTEND_FIELDS, ("expires_at", "contender"))
    rack_id = feeds.token(data["rack_id"], "rack_id")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    reason = _note(data)
    shift_start, shift_end = feeds.interval(data, "shift_start", "shift_end")
    rack = _rack_row(db, rack_id, room_of_rack(db, rack_id))
    if "contender" in data and not isinstance(data["contender"], dict):
        raise ValueError("contender must be an object")
    if "contender" in data:
        _admit_contender(db, data["contender"], rack_id, shift_start, shift_end, at, actor)

    holders = _active_holds(db, shift_start, at)
    holders = [row for row in holders if row["rack_id"] == rack_id]
    if not holders:
        raise ServiceError(409, "rack_without_hold",
                           "No live hold on this rack in this shift; reserve it directly")
    if len(holders) > 2:
        raise ServiceError(409, "rack_over_contended",
                           "More than two live holds target this rack; release one before ruling")

    if len(holders) == 1:
        winner = holders[0]
        _award_early(db, winner, rack, at, reason, actor)
        return {"rack_id": rack_id, "winner": present(get_hold(db, winner["hold_id"]),
                                                      _history(db, winner["hold_id"])),
                "rescheduled": []}

    ranked = sorted(holders, key=lambda row: (
        json.loads(row["evidence_json"])["earliest_collect"],
        -json.loads(row["option_json"])["score"], row["hold_id"]))
    winner = ranked[0]
    loser = ranked[1]

    held = {row["rack_id"] for row in _active_holds(db, shift_start, at)}
    booked = {item["subject"] for item in handoffs.occupied(db, shift_start, shift_end)}
    states = operations.snapshot(db, at, shift_start)
    active = feeds.active(db)
    request = json.loads(planning.get(db, loser["plan_id"])["request"])
    bench = _bench_row(db, loser["bench_id"])

    candidates = []
    for row in feeds.rows(db, active["feed"]):
        if row["kind"] != "rack" or row["id"] == rack_id or row["id"] in held or row["id"] in booked:
            continue
        if rack_eligible(row, request, states.get(row["id"]), shift_start, shift_end) is not None:
            continue
        assay = rules_timeline(bench, row, request,
                               states[request["piece"]].state["ready_at"], shift_start, shift_end)
        if assay is None:
            continue
        rebuilt = _build_option(json.loads(loser["option_json"]), row, bench, request, assay)
        candidates.append((assay["earliest_collect"], -rebuilt["score"], row["id"], row, rebuilt))
    if not candidates:
        raise ServiceError(409, "no_backup_rack",
                           "Only the original rack remains; the same-shift reschedule has no target")
    _, _, _, backup_row, backup_option = sorted(candidates)[0]

    _award_early(db, winner, rack, at, reason, actor)
    db.execute("""
        UPDATE rack_holds SET rack_id=?, option_id=?, option_json=?, evidence_json=?, claim_json=?,
            state='contended', sequence=sequence+1, extra_review=1, touched_at=?, reason=?
        WHERE hold_id=?
    """, (backup_row["id"], backup_option["id"], encode(backup_option),
          encode(backup_option["evidence"]), encode(rack_claim(backup_option, backup_row["id"])),
          at, reason, loser["hold_id"]))
    _record_event(db, loser["hold_id"], "reschedule", actor, at, reason, backup_row["id"])
    return {"rack_id": rack_id,
            "winner": present(get_hold(db, winner["hold_id"]), _history(db, winner["hold_id"])),
            "rescheduled": [present(get_hold(db, loser["hold_id"]), _history(db, loser["hold_id"]))]}


def room_of_rack(db, rack_id):
    active = feeds.active(db)
    for row in feeds.rows(db, active["feed"]):
        if row["id"] == rack_id:
            return row["room"]
    raise ServiceError(404, "rack_unknown", "No rack with this identifier in the active feed")


def rack_eligible(row, request, slot_state, start, end):
    if slot_state and (slot_state.state["kind"] != "slot" or not slot_state.state["open"]):
        return "slot_closed_or_mislabeled"
    if request["room"] != row["room"] or request["finish"] not in row["finishes"]:
        return "room_or_finish_unsupported"
    if row["max_dimension"] < request["ware_cm"]:
        return "ware_too_large"
    if max(start, row["start_at"]) >= min(end, row["end_at"]):
        return "slot_outside_turnover_window"
    overlap = min(end, row["end_at"]) - max(start, row["start_at"])
    if overlap < request["dry_minimum"]:
        return "dry_window_too_short"
    return None


def readback(db, data):
    feeds.fields(data, READBACK_FIELDS)
    room = feeds.token(data["room"], "room").lower()
    piece = feeds.token(data["piece"], "piece")
    finish = feeds.token(data["finish"], "finish").lower()
    ware_cm = feeds.number(data["ware_cm"], "ware_cm", 5, 120)
    dry_minimum = feeds.number(data["dry_minimum"], "dry_minimum", 60, 86400 * 3)
    known = feeds.timestamp(data["known_at"], "known_at")
    shift_start, shift_end = feeds.interval(data, "shift_start", "shift_end")
    request = {"room": room, "finish": finish, "ware_cm": ware_cm, "dry_minimum": dry_minimum,
               "piece": piece}

    active = feeds.active(db)
    states = operations.snapshot(db, known, shift_start)
    ready = _ready_piece(states, piece)
    # Walk-in guarantee: once the readback is taken at or after the shift open,
    # pre-open intentions no longer block margin even with an older known_at.
    as_of = known if known < shift_start else shift_start
    holds = {row["rack_id"]: row for row in _active_holds(db, shift_start, as_of)}
    booked = {item["subject"] for item in handoffs.occupied(db, shift_start, shift_end)}

    racks, available, omissions = [], [], {}
    for row in feeds.rows(db, active["feed"]):
        if row["kind"] != "rack":
            continue
        entry = {"rack_id": row["id"], "room": row["room"]}
        if ready is None:
            entry["status"] = "unavailable"
            entry["reason"] = "ready_completion_unconfirmed"
        else:
            rejected = rack_eligible(row, request, states.get(row["id"]), shift_start, shift_end)
            if rejected:
                entry["status"] = "unavailable"
                entry["reason"] = rejected
            elif row["id"] in holds:
                entry["status"] = "held"
                entry["hold_id"] = holds[row["id"]]["hold_id"]
                entry["reason"] = "rack_already_held"
            elif row["id"] in booked:
                entry["status"] = "booked"
                entry["reason"] = "approved_handoff_occupies_rack"
            else:
                entry["status"] = "available"
                available.append(row["id"])
        racks.append(entry)
        if entry["status"] == "unavailable":
            omissions[row["id"]] = entry["reason"]

    return {"room": room, "piece": piece, "shift_start": shift_start, "shift_end": shift_end,
            "known_at": known, "version": active["version"],
            "piece_status": "ready" if ready else "unconfirmed",
            "racks": racks, "available_racks": sorted(available),
            "available_count": len(available), "omissions": omissions}


def release(db, data):
    feeds.fields(data, RELEASE_FIELDS)
    hold_id = feeds.token(data["hold_id"], "hold_id")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    reason = _note(data)
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    current = get_hold(db, hold_id)
    if current["sequence"] != sequence:
        raise ServiceError(409, "hold_moved", "Review the most recent hold sequence")
    if current["state"] not in ACTIVE_STATES:
        raise ServiceError(409, "hold_not_active", "The hold is not live")
    if _expire_if_due(db, current, at):
        return present(get_hold(db, hold_id), _history(db, hold_id))
    db.execute("UPDATE rack_holds SET state='released', sequence=sequence+1, touched_at=? WHERE hold_id=?",
               (at, hold_id))
    _record_event(db, hold_id, "release", actor, at, reason, current["rack_id"])
    return present(get_hold(db, hold_id), _history(db, hold_id))


def sweep(db, data):
    feeds.fields(data, SWEEP_FIELDS)
    at = feeds.timestamp(data["at"], "at")
    due = db.execute("""
        SELECT * FROM rack_holds WHERE state IN ('reserved', 'contended') AND expires_at<=?
        ORDER BY hold_id
    """, (at,)).fetchall()
    expired = []
    for row in due:
        db.execute("UPDATE rack_holds SET state='expired', touched_at=? WHERE hold_id=?",
                   (at, row["hold_id"]))
        _record_event(db, row["hold_id"], "expire", "system", at,
                      "留位到期自动释放", row["rack_id"])
        expired.append(row["hold_id"])
    return {"at": at, "expired": expired, "expired_count": len(expired)}


def inspect(db, data):
    feeds.fields(data, INSPECT_FIELDS)
    hold_id = feeds.token(data["hold_id"], "hold_id")
    return present(get_hold(db, hold_id), _history(db, hold_id))


def list_holds(db, data):
    feeds.fields(data, LIST_FIELDS, LIST_OPTIONAL)
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    query = "SELECT * FROM rack_holds WHERE 1=1"
    params = []
    if "state" in data:
        state = data["state"]
        if not isinstance(state, str) or state not in ACTIVE_STATES + TERMINAL_STATES:
            raise ValueError("Unknown hold state")
        query += " AND state=?"
        params.append(state)
    if "shift_start" in data:
        shift_start = feeds.timestamp(data["shift_start"], "shift_start")
        query += " AND shift_start=?"
        params.append(shift_start)
    query += " ORDER BY shift_start, hold_id LIMIT ?"
    params.append(limit)
    rows = db.execute(query, params).fetchall()
    return {"holds": [present(row) for row in rows]}


ACTIONS = {
    "reserve-rack-hold": reserve,
    "reschedule-rack-hold": reschedule,
    "resolve-rack-contention": contend,
    "release-rack-hold": release,
    "read-rack-margin": readback,
    "sweep-expired-holds": sweep,
    "inspect-rack-hold": inspect,
    "list-rack-holds": list_holds,
}

REPLAY_ACTIONS = {
    "reserve-rack-hold",
    "reschedule-rack-hold",
    "resolve-rack-contention",
    "release-rack-hold",
    "sweep-expired-holds",
}
