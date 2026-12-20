from __future__ import annotations

import os
import tempfile

os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db"))

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db.models import Task  # noqa: E402
from app.db.session import SessionLocal, create_all  # noqa: E402
from app.services import bills  # noqa: E402


def bill(id_, next_date, last_paid=None, status="active", amount=100):
    return {"id": id_, "name": id_.title(), "amount": amount, "next_date": next_date, "last_paid": last_paid, "status": status}


@pytest.fixture
def db():
    create_all()
    with SessionLocal() as s:
        for t in s.scalars(select(Task).where(Task.id.startswith(bills.PREFIX))):
            s.delete(t)
        s.commit()
        yield s


def todos(db):
    return {t.id: t for t in db.scalars(select(Task).where(Task.id.startswith(bills.PREFIX)))}


def test_todo_made_a_week_out_once(db):
    feed = {"items": [bill("rent", "2030-01-05"), bill("phone", "2030-01-20"), bill("gym", "2030-01-03", status="ended")]}
    items = bills.items_of(feed)
    bills.sync(db, items, "2030-01-01")
    bills.sync(db, items, "2030-01-01")
    assert list(todos(db)) == ["bill-rent-2030-01-05"]
    t = todos(db)["bill-rent-2030-01-05"]
    assert (t.title, t.date, t.kind, t.done) == ("Pay Rent · $100", "2030-01-05", "bill", False)


def test_overdue_lands_today_and_moved_todo_isnt_remade(db):
    bills.sync(db, [bill("rent", "2029-12-28")], "2030-01-01")
    t = todos(db)["bill-rent-2029-12-28"]
    assert t.date == "2030-01-01" and t.note == "Was due 2029-12-28"
    t.date = "2030-01-03"
    db.commit()
    bills.sync(db, [bill("rent", "2029-12-28")], "2030-01-02")
    assert todos(db)["bill-rent-2029-12-28"].date == "2030-01-03"


def test_payment_closes_the_todo_and_hides_the_bill(db):
    bills.sync(db, [bill("rent", "2030-01-05")], "2030-01-01")
    # paid on the 3rd: the budget moves the bill to February
    bills.sync(db, [bill("rent", "2030-02-05", last_paid="2030-01-03")], "2030-01-03")
    assert todos(db)["bill-rent-2030-01-05"].done
    bills._feed.update(today="2030-01-03", items=[bill("rent", "2030-02-05", last_paid="2030-01-03")])
    assert bills.card() == []


def test_card_overdue_first_with_its_todo(db):
    items = [bill("rent", "2030-01-05", amount=1250.5), bill("phone", "2029-12-30", status="check"), bill("car", "2030-02-01")]
    bills.sync(db, items, "2030-01-01")
    bills._feed.update(today="2030-01-01", items=items)
    card = bills.card()
    assert [(c["name"], c["state"]) for c in card] == [("Phone", "overdue"), ("Rent", "due")]
    assert all(db.get(Task, c["taskId"]) for c in card)
    assert bills.money(1250.5) == "$1,250.50" and bills.money(1250) == "$1,250"


def test_kiosk_feed_shape():
    item = {"name": "Rent", "amount": 9, "next_date": "2030-01-05", "state": "due"}
    feed = {"categories": [{"name": "Housing", "items": [item]}]}
    assert bills.items_of(feed)[0]["category"] == "Housing"


def test_forecast_overdue_event_marks_the_bill_overdue():
    feed = {
        "items": [bill("rent", "2030-01-01"), bill("phone", "2030-01-01")],
        "accounts": [{"events": [{"item_id": "rent", "status": "overdue", "amount": -100}]}],
    }
    bills._feed.update(today="2030-01-01", items=bills.items_of(feed))
    assert [(c["name"], c["state"]) for c in bills.card()] == [("Rent", "overdue"), ("Phone", "due")]


def test_budget_moving_or_dropping_a_bill_sets_its_todo_aside(db):
    bills.sync(db, [bill("phone", "2030-01-05"), bill("gym", "2030-01-04"), bill("car", "2030-01-03")], "2030-01-01")
    db.get(Task, "bill-car-2030-01-03").moves = [{"type": "drag"}]
    db.commit()
    # the budget moves phone to the 4th, drops gym and car
    bills.sync(db, [bill("phone", "2030-01-04"), bill("rent", "2030-01-20")], "2030-01-01")
    t = todos(db)
    assert t["bill-phone-2030-01-05"].status == "skipped" and not t["bill-phone-2030-01-04"].done
    assert t["bill-gym-2030-01-04"].status == "skipped"
    assert t["bill-car-2030-01-03"].status is None  # the person moved it, so it stays theirs


def test_one_open_todo_per_bill_and_weekly_allowances_left_out(db):
    bills.sync(db, [bill("phone", "2029-12-28")], "2030-01-01")
    db.get(Task, "bill-phone-2029-12-28").moves = [{"type": "drag"}]
    db.commit()
    bills.sync(db, [bill("phone", "2030-01-04")], "2030-01-01")
    assert list(todos(db)) == ["bill-phone-2029-12-28"]
    assert bills.items_of({"items": [{**bill("food", "2030-01-02"), "frequency": "weekly"}]}) == []
    bills.sync(db, [], "2030-01-01")  # an empty feed changes nothing
    assert todos(db)["bill-phone-2029-12-28"].status is None
