import json
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai import errors
from sqlalchemy import create_engine, text
import agent
from agent import Conversation, add_months, nearest_store, next_free_slot, slot_problem
from main import app


@pytest.fixture
def conv():
    """A brand-new conversation for each test that asks for it."""
    return Conversation()


def talk(conv, messages):
    """Send customer messages to Dhriti one by one."""
    for message in messages:
        reply = conv.send(message)
        print("CUSTOMER:", message)
        print("AGENT:", reply)


# ---------- Tests that call Gemini ----------

def test_charge_matches_membership(conv):
    talk(conv, [
        "I see an unknown charge on my card",
        "1999 on 10 January 2026",
        "Asha Rao, 9800000001, asha@example.com",
    ])
    assert "get_plans" in conv.tool_calls
    assert "create_ticket" not in conv.tool_calls


def test_charge_matches_nothing(conv):
    talk(conv, [
        "I see an unknown charge on my card",
        "4321 on 3 March 2026",
        "Asha Rao, 9800000001, asha@example.com",
    ])
    assert "get_plans" in conv.tool_calls
    assert "create_ticket" not in conv.tool_calls


# ---------- Tests without Gemini ----------

def test_guard_blocks_charge_ticket_before_get_plans(conv):
    result = conv.create_ticket(
        concern="unknown_charge", problem="unknown charge", tried_for_this_concern="Nothing yet",
        reason="test", customer_mood="Calm", team="Billing",
    )
    assert result["created"] is False
    assert "create_ticket" not in conv.tool_calls


def test_guard_blocks_charge_ticket_when_get_plans_failed(conv):
    # get_plans is called, but fails because the customer isn't verified
    assert conv.get_plans() == {"error": "Customer not verified"}
    assert "get_plans" in conv.tool_calls
    result = conv.create_ticket(
        concern="unknown_charge", problem="unknown charge", tried_for_this_concern="Nothing yet",
        reason="test", customer_mood="Calm", team="Billing",
    )
    assert result["created"] is False
    assert "create_ticket" not in conv.tool_calls


def test_get_plans_needs_verification(conv):
    assert conv.get_plans() == {"error": "Customer not verified"}


def test_get_plans_returns_purchases(conv):
    conv.verified_customer_id = 1
    result = conv.get_plans()
    laptop = {"product": "Laptop", "order_date": "2026-11-05", "amount": "54999.00"}
    assert laptop in result["purchases"]


@pytest.mark.parametrize("name, email, pincode, expected", [
    ("  ASHA kumari  rao", "asha@example.com", "", True),               # middle name, capitals, extra spaces
    ("Asha Rao", "Asha@Example.COM", "", True),                         # email capitals
    ("Asha", "asha@example.com", "", "full_name_needed"),               # first name only
    ("Usha Rao", "asha@example.com", "", "name_mismatch"),              # wrong first name
    ("Asha Sharma", "asha@example.com", "", "surname_mismatch"),        # other surname, no pincode yet
    ("Asha Sharma", "asha@example.com", "560001", True),                # other surname, right pincode
    ("Asha Sharma", "asha@example.com", "110001", "pincode_mismatch"),  # other surname, wrong pincode
])
def test_verify_customer_name_rules(conv, name, email, pincode, expected):
    conv.customer_messages = f"{name}, 9800000001, {email} {pincode}"  # what the customer typed
    result = conv.verify_customer(name=name, phone="9800000001", email=email, pincode=pincode)
    if expected is True:
        assert result == {"verified": True}
        assert conv.verified_customer_id == 1
    else:
        assert result["reason"] == expected
        assert conv.verified_customer_id is None


def test_conversations_do_not_share_verification():
    asha = Conversation()
    stranger = Conversation()
    asha.verified_customer_id = 1
    assert stranger.verified_customer_id is None
    assert stranger.get_plans() == {"error": "Customer not verified"}


def test_chat_unknown_conversation_returns_404():
    client = TestClient(app)
    response = client.post("/chat", json={"message": "hi", "conversation_id": "does-not-exist"})
    assert response.status_code == 404


def test_home_serves_chat_page():
    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Dhriti" in response.text


# ---------- Membership cancellation (local database only) ----------

def membership(customer_id):
    """Read a membership's status and cancel reason straight from the database."""
    with agent.engine.connect() as conn:
        return conn.execute(
            text("SELECT status, cancel_reason FROM memberships WHERE customer_id = :cid"),
            {"cid": customer_id},
        ).first()


@pytest.fixture
def restore_memberships():
    """After the test, put Asha's and Ravi's memberships back to Active, even if the test failed."""
    yield
    with agent.engine.begin() as conn:
        conn.execute(text(
            "UPDATE memberships SET status = 'Active', cancel_reason = NULL WHERE customer_id IN (1, 2)"
        ))


def test_cancel_needs_verification(conv):
    result = conv.cancel_membership(reason_category="not_using", reason="I don't use it")
    assert result["reason"] == "not_verified"
    assert membership(1).status == "Active"


def test_cancel_never_signed_up_is_not_cancelled(conv):
    conv.verified_customer_id = 1
    result = conv.cancel_membership(reason_category="never_signed_up", reason="I never signed up")
    assert result["reason"] == "possible_fraud"
    assert membership(1).status == "Active"


def show_options_and_reply(conv):
    """What happens in a real chat before a cancel: Dhriti shows the options, then the customer answers."""
    conv.get_membership_options()
    conv.message_count += 1  # the customer's reply, e.g. "Yes, cancel it"


def test_cancel_refused_before_options_shown(conv):
    conv.verified_customer_id = 1
    result = conv.cancel_membership(reason_category="not_using", reason="I don't use it")
    assert result["reason"] == "explain_first"
    assert membership(1).status == "Active"


def test_cancel_refused_in_same_turn_as_options(conv):
    # Chat 4's bug: options and cancel in the same turn, with no customer answer in between.
    conv.verified_customer_id = 1
    conv.get_membership_options()
    result = conv.cancel_membership(reason_category="other", reason="Too expensive")
    assert result["reason"] == "wait_for_answer"
    assert membership(1).status == "Active"


def test_cancel_membership_success(conv, restore_memberships):
    conv.verified_customer_id = 1
    show_options_and_reply(conv)
    result = conv.cancel_membership(reason_category="not_using", reason="I don't shop here anymore")
    assert result == {"cancelled": True, "tier": "Silver", "benefits_until": "2027-01-10"}
    row = membership(1)
    assert row.status == "Cancelled"
    assert row.cancel_reason == "I don't shop here anymore"


def test_cancel_twice_finds_no_active_membership(conv, restore_memberships):
    conv.verified_customer_id = 1
    show_options_and_reply(conv)
    conv.cancel_membership(reason_category="other", reason="Too expensive")
    result = conv.cancel_membership(reason_category="other", reason="Too expensive")
    assert result["reason"] == "no_active_membership"


def test_cancel_database_error(conv, monkeypatch):
    real_engine = agent.engine
    conv.verified_customer_id = 1
    show_options_and_reply(conv)  # uses the real database, before we break it
    # Point the agent at a database address where nothing is running, so the UPDATE really fails.
    # monkeypatch puts the real engine back automatically after the test.
    monkeypatch.setattr(agent, "engine", create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none?connect_timeout=2"))
    result = conv.cancel_membership(reason_category="not_using", reason="I don't use it")
    assert result["reason"] == "database_error"
    with real_engine.connect() as conn:  # check with the real database: nothing changed
        status = conn.execute(text("SELECT status FROM memberships WHERE customer_id = 1")).scalar()
    assert status == "Active"


def test_gold_membership_offers_silver(conv):
    conv.verified_customer_id = 2
    result = conv.get_membership_options()
    assert result["tier"] == "Gold"
    assert result["cheaper_option"]["tier"] == "Silver"
    assert result["cheaper_option"]["price"] == "₹1,999 a year"


# ---------- Retry when Gemini is busy (no real Gemini calls) ----------

def gemini_error(code):
    return errors.APIError(code, {"error": {"code": code, "message": "test", "status": "TEST"}})


class FakeChat:
    """Stands in for the Gemini chat: raises the given errors first, then answers."""

    def __init__(self, failures, conv=None, run_tool=False):
        self.failures = list(failures)
        self.calls = 0
        self.conv = conv
        self.run_tool = run_tool

    def send_message(self, message):
        self.calls += 1
        if self.failures:
            if self.run_tool:  # pretend a tool ran before the error
                self.conv.tool_calls.append("create_ticket")
            raise self.failures.pop(0)
        return SimpleNamespace(text="Hello from Dhriti")


def test_send_retries_once_when_gemini_is_busy(conv, monkeypatch):
    monkeypatch.setattr(agent.time, "sleep", lambda seconds: None)  # don't really wait
    conv.chat = FakeChat([gemini_error(503)])
    assert conv.send("hi") == "Hello from Dhriti"
    assert conv.chat.calls == 2
    assert conv.message_count == 1  # the message is counted once, not per attempt


def test_send_does_not_retry_after_a_tool_ran(conv, monkeypatch):
    monkeypatch.setattr(agent.time, "sleep", lambda seconds: None)
    conv.chat = FakeChat([gemini_error(429)], conv=conv, run_tool=True)
    with pytest.raises(errors.APIError):
        conv.send("hi")
    assert conv.chat.calls == 1  # no retry: it could repeat the tool (e.g. a second ticket)


# ---------- Ticket brief (no real database writes) ----------

class FakeEngine:
    """Stands in for the database: remembers what create_ticket would save, and saves nothing."""

    def __init__(self):
        self.saved = None

    def begin(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params):
        self.saved = params
        return SimpleNamespace(first=lambda: SimpleNamespace(id=1))


@pytest.mark.parametrize("customer_id, expected", [(None, False), (1, True)])
def test_ticket_brief_says_if_customer_was_verified(conv, monkeypatch, customer_id, expected):
    fake = FakeEngine()
    monkeypatch.setattr(agent, "engine", fake)
    conv.verified_customer_id = customer_id
    result = conv.create_ticket(
        concern="other", problem="I want to talk to a human", tried_for_this_concern="Nothing yet",
        reason="Customer insists on a human", customer_mood="Calm", team="Support",
    )
    assert result["created"] is True
    assert json.loads(fake.saved["brief"])["verified"] is expected


# ---------- In-store repair (today is frozen; bookings are local and deleted afterwards) ----------

FROZEN_TODAY = date(2026, 11, 23)  # a Monday


@pytest.fixture
def frozen_today(monkeypatch):
    """Make agent.today() always return the same day, so date-based tests never break as time passes."""
    monkeypatch.setattr(agent, "today", lambda: FROZEN_TODAY)


@pytest.fixture
def cleanup_bookings():
    """Collects the ids of bookings a test creates, and deletes only those afterwards (even if the test failed)."""
    created = []
    yield created
    if created:
        with agent.engine.begin() as conn:
            conn.execute(text("DELETE FROM services WHERE id = ANY(:ids)"), {"ids": created})


def ready_to_book(conv, customer_id, order_id, day, hour):
    """What happens in a real chat before booking: verify, check coverage, offer the slot, customer answers."""
    conv.verified_customer_id = customer_id
    conv.get_repair_coverage(order_id)
    conv.suggest_repair_slot(1, day, hour)
    conv.message_count += 1  # the customer says "Yes"


def test_add_months_uses_last_day_of_short_month():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2024, 8, 10), 12) == date(2025, 8, 10)


@pytest.mark.parametrize("pincode, expected", [
    ("560041", "Indiranagar"),  # Jayanagar's own area, but Jayanagar has no repair staff
    ("560001", "MG Road"),
    ("560070", "Whitefield"),
    ("110001", None),           # another city: no store nearby
])
def test_nearest_store(pincode, expected):
    repair_stores = [SimpleNamespace(name="MG Road", pincode="560001"),
                     SimpleNamespace(name="Indiranagar", pincode="560038"),
                     SimpleNamespace(name="Whitefield", pincode="560066")]
    store = nearest_store(repair_stores, pincode)
    assert (store.name if store else None) == expected


@pytest.mark.parametrize("when, expected", [
    (datetime(2026, 11, 23, 16, 0), "too_soon"),               # today
    (datetime(2026, 12, 15, 11, 0), "too_far"),                # more than 14 days ahead
    (datetime(2026, 11, 29, 15, 0), "closed_on_sunday"),
    (datetime(2026, 11, 24, 20, 0), "outside_opening_hours"),
    (datetime(2026, 11, 24, 10, 30), "slots_start_on_the_hour"),
    (datetime(2026, 11, 24, 10, 0), "taken"),
    (datetime(2026, 11, 25, 15, 0), None),                     # fine
])
def test_slot_problem(when, expected):
    taken = {datetime(2026, 11, 24, 10, 0)}
    assert slot_problem(when, time(10), time(19), taken, FROZEN_TODAY) == expected


def test_next_free_slot_skips_a_taken_slot():
    taken = {datetime(2026, 11, 24, 10, 0)}
    assert next_free_slot(datetime(2026, 11, 24, 10, 0), time(10), time(19), taken, FROZEN_TODAY) == datetime(2026, 11, 24, 11, 0)


@pytest.mark.parametrize("customer_id, order_id, expected", [
    (1, 1, "protection_plan"),             # Asha's Laptop: plan bought with it
    (1, 3, "none"),                        # Asha's 2024 Headphones: may cost extra
    (2, 4, "gold_membership_protection"),  # Ravi's Phone: Gold Active, bought within 24 months
    (2, 2, "home_visit_needed"),           # Ravi's Washing machine: large appliance
    (2, 1, "order_not_found"),             # Ravi asks about Asha's Laptop
])
def test_repair_coverage(conv, frozen_today, customer_id, order_id, expected):
    conv.verified_customer_id = customer_id
    result = conv.get_repair_coverage(order_id)
    if "home_visit_needed" in result:
        actual = "home_visit_needed"
    else:
        actual = result.get("coverage") or result.get("error")
    assert actual == expected
    assert "free" not in json.dumps(result).replace("Never promise a free repair", "")


def test_gold_protection_only_for_last_24_months(conv, monkeypatch):
    monkeypatch.setattr(agent, "today", lambda: date(2028, 10, 1))  # Ravi's Phone is now over 24 months old
    conv.verified_customer_id = 2
    assert conv.get_repair_coverage(4)["coverage"] == "none"  # its 12-month warranty has ended too


def test_find_repair_store_for_asha(conv):
    conv.verified_customer_id = 1
    assert conv.find_repair_store()["store_id"] == 1


def test_suggest_slot_without_preference(conv, frozen_today):
    conv.verified_customer_id = 1
    result = conv.suggest_repair_slot(1)
    assert result["slot"] == "2026-11-24 10:00"
    assert conv.offered_slot["time"] == datetime(2026, 11, 24, 10, 0)


def test_suggest_slot_on_sunday_offers_monday(conv, frozen_today):
    conv.verified_customer_id = 1
    result = conv.suggest_repair_slot(1, "2026-11-29", "15:00")
    assert result["requested_slot_not_possible"] == "closed_on_sunday"
    assert result["slot"] == "2026-11-30 10:00"


def test_book_refuses_empty_problem(conv, frozen_today):
    ready_to_book(conv, 1, 1, "2026-11-25", "15:00")
    assert conv.book_repair(1, 1, "2026-11-25 15:00", "   ")["reason"] == "problem_description_needed"


def test_book_refuses_without_coverage_check(conv, frozen_today):
    conv.verified_customer_id = 1
    conv.suggest_repair_slot(1, "2026-11-25", "15:00")
    conv.message_count += 1
    assert conv.book_repair(1, 1, "2026-11-25 15:00", "Screen is cracked")["reason"] == "check_coverage_first"


def test_book_refuses_slot_not_offered(conv, frozen_today):
    ready_to_book(conv, 1, 1, "2026-11-25", "15:00")
    assert conv.book_repair(1, 1, "2026-11-25 16:00", "Screen is cracked")["reason"] == "slot_not_offered"


def test_book_refuses_before_customer_answers(conv, frozen_today):
    conv.verified_customer_id = 1
    conv.get_repair_coverage(1)
    conv.suggest_repair_slot(1, "2026-11-25", "15:00")  # offered, but no customer message since
    assert conv.book_repair(1, 1, "2026-11-25 15:00", "Screen is cracked")["reason"] == "wait_for_answer"


def test_book_repair_saves_problem_description(conv, frozen_today, cleanup_bookings):
    ready_to_book(conv, 1, 1, "2026-11-25", "15:00")
    result = conv.book_repair(1, 1, "2026-11-25 15:00", "Screen is cracked")
    assert result["booked"] is True
    cleanup_bookings.append(result["booking_id"])
    with agent.engine.connect() as c:
        row = c.execute(text("SELECT store_id, location, status, problem_description FROM services WHERE id = :id"),
                        {"id": result["booking_id"]}).first()
    assert tuple(row) == (1, "Store", "Booked", "Screen is cracked")


def test_same_slot_twice_is_taken(frozen_today, cleanup_bookings):
    ravi = Conversation()
    ready_to_book(ravi, 2, 4, "2026-11-25", "15:00")  # Ravi is offered 15:00 and answers...
    asha = Conversation()
    ready_to_book(asha, 1, 1, "2026-11-25", "15:00")
    first = asha.book_repair(1, 1, "2026-11-25 15:00", "Screen is cracked")  # ...but Asha books it first
    cleanup_bookings.append(first["booking_id"])
    assert ravi.book_repair(4, 1, "2026-11-25 15:00", "Battery drains fast")["reason"] == "taken"
