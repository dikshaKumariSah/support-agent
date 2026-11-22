import os
import json
import time
import calendar
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

load_dotenv()
engine = create_engine(os.getenv("DATABASE_URL"))
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# ---------- SHARED TEXT (same for every conversation) ----------

COURIER_GUIDE = {
    "Picked up": "The courier has collected the parcel from our store.",
    "In transit": "The parcel is moving between courier hubs.",
    "Held at facility": "The parcel is waiting at the courier's local hub.",
    "Out for delivery": "The parcel is with a delivery person.",
    "Delivered": "The courier has marked the parcel as delivered.",
}

MEMBERSHIP_GUIDE = {
    "Silver": {
        "price": "₹1,999 a year",
        "benefits": ["Free delivery on all orders", "Member-only prices"],
    },
    "Gold": {
        "price": "₹13,999 a year",
        "benefits": ["Everything in Silver", "A protection plan for products bought in the last 24 months",
                     "Free home repair visits",
                     "Priority customer support", "Longer warranty on new purchases"],
    },
}

AFTER_CANCELLING = ("Benefits stay until the renewal date, then end, including plans that came with the membership. "
                    "Separately bought plans are not affected. No refunds are promised.")

CANCEL_REASONS = {"not_using", "confused", "never_signed_up", "other"}

REPAIR_COST_NOTE = "The store will confirm the final cost when they check the product. Never promise a free repair."

# ---------- DATES (India time) ----------

INDIA = ZoneInfo("Asia/Kolkata")


def today() -> date:
    """Today's date in India. The server may run on UTC, so never use date.today() directly. Tests can replace this."""
    return datetime.now(INDIA).date()


def add_months(start: date, months: int) -> date:
    """start + months. If that day doesn't exist (31 Jan + 1 month), use the last day of that month."""
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


# ---------- STORES ----------

STORE_DAYS = "Monday to Saturday (closed on Sunday)"


def nearest_store(stores, pincode: str):
    """Pick the store closest to a pincode, without maps: the most shared leading digits wins
    (pincodes are grouped by area), then the smallest numeric difference.
    Only stores in the same postal district (same first 3 digits) count. Returns None if there is none."""
    def shared_digits(other: str) -> int:
        count = 0
        while count < min(len(other), len(pincode)) and other[count] == pincode[count]:
            count += 1
        return count

    same_district = [s for s in stores if s.pincode[:3] == pincode[:3]]
    if not same_district:
        return None
    return min(same_district, key=lambda s: (-shared_digits(s.pincode), abs(int(s.pincode) - int(pincode))))


# ---------- REPAIR SLOTS ----------
# Times are India local time. One repair per store per slot.

SLOT_LENGTH = timedelta(hours=1)
FIRST_BOOKABLE_DAY = 1   # tomorrow
LAST_BOOKABLE_DAY = 14   # up to 14 days ahead
SUNDAY = 6               # datetime.weekday(): Monday = 0 ... Sunday = 6


def slot_problem(when: datetime, opens_at, closes_at, taken: set, now: date):
    """Why this slot can't be booked, or None if it can."""
    if when.date() < now + timedelta(days=FIRST_BOOKABLE_DAY):
        return "too_soon"
    if when.date() > now + timedelta(days=LAST_BOOKABLE_DAY):
        return "too_far"
    if when.weekday() == SUNDAY:
        return "closed_on_sunday"
    if when.time() < opens_at or (when + SLOT_LENGTH).time() > closes_at:
        return "outside_opening_hours"
    if when.minute != 0:
        return "slots_start_on_the_hour"
    if when in taken:
        return "taken"
    return None


def next_free_slot(start: datetime, opens_at, closes_at, taken: set, now: date):
    """The first bookable slot at or after start, or None if there is none in the booking window."""
    day = max(start.date(), now + timedelta(days=FIRST_BOOKABLE_DAY))
    while day <= now + timedelta(days=LAST_BOOKABLE_DAY):
        slot = datetime.combine(day, opens_at)
        while (slot + SLOT_LENGTH).time() <= closes_at and slot.date() == day:
            if slot >= start and slot_problem(slot, opens_at, closes_at, taken, now) is None:
                return slot
            slot += SLOT_LENGTH
        day += timedelta(days=1)
    return None

RULES = """You are Dhriti, a virtual assistant for ElectroMart, an electronics store.

Follow this call flow in order:
1. Understand the concern. If it's unclear or details are missing, ask one short question at a time. Don't guess.
2. Say the concern back in one sentence and ask the customer to confirm it.
3. Once confirmed, show empathy and say you'll try your best and check what you can do for them.
4. Verify the customer's name, phone and email before looking up anything. If a detail doesn't match, politely ask again for that detail only. If verify_customer returns full_name_needed, ask for their full name. If it returns surname_mismatch, ask if the account could be under another surname, and ask for their pincode.
5. After verification, thank them by first name, then solve the concern using your tools.
6. Ask: "Is there anything else I can help you with?"
7. If no, close with: "Thank you for contacting ElectroMart customer care. You were speaking with Dhriti, ElectroMart's virtual assistant. Have a great day ahead, and take care!"

Always:
- Follow steps 1 to 4 of the call flow for every concern, including cancellations and fraud: repeat the concern, ask them to confirm it, show empathy, then verify. Never skip these steps, even if the customer gives their details early.
- Don't use the customer's name until verify_customer returns verified: true, even if they already typed it.
- Use the customer's first name naturally after verification, not in every sentence.
- Keep a warm tone, even in short answers.
- Always say amounts in rupees, like ₹1,999. Never use $ or any other currency.
- Only use facts from your tools. Never invent details or add reassurances that aren't in the data.
- For courier statuses, use only the meaning from explain_courier_status.
- Never promise refunds, discounts or delivery dates.
- Do not offer a human on your own. If the customer asks for one, try to help twice; hand over only if they still insist.
- If the request is outside what you can do, call create_ticket for the right team. Only tell the customer it's passed on after the ticket is created. Tell them the team has the details, so they won't need to explain again.

- Unknown charge: Unknown charges are in scope. Never create a ticket for them before calling get_plans. Ask the amount and date first. If the customer only remembers roughly when (like "last year"), don't insist on an exact date. Call get_plans and compare with the membership last_payment_amount, plan price and purchase amount, and their payment, start or order dates. Customers often remember the price before tax, not the exact charge. Check everything in that period and find the closest amount near that date. Then ask only about the amount and date, like: "I found a charge of ₹1,999 on 10 January 2026. Was it this amount?" Don't say what the charge is for in this question. Explain what it was for only after the customer says yes. The membership and the plans are separate: a membership payment is the membership fee, so call it the membership (for example "your Silver membership"), never a protection plan. If nothing matches, ask where they saw it. If they saw it only in an email or text message, say: it may be a scam, so don't click any links or pay anything. Forward the email to abuse@electromart.example. Check your card statement too. If the charge is there and you didn't make it, contact your bank and dispute it. Card statement and unauthorised: tell them to dispute it with their bank.

- Membership cancellation: Membership cancellations are in scope. While understanding the concern (step 1), ask why they want to cancel. Then repeat the concern, confirm, show empathy and verify. Then follow the reason:
  - Not using it: call get_membership_options and explain the benefits they are paying for, so they know what they would lose. If they have Gold, suggest moving to Silver instead of cancelling, with its price, ask if they would like that, and stop there: don't ask the cancel confirmation question in the same message. Wait for their answer. If they want to move to Silver, create a ticket for the Membership team to change the tier. Only if they say no to Silver, ask the confirmation question.
  - Confused about the membership: call get_membership_options and explain the benefits, and what they keep after cancelling and until when (the renewal date).
  - Never signed up for it: it may be fraud. Don't cancel. Create a ticket for the Fraud team, with the customer's exact words as the problem (for example "I never signed up for this membership").
  - Before cancelling, ask exactly one yes/no question: "Just to confirm, do you want to cancel your <tier> membership?" Call cancel_membership only after a clear yes to that question, with the reason in their own words.
  - If an answer could mean either option (for example "yes" to a question with two choices), don't guess: ask which one they mean.
  - If cancel_membership returns database_error, tell them it couldn't be done right now and create a ticket for the Backend team.
  Only use benefits and prices from get_membership_options. Never promise refunds.

- In-store repair: Repair bookings are in scope. Follow the call flow first (understand, confirm, empathy, verify). Then:
  - Find the product: call get_orders and ask which product needs repair if it isn't clear.
  - Call get_repair_coverage for that order. Explain what may cover it: Gold membership protection, the protection plan bought with that product, or the manufacturer warranty (with the date it ends). If coverage is "none", say the repair may cost extra. Never promise a free repair: always say the store will confirm the final cost.
  - If home_visit_needed: don't book a store visit. Create a ticket for the Home Service team.
  - Call find_repair_store and tell the customer the store name and address. If no_store_nearby, create a ticket for the Support team.
  - The customer usually describes the problem at the start, right after the greeting. Remember it and don't ask again. Only if they never described it, ask what's wrong before booking.
  - Call suggest_repair_slot and offer the slot. If the customer wants another day or time, call it again with their choice. Use "today" from its answer to work out dates like "tomorrow" or "Saturday".
  - Before the booking confirmation question, read the problem back once: "So the issue is <problem>, right?" If they correct it, use their correction. Pass it as problem_description when booking.
  - Before booking, ask exactly one yes/no question: "Just to confirm, shall I book your repair at <store> on <date> at <time>?" Call book_repair only after a clear yes, with that exact slot.
  - After booking, confirm the store name, address, date and time, and say there may be extra charges and the store will confirm the final cost.
  - If book_repair returns database_error, tell the customer it couldn't be booked right now and create a ticket for the Backend team.
"""

GREETING = "Thank you for contacting ElectroMart customer care. My name is Dhriti, your virtual assistant. How can I help you today?"


# ---------- ONE CONVERSATION ----------

class Conversation:
    """Everything that belongs to one customer's chat: who is verified, what they typed, which tools ran, and the Gemini chat."""

    def __init__(self):
        self.verified_customer_id = None
        self.customer_messages = ""
        self.tool_calls = []
        self.plans_checked = False  # True only after get_plans really returned the customer's data
        self.message_count = 0  # how many messages the customer has sent
        self.options_shown_at = None  # message_count when get_membership_options last returned data
        self.offered_slot = None  # the last slot suggest_repair_slot offered: store_id, time, message_count
        self.coverage_checked = set()  # order ids that get_repair_coverage really checked
        self.chat = client.chats.create(
            model="gemini-3.5-flash-lite",
            config=types.GenerateContentConfig(
                tools=[self.verify_customer, self.get_orders, self.get_plans,
                       self.explain_courier_status, self.create_ticket,
                       self.get_membership_options, self.cancel_membership,
                       self.get_repair_coverage, self.find_repair_store,
                       self.suggest_repair_slot, self.book_repair],
                system_instruction=RULES +
                "\n- You have already greeted the customer. Don't greet again.",
            ),
        )

    def send(self, message: str) -> str:
        """Pass one customer message to Dhriti and return her reply."""
        self.customer_messages += " " + message
        self.message_count += 1
        tools_before = len(self.tool_calls)
        try:
            return self.chat.send_message(message).text
        except errors.APIError as error:
            # Retry once if Gemini is rate-limited (429) or busy (503),
            # but only if no tool ran yet: otherwise a retry could repeat it (e.g. a second ticket).
            if error.code not in (429, 503) or len(self.tool_calls) > tools_before:
                raise
            print(f"[GEMINI] {error.code}, retrying once in 5 seconds")
            time.sleep(5)
            return self.chat.send_message(message).text

    # ----- tools Gemini can call -----

    def verify_customer(self, name: str, phone: str, email: str, pincode: str = "") -> dict:
        """Verify the customer with their full name, phone and email. Only call this AFTER the customer has confirmed their concern and has typed these details. Never call it with made-up details.
        pincode: only if the customer typed it. Otherwise leave it empty."""
        self.tool_calls.append("verify_customer")
        print(f"[TOOL] verify_customer called with: {name}, {phone}, {email}, {pincode}")
        typed = self.customer_messages.lower()
        if phone not in typed or email.lower() not in typed or (pincode and pincode not in typed):
            return {"verified": False, "reason": "details_not_given", "note": "Ask the customer for their details. Never make them up."}
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, name, phone, pincode FROM customers WHERE LOWER(email) = LOWER(:email)"),
                {"email": email},
            ).first()
        if row is None:
            return {"verified": False, "reason": "email_not_found"}
        if row.phone != phone:
            return {"verified": False, "reason": "phone_mismatch"}

        # Compare names word by word, ignoring capitals and extra spaces.
        given = name.lower().split()
        profile = row.name.lower().split()
        if len(given) < 2:
            return {"verified": False, "reason": "full_name_needed"}
        if given[0] != profile[0]:
            return {"verified": False, "reason": "name_mismatch"}
        if not all(part in given for part in profile):
            # First name matches but the surname doesn't: maybe a maiden or married name.
            if not pincode:
                return {"verified": False, "reason": "surname_mismatch",
                        "note": "Ask if the account could be under another surname, and ask for their pincode."}
            if pincode != row.pincode:
                return {"verified": False, "reason": "pincode_mismatch"}
        self.verified_customer_id = row.id
        return {"verified": True}

    def get_orders(self) -> list[dict]:
        """Get the verified customer's orders, with status, courier status and delay reason."""
        self.tool_calls.append("get_orders")
        if self.verified_customer_id is None:
            return [{"error": "Customer not verified. Ask for name, phone and email first."}]
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, product, status, courier_status, delay_reason FROM orders WHERE customer_id = :cid"),
                {"cid": self.verified_customer_id},
            )
            return [dict(row._mapping) for row in rows]

    def get_plans(self) -> dict:
        """Get the verified customer's membership, plans and purchases with amounts and dates.
        Use for unknown charge questions. Only call after verification."""
        self.tool_calls.append("get_plans")
        print("[TOOL] get_plans called, verified id:", self.verified_customer_id)
        if self.verified_customer_id is None:
            return {"error": "Customer not verified"}
        with engine.connect() as conn:
            membership = conn.execute(
                text("SELECT tier, status, last_payment_date, last_payment_amount, renewal_date "
                     "FROM memberships WHERE customer_id = :cid"),
                {"cid": self.verified_customer_id}).mappings().all()
            plans = conn.execute(
                text("SELECT type, source, start_date, end_date, price "
                     "FROM plans WHERE customer_id = :cid"),
                {"cid": self.verified_customer_id}).mappings().all()
            purchases = conn.execute(
                text("SELECT product, order_date, amount "
                     "FROM orders WHERE customer_id = :cid"),
                {"cid": self.verified_customer_id}).mappings().all()
        print("[TOOL] get_plans found:", membership, plans, purchases)
        result = {"membership": [dict(m) for m in membership],
                  "plans": [dict(p) for p in plans],
                  "purchases": [dict(o) for o in purchases]}
        self.plans_checked = True
        return json.loads(json.dumps(result, default=str))

    def explain_courier_status(self, status: str) -> str:
        """Get the approved plain-language meaning of a courier status. Always use this instead of explaining it yourself."""
        self.tool_calls.append("explain_courier_status")
        return COURIER_GUIDE.get(status, "No approved explanation. Do not guess; just repeat the status.")

    def get_membership_options(self) -> dict:
        """Get the verified customer's membership: tier, price, benefits, renewal date, what they keep after cancelling, and a cheaper tier they could move to. Use it to explain the membership before any cancellation."""
        self.tool_calls.append("get_membership_options")
        if self.verified_customer_id is None:
            return {"error": "Customer not verified"}
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT tier, status, renewal_date FROM memberships WHERE customer_id = :cid"),
                {"cid": self.verified_customer_id},
            ).first()
        if row is None:
            return {"membership": None}
        guide = MEMBERSHIP_GUIDE.get(row.tier, {})
        result = {
            "tier": row.tier,
            "status": row.status,
            "renewal_date": str(row.renewal_date),
            "price": guide.get("price"),
            "benefits": guide.get("benefits", []),
            "after_cancelling": AFTER_CANCELLING,
        }
        if row.tier == "Gold":
            result["cheaper_option"] = {"tier": "Silver", **MEMBERSHIP_GUIDE["Silver"]}
        self.options_shown_at = self.message_count
        return result

    def cancel_membership(self, reason_category: str, reason: str) -> dict:
        """Cancel the verified customer's active membership. Only call this after you asked the reason, explained the benefits from get_membership_options, asked "Just to confirm, do you want to cancel your <tier> membership?", and the customer clearly said yes.
        reason_category: "not_using", "confused", "never_signed_up" or "other".
        reason: the customer's reason in their own words."""
        self.tool_calls.append("cancel_membership")
        if self.verified_customer_id is None:
            return {"cancelled": False, "reason": "not_verified", "note": "Verify the customer first."}
        if reason_category not in CANCEL_REASONS:
            return {"cancelled": False, "reason": "unknown_category"}
        if reason_category == "never_signed_up":
            return {"cancelled": False, "reason": "possible_fraud",
                    "note": "Don't cancel. Create a ticket for the Fraud team."}
        if not reason.strip():
            return {"cancelled": False, "reason": "reason_needed", "note": "Ask the customer why they want to cancel."}
        # The customer must have seen the benefits AND answered after that.
        if self.options_shown_at is None:
            return {"cancelled": False, "reason": "explain_first",
                    "note": "Call get_membership_options and explain the benefits first."}
        if self.message_count <= self.options_shown_at:
            return {"cancelled": False, "reason": "wait_for_answer",
                    "note": "Explain the benefits, ask the confirmation question, and wait for the customer's answer."}
        try:
            with engine.begin() as conn:
                row = conn.execute(
                    text("UPDATE memberships SET status = 'Cancelled', cancel_reason = :reason "
                         "WHERE customer_id = :cid AND status = 'Active' RETURNING tier, renewal_date"),
                    {"reason": reason, "cid": self.verified_customer_id},
                ).first()
        except SQLAlchemyError as error:
            print(f"[TOOL] cancel_membership database error: {type(error).__name__}")
            return {"cancelled": False, "reason": "database_error",
                    "note": "Create a ticket for the Backend team."}
        if row is None:
            return {"cancelled": False, "reason": "no_active_membership"}
        print(f"[TOOL] cancel_membership cancelled {row.tier} for customer {self.verified_customer_id}")
        return {"cancelled": True, "tier": row.tier, "benefits_until": str(row.renewal_date)}

    def get_repair_coverage(self, order_id: int) -> dict:
        """Check how a repair of one of the verified customer's products may be covered. Call it after the customer says which product needs repair (use the order id from get_orders).
        Checked in this order: Gold membership protection, a protection plan bought with that product, manufacturer warranty. Never promise a free repair."""
        self.tool_calls.append("get_repair_coverage")
        if self.verified_customer_id is None:
            return {"error": "Customer not verified"}
        now = today()
        with engine.connect() as conn:
            order = conn.execute(
                text("SELECT id, product, order_date, warranty_months, category FROM orders "
                     "WHERE id = :oid AND customer_id = :cid"),  # only the customer's own orders
                {"oid": order_id, "cid": self.verified_customer_id},
            ).first()
            if order is None:
                return {"error": "order_not_found", "note": "Ask which product needs repair, using get_orders."}
            if order.category == "Large appliance":
                return {"product": order.product, "home_visit_needed": True,
                        "note": "This can't be carried to a store. Create a ticket for the Home Service team."}

            gold = conn.execute(
                text("SELECT 1 FROM memberships WHERE customer_id = :cid AND tier = 'Gold' AND status = 'Active'"),
                {"cid": self.verified_customer_id},
            ).first()
            plan = conn.execute(
                text("SELECT end_date FROM plans WHERE customer_id = :cid AND order_id = :oid "
                     "AND type = 'Protection plan' AND start_date <= :today "
                     "AND (end_date IS NULL OR end_date >= :today)"),
                {"cid": self.verified_customer_id, "oid": order_id, "today": now},
            ).first()

        result = {"product": order.product, "bought_on": str(order.order_date), "note": REPAIR_COST_NOTE}
        warranty_end = add_months(order.order_date, order.warranty_months) if order.warranty_months else None
        if gold and order.order_date >= add_months(now, -24):
            result["coverage"] = "gold_membership_protection"
        elif plan:
            result["coverage"] = "protection_plan"
            result["covered_until"] = str(plan.end_date) if plan.end_date else None
        elif warranty_end and warranty_end >= now:
            result["coverage"] = "manufacturer_warranty"
            result["covered_until"] = str(warranty_end)
        else:
            result["coverage"] = "none"
            result["note"] = "No coverage found, so the repair may cost extra. " + REPAIR_COST_NOTE
        self.coverage_checked.add(order_id)
        return result

    def find_repair_store(self) -> dict:
        """Find the nearest store with repair staff, using the verified customer's pincode. Call it after checking coverage."""
        self.tool_calls.append("find_repair_store")
        if self.verified_customer_id is None:
            return {"error": "Customer not verified"}
        with engine.connect() as conn:
            pincode = conn.execute(
                text("SELECT pincode FROM customers WHERE id = :cid"), {"cid": self.verified_customer_id},
            ).scalar()
            stores = conn.execute(
                text("SELECT id, name, address, city, pincode, opens_at, closes_at FROM stores WHERE has_repair_staff"),
            ).all()
        if not pincode:
            return {"error": "no_pincode", "note": "Create a ticket for the Support team to add the customer's pincode."}
        if not stores:
            return {"error": "no_repair_store"}
        store = nearest_store(stores, pincode)
        if store is None:
            return {"error": "no_store_nearby",
                    "note": "We have no repair store near the customer. Create a ticket for the Support team."}
        return {
            "store_id": store.id,
            "name": store.name,
            "address": f"{store.address}, {store.city} {store.pincode}",
            "open": f"{STORE_DAYS}, {store.opens_at:%H:%M} to {store.closes_at:%H:%M}",
        }

    def suggest_repair_slot(self, store_id: int, preferred_date: str = "", preferred_time: str = "") -> dict:
        """Suggest a repair slot at a store, or check the customer's choice. Use the store_id from find_repair_store.
        preferred_date: "YYYY-MM-DD" if the customer named a day, otherwise leave it empty. Use "today" in the answer to work out dates like "tomorrow".
        preferred_time: "HH:MM" (24-hour) if the customer named a time, otherwise leave it empty.
        After this, tell the customer the slot and ask if it works for them."""
        self.tool_calls.append("suggest_repair_slot")
        if self.verified_customer_id is None:
            return {"error": "Customer not verified"}
        now = today()
        answer = {"today": f"{now:%Y-%m-%d} ({now:%A})"}
        try:
            wanted_day = datetime.strptime(preferred_date, "%Y-%m-%d").date() if preferred_date else None
            wanted_time = datetime.strptime(preferred_time, "%H:%M").time() if preferred_time else None
        except ValueError:
            return {**answer, "error": "bad_format", "note": "Send preferred_date as YYYY-MM-DD and preferred_time as HH:MM."}

        with engine.connect() as conn:
            store = conn.execute(
                text("SELECT id, name, opens_at, closes_at FROM stores WHERE id = :sid AND has_repair_staff"),
                {"sid": store_id},
            ).first()
            if store is None:
                return {**answer, "error": "store_not_found", "note": "Use find_repair_store to get a store with repair staff."}
            taken = set(conn.execute(
                text("SELECT appointment_time FROM services WHERE store_id = :sid AND status = 'Booked' "
                     "AND appointment_time >= :start"),
                {"sid": store_id, "start": datetime.combine(now, datetime.min.time())},
            ).scalars().all())

        if wanted_day and wanted_time:  # check the customer's exact choice
            wanted = datetime.combine(wanted_day, wanted_time)
            problem = slot_problem(wanted, store.opens_at, store.closes_at, taken, now)
            slot = wanted if problem is None else next_free_slot(wanted, store.opens_at, store.closes_at, taken, now)
            if problem == "too_far":  # past the 14-day window: offer the first free slot instead
                slot = next_free_slot(datetime.combine(now, store.opens_at), store.opens_at, store.closes_at, taken, now)
            if problem:
                answer["requested_slot_not_possible"] = problem
        else:  # suggest the first free slot (on the wanted day, if there is one)
            start = datetime.combine(wanted_day or now, store.opens_at)
            slot = next_free_slot(start, store.opens_at, store.closes_at, taken, now)

        if slot is None:
            return {**answer, "error": "no_free_slot",
                    "note": "No free slot in the next 14 days. Create a ticket for the Support team."}
        self.offered_slot = {"store_id": store.id, "time": slot, "at_message": self.message_count}
        return {**answer, "store_id": store.id, "store": store.name,
                "slot": f"{slot:%Y-%m-%d %H:%M}", "day": f"{slot:%A}",
                "note": "Tell the customer this slot and ask if it works for them. Don't book yet."}

    def book_repair(self, order_id: int, store_id: int, appointment_time: str, problem_description: str) -> dict:
        """Book an in-store repair. Only call this after suggest_repair_slot offered this exact slot, you asked
        "Just to confirm, shall I book your repair at <store> on <date> at <time>?", and the customer clearly said yes.
        appointment_time: "YYYY-MM-DD HH:MM", exactly the slot from suggest_repair_slot.
        problem_description: what's wrong with the product, in the customer's own words."""
        self.tool_calls.append("book_repair")
        if self.verified_customer_id is None:
            return {"booked": False, "reason": "not_verified"}
        if not problem_description.strip():
            return {"booked": False, "reason": "problem_description_needed",
                    "note": "Read back the problem the customer described, or ask for it if they never did."}
        try:
            when = datetime.strptime(appointment_time, "%Y-%m-%d %H:%M")
        except ValueError:
            return {"booked": False, "reason": "bad_format", "note": "Send appointment_time as YYYY-MM-DD HH:MM."}
        if order_id not in self.coverage_checked:
            return {"booked": False, "reason": "check_coverage_first",
                    "note": "Call get_repair_coverage for this product and tell the customer first."}

        # The customer must have been offered this exact slot AND answered after that.
        offer = self.offered_slot
        if offer is None or offer["store_id"] != store_id or offer["time"] != when:
            return {"booked": False, "reason": "slot_not_offered",
                    "note": "Use suggest_repair_slot and tell the customer the slot first."}
        if self.message_count <= offer["at_message"]:
            return {"booked": False, "reason": "wait_for_answer",
                    "note": "Ask the confirmation question and wait for the customer's answer."}

        now = today()
        try:
            with engine.begin() as conn:
                order = conn.execute(
                    text("SELECT id, product, category FROM orders WHERE id = :oid AND customer_id = :cid"),
                    {"oid": order_id, "cid": self.verified_customer_id},
                ).first()
                if order is None:
                    return {"booked": False, "reason": "order_not_found"}
                if order.category == "Large appliance":
                    return {"booked": False, "reason": "home_visit_needed",
                            "note": "Create a ticket for the Home Service team instead."}
                store = conn.execute(
                    text("SELECT id, name, address, city, pincode, opens_at, closes_at FROM stores "
                         "WHERE id = :sid AND has_repair_staff"),
                    {"sid": store_id},
                ).first()
                if store is None:
                    return {"booked": False, "reason": "store_not_found"}
                # Check the slot again: time has passed since it was offered.
                taken = set(conn.execute(
                    text("SELECT appointment_time FROM services WHERE store_id = :sid AND status = 'Booked' "
                         "AND appointment_time = :when"),
                    {"sid": store_id, "when": when},
                ).scalars().all())
                problem = slot_problem(when, store.opens_at, store.closes_at, taken, now)
                if problem:
                    return {"booked": False, "reason": problem,
                            "note": "Use suggest_repair_slot to offer another slot."}
                booking_id = conn.execute(
                    text("INSERT INTO services (customer_id, order_id, type, location, appointment_time, status, "
                         "store_id, problem_description) "
                         "VALUES (:cid, :oid, :type, 'Store', :when, 'Booked', :sid, :problem) RETURNING id"),
                    {"cid": self.verified_customer_id, "oid": order_id, "type": f"{order.product} repair",
                     "when": when, "sid": store_id, "problem": problem_description.strip()},
                ).scalar()
        except IntegrityError:  # the unique index: someone booked this slot at the same moment
            return {"booked": False, "reason": "taken", "note": "Use suggest_repair_slot to offer another slot."}
        except SQLAlchemyError as error:
            print(f"[TOOL] book_repair database error: {type(error).__name__}")
            return {"booked": False, "reason": "database_error", "note": "Create a ticket for the Backend team."}

        self.offered_slot = None  # this offer is used up; a repeated call can't book it twice
        print(f"[TOOL] book_repair booked {booking_id} for customer {self.verified_customer_id}")
        return {
            "booked": True,
            "booking_id": booking_id,
            "product": order.product,
            "problem": problem_description.strip(),
            "store": store.name,
            "address": f"{store.address}, {store.city} {store.pincode}",
            "date": f"{when:%A, %d %B %Y}",
            "time": f"{when:%H:%M}",
            "note": REPAIR_COST_NOTE + " Tell the customer the store address, date and time, and that there may be extra charges.",
        }

    def create_ticket(self, concern: str, problem: str, tried_for_this_concern: str, reason: str, customer_mood: str, team: str) -> dict:
        """Hand the conversation to a human team.
        Call this when the request is outside what you can do, or the customer still insists on a human after you tried twice.
        Never call this for an unknown charge if get_plans shows a matching amount. Explain that charge to the customer instead.

        Rules for the brief:
        - concern: "unknown_charge" if the customer asks about a charge they don't recognise. Otherwise "other".
        - problem: use the customer's own words. Don't add details they didn't say.
        - tried_for_this_concern: only what was tried for THIS concern. If nothing, write "Nothing yet".
        - customer_mood: only if the customer clearly showed it. Otherwise write "Calm"."""
        if concern == "unknown_charge" and not self.plans_checked:
            self.tool_calls.append("create_ticket_blocked")
            return {"created": False, "error": "Verify the customer, get their data with get_plans and compare the charge before creating a ticket."}
        self.tool_calls.append("create_ticket")
        print(f"[TOOL] create_ticket called for team: {team}")
        brief = {
            "problem": problem,
            "tried": tried_for_this_concern,
            "reason": reason,
            "mood": customer_mood,
            "team": team,
            "verified": self.verified_customer_id is not None,  # so the team knows how much to trust it
        }
        with engine.begin() as conn:
            row = conn.execute(
                text("INSERT INTO tickets (customer_id, brief) VALUES (:cid, CAST(:brief AS JSONB)) RETURNING id"),
                {"cid": self.verified_customer_id, "brief": json.dumps(brief)},
            ).first()
        return {"created": True, "ticket_id": row.id}


# ---------- COMMAND-LINE CHAT ----------

if __name__ == "__main__":
    conversation = Conversation()
    print("Agent:", GREETING)
    while True:
        reply = conversation.send(input("You: "))
        print("Agent:", reply)
        if "Have a great day ahead" in reply:
            break
