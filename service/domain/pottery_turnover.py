"""Sequence a glazing bench slot and a verified rack collection handoff."""
from collections import defaultdict

from . import feeds, operations, planning


REQUIRED = ("piece", "room", "finish", "ware_cm", "bench_seconds", "dry_minimum", "dry_maximum")
OPTIONAL = ("limit",)
FIELDS = ("id", "kind", "room", "finishes", "max_dimension", "start_at", "end_at", "buffer", "priority")


def normalize(row):
    feeds.fields(row, FIELDS)
    start, end = feeds.interval(row)
    kind = row["kind"]
    if kind not in ("bench", "rack"):
        raise ValueError("Room calendar entry must be a bench or a rack")
    buffer = feeds.number(row["buffer"], "buffer", 0, 3600)
    if buffer >= end - start:
        raise ValueError("Transition buffer must be shorter than the slot")
    return {"id": feeds.token(row["id"], "id"), "kind": kind,
            "room": feeds.token(row["room"], "room").lower(), "finishes": feeds.tags(row["finishes"], "finishes", 6),
            "max_dimension": feeds.number(row["max_dimension"], "max_dimension", 5, 150), "start_at": start, "end_at": end,
            "buffer": buffer, "priority": feeds.number(row["priority"], "priority", 0, 9)}


def fact(subject, state):
    if not isinstance(state, dict):
        raise ValueError("A studio update must be keyed by piece or slot state")
    kind = state.get("kind")
    if kind == "slot":
        feeds.fields(state, ("kind", "open"))
        return {"kind": "slot", "open": feeds.boolean(state["open"], "open")}
    if kind == "piece":
        feeds.fields(state, ("kind", "status", "ready_at"))
        status = state["status"]
        if status not in ("ready", "wet", "hold"):
            raise ValueError("Piece status must be ready, wet or hold")
        return {"kind": "piece", "status": status, "ready_at": feeds.timestamp(state["ready_at"], "ready_at")}
    raise ValueError("Unsupported studio update kind")


def query(data):
    dry_min = feeds.number(data["dry_minimum"], "dry_minimum", 60, 86400 * 3)
    dry_max = feeds.number(data["dry_maximum"], "dry_maximum", dry_min, 86400 * 5)
    return {"piece": feeds.token(data["piece"], "piece"), "room": feeds.token(data["room"], "room").lower(),
            "finish": feeds.token(data["finish"], "finish").lower(),
            "ware_cm": feeds.number(data["ware_cm"], "ware_cm", 5, 120),
            "bench_seconds": feeds.number(data["bench_seconds"], "bench_seconds", 60, 7200),
            "dry_minimum": dry_min, "dry_maximum": dry_max,
            "limit": feeds.number(data.get("limit", 3), "limit", 1, 10)}


def eligible(row, request, state, start, end):
    if state and (state.state["kind"] != "slot" or not state.state["open"]):
        return "slot_closed_or_mislabeled"
    if request["room"] != row["room"] or request["finish"] not in row["finishes"]:
        return "room_or_finish_unsupported"
    if row["max_dimension"] < request["ware_cm"]:
        return "ware_too_large"
    if max(start, row["start_at"]) >= min(end, row["end_at"]):
        return "slot_outside_turnover_window"
    return None


def timeline(bench, rack, request, ready_at, start, end):
    first = max(bench["start_at"], start, ready_at)
    travel = bench["buffer"] + rack["buffer"]
    # Delay the bench if needed so the dried piece can move directly into the reserved rack time.
    first = max(first, rack["start_at"] - request["bench_seconds"] - travel)
    bench_done = first + request["bench_seconds"]
    rack_start = bench_done + travel
    collection = rack_start + request["dry_minimum"]
    if bench_done + bench["buffer"] > min(bench["end_at"], end):
        return None
    if not rack["start_at"] <= rack_start < collection <= min(rack["end_at"], end):
        return None
    latest = min(rack_start + request["dry_maximum"], rack["end_at"], end)
    return {"bench_start": first, "bench_done": bench_done, "transfer_seconds": travel,
            "rack_start": rack_start, "earliest_collect": collection, "latest_collect": latest}


def propose(rows, request, states, start, end, booked):
    piece = states.get(request["piece"])
    if not piece or piece.state["kind"] != "piece" or piece.state["status"] != "ready":
        return [], {request["piece"]: "ready_completion_unconfirmed"}
    if piece.state["ready_at"] > piece.recorded_at:
        return [], {request["piece"]: "completion_timestamp_in_future"}
    available = defaultdict(list)
    omitted = {}
    for row in rows:
        rejected = eligible(row, request, states.get(row["id"]), start, end)
        if row["id"] == request["piece"]:
            rejected = "piece_identifier_collision"
        if rejected:
            omitted[row["id"]] = rejected
        else:
            available[row["kind"]].append(row)
    outcomes = []
    for bench in available["bench"]:
        for rack in available["rack"]:
            assay = timeline(bench, rack, request, piece.state["ready_at"], start, end)
            if not assay:
                continue
            claims = [planning.claim(bench["id"], assay["bench_start"], assay["bench_done"] + bench["buffer"]),
                      planning.claim(rack["id"], assay["rack_start"], assay["latest_collect"]),
                      planning.claim(request["piece"], assay["bench_start"], assay["latest_collect"])]
            if planning.conflicts(claims, booked):
                continue
            wait = assay["latest_collect"] - assay["earliest_collect"]
            score = 4 * (bench["priority"] + rack["priority"]) + min(wait // 60, 30)
            identity = f'{bench["id"]}+{rack["id"]}'
            evidence = assay | {"piece": request["piece"], "finish": request["finish"], "collection_buffer_seconds": wait}
            current = planning.option(identity, score, claims, evidence, operations.referenced(states, [c["subject"] for c in claims]))
            outcomes.append((assay["earliest_collect"], current))
    outcomes.sort(key=lambda item: (item[0], -item[1]["score"], item[1]["id"]))
    if not outcomes:
        omitted[request["piece"]] = "bench_rack_or_collection_buffer_unavailable"
    return [item for _, item in outcomes[:request["limit"]]], omitted


def readiness(db, data):
    feeds.fields(data, ("piece", "known_at"))
    piece = feeds.token(data["piece"], "piece")
    known = feeds.timestamp(data["known_at"], "known_at")
    latest = operations.snapshot(db, known, known).get(piece)
    if not latest or latest.state["kind"] != "piece":
        return {"piece": piece, "status": "unconfirmed"}
    return {"piece": piece, "status": latest.state["status"], "ready_at": latest.state["ready_at"], "event": latest.number}


ACTIONS = {"inspect-piece-drying": readiness}


def room_windows(db, data):
    feeds.fields(data, ("room", "start_at", "end_at", "known_at"))
    room = feeds.token(data["room"], "room").lower()
    start, end = feeds.interval(data)
    known = feeds.timestamp(data["known_at"], "known_at")
    active = feeds.active(db)
    facts = operations.snapshot(db, known, start)
    candidate = {"bench": [], "rack": []}
    for row in feeds.rows(db, active["feed"]):
        fact = facts.get(row["id"])
        blocked = fact and (fact.state["kind"] != "slot" or not fact.state["open"])
        if row["room"] == room and not blocked and row["start_at"] < end and row["end_at"] > start:
            candidate[row["kind"]].append(row["id"])
    return active | {"room": room, "schedule": candidate}


ACTIONS["inspect-glaze-room-capacity"] = room_windows
