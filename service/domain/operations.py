"""Track source-independent live facts, including timestamped corrections and removals."""
from dataclasses import dataclass
import json

from ..codec import encode
from ..errors import ServiceError
from . import feeds


@dataclass(frozen=True)
class Fact:
    number: int
    subject: str
    recorded_at: int
    effective_at: int
    state: dict

    @classmethod
    def from_row(cls, row):
        return cls(row["number"], row["subject"], row["recorded_at"], row["effective_at"], json.loads(row["state"]))

    def present(self):
        return {"event": self.number, "subject": self.subject, "recorded_at": self.recorded_at,
                "effective_at": self.effective_at, "state": self.state}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS operation_facts (
            number INTEGER PRIMARY KEY, fact_id TEXT NOT NULL UNIQUE, subject TEXT NOT NULL,
            recorded_at INTEGER NOT NULL, effective_at INTEGER NOT NULL, state TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS facts_as_of ON operation_facts(subject, effective_at DESC, number DESC)
    """)


def submit(db, data, validate):
    feeds.fields(data, ("fact_id", "subject", "recorded_at", "effective_at", "state", "expected_event"))
    identity = feeds.token(data["fact_id"], "fact_id")
    subject = feeds.token(data["subject"], "subject")
    written = feeds.timestamp(data["recorded_at"], "recorded_at")
    effective = feeds.timestamp(data["effective_at"], "effective_at")
    expected = feeds.number(data["expected_event"], "expected_event", 0, 2**62)
    if abs(effective - written) > 86400 * 60:
        raise ValueError("Effective time may differ from capture time by at most 60 days")
    details = encode(validate(subject, data["state"]))
    old = db.execute("SELECT * FROM operation_facts WHERE fact_id=?", (identity,)).fetchone()
    if old:
        previous = tuple(old[key] for key in ("subject", "recorded_at", "effective_at", "state"))
        if previous != (subject, written, effective, details):
            raise ServiceError(409, "fact_conflict", "Fact identifier already names different operational data")
        return Fact.from_row(old).present()
    latest = db.execute("SELECT number, recorded_at FROM operation_facts WHERE subject=? ORDER BY number DESC LIMIT 1",
                        (subject,)).fetchone()
    if expected != (latest["number"] if latest else 0):
        raise ServiceError(409, "fact_moved", "Review newer operational updates for this subject")
    if latest and latest["recorded_at"] > written:
        raise ServiceError(409, "fact_clock", "Capture time for a subject cannot move backwards")
    cursor = db.execute("""
        INSERT INTO operation_facts(fact_id, subject, recorded_at, effective_at, state) VALUES (?, ?, ?, ?, ?)
    """, (identity, subject, written, effective, details))
    return Fact(cursor.lastrowid, subject, written, effective, json.loads(details)).present()


def snapshot(db, known_at, applies_at):
    rows = db.execute("""
        SELECT * FROM operation_facts WHERE recorded_at<=? AND effective_at<=?
        ORDER BY subject, effective_at DESC, number DESC
    """, (known_at, applies_at))
    current = {}
    for row in rows:
        if row["subject"] not in current:
            current[row["subject"]] = Fact.from_row(row)
    return current


def timeline(db, data):
    feeds.fields(data, ("subject",), ("limit", "known_at"))
    subject = feeds.token(data["subject"], "subject")
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    known = feeds.timestamp(data.get("known_at", feeds.MAX_AT), "known_at")
    logs = db.execute("""
        SELECT * FROM operation_facts WHERE subject=? AND recorded_at<=? ORDER BY number DESC LIMIT ?
    """, (subject, known, limit))
    return {"subject": subject, "history": [Fact.from_row(row).present() for row in logs]}


def by_subject(db, data):
    feeds.fields(data, ("known_at", "applies_at"), ("subjects",))
    known = feeds.timestamp(data["known_at"], "known_at")
    applies = feeds.timestamp(data["applies_at"], "applies_at")
    current = snapshot(db, known, applies)
    if "subjects" in data:
        if not isinstance(data["subjects"], list) or not 1 <= len(data["subjects"]) <= 100:
            raise ValueError("subjects must have between 1 and 100 identifiers")
        wanted = set()
        for item in data["subjects"]:
            subject = feeds.token(item, "subject")
            if subject in wanted:
                raise ValueError("subjects must name distinct identifiers")
            wanted.add(subject)
        current = {subject: fact for subject, fact in current.items() if subject in wanted}
    return {"known_at": known, "applies_at": applies,
            "current": [current[subject].present() for subject in sorted(current)], "watermark": watermark(db)}


def changes(db, data):
    feeds.fields(data, ("after",), ("limit",))
    after = feeds.number(data["after"], "after", 0, 2**62)
    limit = feeds.number(data.get("limit", 25), "limit", 1, 100)
    pending = db.execute("SELECT * FROM operation_facts WHERE number>? ORDER BY number LIMIT ?",
                         (after, limit + 1)).fetchall()
    visible = [Fact.from_row(row).present() for row in pending[:limit]]
    return {"after": after, "next": visible[-1]["event"] if visible else after,
            "more": len(pending) > limit, "facts": visible}


def reconcile(db, data):
    feeds.fields(data, ("before_known_at", "after_known_at", "applies_at"))
    earlier = feeds.timestamp(data["before_known_at"], "before_known_at")
    later = feeds.timestamp(data["after_known_at"], "after_known_at")
    applies = feeds.timestamp(data["applies_at"], "applies_at")
    if later < earlier:
        raise ValueError("The end of a change comparison cannot predate its beginning")
    old = snapshot(db, earlier, applies)
    new = snapshot(db, later, applies)
    changed = []
    for subject, recent in sorted(new.items()):
        prior = old.get(subject)
        if prior == recent:
            continue
        changed.append({"subject": subject, "prior_event": prior.number if prior else None,
                        "current_event": recent.number, "effective_at": recent.effective_at,
                        "old_state": prior.state if prior else None, "current_state": recent.state})
    return {"changes": changed, "applies_at": applies}


def referenced(state, candidate):
    """Pin an option to resource facts that actually participated in its decision."""
    return {key: state.get(key) for key in sorted(candidate)}


def watermark(db):
    return db.execute("SELECT COALESCE(MAX(number), 0) FROM operation_facts").fetchone()[0]
