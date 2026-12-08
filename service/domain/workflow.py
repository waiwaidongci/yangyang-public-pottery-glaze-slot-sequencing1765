"""Bind the online feed, facts, planning and review operations."""
from . import feeds, handoffs, holds, operations, planning
from . import pottery_turnover as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)
    holds.configure(db)


def stage(db, data):
    return feeds.stage(db, data, rules.normalize)


def submit(db, data):
    return operations.submit(db, data, rules.fact)


def recommend(db, data):
    return planning.make(db, data, rules, handoffs.occupied)


def recheck(db, data):
    return planning.compare(db, data, rules, handoffs.occupied)


def transition(db, data):
    return handoffs.transition(db, data, rules)


ACTIONS = {
    "stage-glaze-room-calendar": stage,
    "publish-glaze-room-calendar": feeds.publish,
    "record-clay-piece-progress": submit,
    "recommend-glaze-turnover": recommend,
    "open-glaze-turnover": handoffs.open_review,
    "review-glaze-turnover": transition,
    "inspect-proposal": planning.inspect,
    "recheck-proposal": recheck,
    "list-proposals": planning.review_queue,
    "inspect-handoff": handoffs.detail,
    "list-pending-handoffs": handoffs.inbox,
    "inspect-claimed-slots": handoffs.conflicts,
    "feed-publications": feeds.history,
    "fact-history": operations.timeline,
    "facts-at": operations.by_subject,
    "feed-fact-changes": operations.changes,
    "compare-live-facts": operations.reconcile,
    **rules.ACTIONS,
    **holds.ACTIONS,
}

REPLAY_ACTIONS = set(holds.REPLAY_ACTIONS)
