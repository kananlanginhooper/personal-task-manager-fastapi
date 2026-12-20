"""Bills from the budget dashboard (BUDGET_URL), read-only. Nothing here writes back to the budget.

Two things come of it:
- the Bills card: every bill coming due in the next CARD_DAYS days, overdue ones first (in /api/bootstrap);
- a to-do for each bill, made once its due date is TODO_DAYS away (an overdue bill's lands on today). When the
  budget records the payment, its open to-do is closed. Checking a to-do off here doesn't tell the budget anything.

A paid bill's next date has already moved on to the next cycle, so it stays off the card until that comes near.
The budget's own "paid" flag isn't needed (and the forecast feed doesn't have one): the dates say it all.

Either budget feed works: the forecast (top-level items[] with status active/check/ended) or the older kiosk feed
(categories[].items[]). The feed is re-read every REFRESH_S seconds; if it can't be read, the last good copy stays.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.request
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import Task
from app.db.session import SessionLocal
from app.services.common import add_days, iso_now, log

CARD_DAYS = 14
TODO_DAYS = 7
# a payment recorded up to this many days before the due date counts as paying it
EARLY_DAYS = 20
REFRESH_S = 600
PREFIX = "bill-"

logger = logging.getLogger(__name__)
_feed: dict[str, Any] = {"today": None, "items": []}


def items_of(feed: dict[str, Any]) -> list[dict[str, Any]]:
    """The feed's live bills that have a next due date, in one flat list."""
    if isinstance(feed.get("items"), list):
        # the forecast dates a bill that's past its day and not yet seen to today, with an "overdue" event
        late = {
            e.get("item_id")
            for e in [*(e for a in feed.get("accounts") or [] for e in a.get("events") or []), *(feed.get("untracked") or [])]
            if e.get("status") == "overdue"
        }
        raw = [{**i, "overdue": i.get("id") in late} for i in feed["items"]]
    else:
        raw = [
            {"category": c.get("name") or c.get("label"), **i} for c in feed.get("categories") or [] for i in c.get("items") or []
        ]
    # weekly entries are spending allowances (food, personal money), not bills to pay
    return [
        i for i in raw if i.get("name") and i.get("next_date") and i.get("status") != "ended" and i.get("frequency") != "weekly"
    ]


def key_of(item: dict[str, Any]) -> str:
    """A bill's stable key: the feed's id if it has one, else its name."""
    raw = str(item.get("id") or item["name"])
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:40] or "bill"


def task_id(item: dict[str, Any], due: str) -> str:
    return f"{PREFIX}{key_of(item)}-{due}"


def due_of(tid: str) -> str:
    return tid[-10:]


def money(amount: Any) -> str:
    try:
        a = float(amount)
    except (TypeError, ValueError):
        return ""
    return f"${a:,.0f}" if a == int(a) else f"${a:,.2f}"


def title_of(item: dict[str, Any]) -> str:
    amount = money(item.get("amount"))
    return f"Pay {item['name']}" + (f" · {amount}" if amount else "")


def settles(item: dict[str, Any], due: str) -> bool:
    """Whether the budget shows the payment for this bill's `due` date: its next date has moved past it, and a
    payment was recorded no earlier than EARLY_DAYS before it."""
    paid = item.get("last_paid")
    return item["next_date"] > due and bool(paid) and paid >= add_days(due, -EARLY_DAYS)


def key_from(tid: str) -> str:
    return tid[len(PREFIX) : -11]


def sync(db: Session, items: list[dict[str, Any]], today: str) -> None:
    """Make the to-dos for bills coming due, close the ones the budget shows paid, and set aside the ones the budget
    has moved to another date or dropped (unless the person has moved that to-do themselves)."""
    if not items:
        return  # an empty feed is a budget hiccup, not every bill gone
    live = {key_of(i): i for i in items}
    bills = {t.id: t for t in db.scalars(select(Task).where(Task.id.startswith(PREFIX)))}
    for t in bills.values():
        if t.done or t.status == "skipped":
            continue
        item, due = live.get(key_from(t.id)), due_of(t.id)
        if item and settles(item, due):
            t.done, t.done_at = True, iso_now()
            log(db, "done", t.title, task_id=t.id, extra={"source": "budget"})
        elif not t.moves and (item is None or item["next_date"] != due):
            t.status = "skipped"
            reason = f"the budget now has it due {item['next_date']}" if item else "no longer in the budget"
            log(db, "skip", t.title, task_id=t.id, reason=reason, extra={"source": "budget"})
    open_keys = {key_from(t.id) for t in bills.values() if not t.done and t.status != "skipped"}
    for key, item in live.items():
        due = item["next_date"]
        tid = task_id(item, due)
        if due <= add_days(today, TODO_DAYS) and tid not in bills and key not in open_keys:
            # made once: after that it's the person's to move, skip or check off
            t = Task(
                id=tid,
                title=title_of(item),
                date=max(due, today),
                est=5,
                orig_est=5,
                kind="bill",
                note=f"Was due {due}" if due < today else None,
            )
            db.add(t)
            bills[tid] = t
            log(db, "add", t.title, task_id=t.id, to={"date": t.date}, extra={"source": "budget"})
    db.commit()


def card() -> list[dict[str, Any]]:
    """The Bills card: bills due within CARD_DAYS days, overdue first. `taskId` is the bill's to-do (made a week out),
    so the page can show the bill as done here once that's checked off."""
    today = _feed["today"]
    if not today:
        return []
    horizon = add_days(today, CARD_DAYS)
    rows = sorted(
        (i for i in _feed["items"] if i["next_date"] <= horizon),
        key=lambda i: (not (i["next_date"] < today or i.get("overdue")), i["next_date"], i["name"]),
    )
    return [
        {
            "name": i["name"],
            "amount": i.get("amount"),
            "due": i["next_date"],
            "state": "overdue"
            if i["next_date"] < today or i.get("overdue")
            else ("check" if i.get("status") == "check" else "due"),
            "category": i.get("category"),
            "taskId": task_id(i, i["next_date"]),
        }
        for i in rows
    ]


def fetch(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=8) as r:  # noqa: S310  (the URL is our own setting)
        return json.load(r)


def refresh() -> None:
    try:
        feed = fetch(settings.budget_url)
    except Exception as e:  # noqa: BLE001  (a budget outage must never take the planner down)
        logger.warning("budget feed unreadable: %s", e)
        return
    today = str(feed.get("today") or time.strftime("%Y-%m-%d"))[:10]
    items = items_of(feed)
    _feed.update(today=today, items=items)
    with SessionLocal() as db:
        sync(db, items, today)


async def refresh_loop() -> None:
    while True:
        await asyncio.to_thread(refresh)
        await asyncio.sleep(REFRESH_S)
