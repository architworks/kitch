"""Live steps for one chat turn, in kitchen voice.

While a chat turn runs, every tool call the agents make (including the
Instamart agent nested inside a chat tool) becomes one line the person can
watch: "Checking the pantry", "Looking up paneer on Instamart". A line starts
when the tool is called and ends when its result comes back, so nothing shown
here is timed or invented.

The tracker lives in a ContextVar for the duration of a streamed chat request.
Outside one (the plain /api/chat endpoint, photo analysis, tests) observing an
event does nothing. Labels are built only from tool names and arguments; they
are sent to the person's own browser and never logged.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar, Token
from datetime import date, timedelta
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)

StepSink = Callable[[Dict[str, Any]], None]

# Tools too small to be worth a line, and wrappers whose nested agent shows its
# own steps.
HIDDEN_TOOLS = {
    "get_current_datetime",
    "list_grocery_providers_tool",
    "transfer_to_agent",
    "instamart_conversation_tool",
    "sync_provider_cart_tool",
    "read_scoped_native_cart_tool",
    "record_instamart_cart_result_tool",
}

# Hand-offs between agents. The specialist's own tool calls show as steps, so
# the hand-off itself is neither shown nor counted as tool time.
DELEGATION_TOOLS = {
    "chef_planner", "recipe_grocery_planner", "recipe_detail_planner", "nutrition_tracker",
    "finish_task",
}

INSTAMART_TOOLS = {
    "get_addresses", "search_products", "your_go_to_items", "get_cart", "update_cart",
    "clear_cart", "list_coupons", "apply_coupon", "get_payment_options", "get_orders",
    "get_order_details", "track_order", "get_delivery_status", "check_payment_status",
    "get_provider_cart_tool", "configure_instamart_review_tool",
}

FIXED_LABELS = {
    "get_pantry_state_tool": "Checking the pantry",
    "get_pantry_stock_tool": "Checking the pantry",
    "patch_pantry_tool": "Updating the pantry shelf",
    "replace_pantry_tool": "Updating the pantry shelf",
    "reconcile_native_cart_with_pantry_tool": "Crossing off what’s already at home",
    "get_grocery_cart_tool": "Reading the shopping list",
    "clear_planned_grocery_cart_tool": "Clearing the list",
    "save_recipe_grocery_plan_tool": "Writing down the recipe",
    "update_recipe_grocery_plan_tool": "Writing down the recipe",
    "get_recipe_grocery_plan_tool": "Flipping through saved recipes",
    "list_recipe_grocery_plans_tool": "Flipping through saved recipes",
    "delete_recipe_grocery_plan_tool": "Removing a saved recipe",
    "search_household_memory_tool": "Remembering what the household likes",
    "update_household_memory_tool": "Noting that down for next time",
    "get_macro_diary_tool": "Reading the food diary",
    "update_nutrition_entry_tool": "Updating the food diary",
    "delete_nutrition_entry_tool": "Updating the food diary",
    "update_nutrition_targets_tool": "Updating nutrition targets",
    "update_household_configuration_tool": "Updating household settings",
    "get_provider_cart_tool": "Peeking into the Instamart basket",
    "get_cart": "Peeking into the Instamart basket",
    "clear_cart": "Emptying the Instamart basket",
    "your_go_to_items": "Checking your usual Instamart buys",
    "get_addresses": "Checking where to deliver",
    "get_payment_options": "Checking how you can pay",
    "list_coupons": "Looking for coupons",
    "apply_coupon": "Trying the coupon",
    "get_orders": "Looking up your orders",
    "get_order_details": "Looking up your orders",
    "track_order": "Tracking your order",
    "get_delivery_status": "Tracking your order",
    "check_payment_status": "Checking the payment",
}

MAX_SUBJECT_CHARS = 48


def _text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= MAX_SUBJECT_CHARS else text[: MAX_SUBJECT_CHARS - 1].rstrip() + "…"


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _day_phrase(raw: Any, today: date | None, possessive: bool = True) -> str:
    """'tomorrow’s', 'Friday’s' or '12 Nov’s' for one ISO date."""
    try:
        day = date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return ""
    suffix = "’s" if possessive else ""
    if today is not None:
        offset = (day - today).days
        if offset == 0:
            return "today" + suffix
        if offset == 1:
            return "tomorrow" + suffix
        if 1 < offset < 7:
            return day.strftime("%A") + suffix
    return f"{day.day} {day.strftime('%b')}" + suffix


def _plan_phrase(start: Any, end: Any, today: date | None) -> str:
    """'tomorrow’s plan', 'this week’s plan' or 'the plan'."""
    try:
        first = date.fromisoformat(str(start or "")[:10])
        last = date.fromisoformat(str(end or start or "")[:10])
    except ValueError:
        return "the plan"
    if first == last:
        return f"{_day_phrase(first.isoformat(), today)} plan"
    if (last - first).days >= 4:
        if today is not None and first <= today + timedelta(days=7) and last >= today:
            return "this week’s plan"
        return "the week’s plan"
    return "the plan"


def _slot_phrase(plan_date: Any, slot: Any, today: date | None) -> str:
    day = _day_phrase(plan_date, today)
    meal = str(slot or "").strip().lower()
    if day and meal:
        return f"{day} {meal}"
    return day.removesuffix("’s") or "the plan"


def step_label(name: str, args: Dict[str, Any] | None, today: date | None = None) -> str | None:
    """The line shown for one tool call, or None when it is not worth a line."""
    if name in HIDDEN_TOOLS or name in DELEGATION_TOOLS:
        return None
    args = args if isinstance(args, dict) else {}
    if name in FIXED_LABELS:
        return FIXED_LABELS[name]
    if name == "get_meal_schedule_tool":
        return f"Reading {_plan_phrase(args.get('start_date'), args.get('end_date'), today)}"
    if name == "update_dated_meals_tool":
        edits = [edit for edit in _list(args.get("edits")) if isinstance(edit, dict)]
        if len(edits) == 1:
            edit = edits[0]
            dish = _text(edit.get("meal_name"))
            where = _slot_phrase(edit.get("plan_date"), edit.get("meal_slot"), today)
            return f"Writing {dish} into {where}" if dish else f"Updating {where}"
        return f"Updating {len(edits)} meals in the plan" if edits else "Updating the plan"
    if name == "replace_meal_plan_range_tool":
        return f"Writing {_plan_phrase(args.get('start_date'), args.get('end_date'), today)}"
    if name == "remove_future_meals_tool":
        operations = [op for op in _list(args.get("operations")) if isinstance(op, dict)]
        if len(operations) == 1 and operations[0].get("plan_date") and operations[0].get("meal_slot"):
            where = _slot_phrase(operations[0]["plan_date"], operations[0]["meal_slot"], today)
            return f"Clearing {where} from the plan"
        return "Clearing meals from the plan"
    if name == "modify_native_grocery_cart_tool":
        changes = [change for change in _list(args.get("changes")) if isinstance(change, dict)]
        if len(changes) == 1:
            change = changes[0]
            item = _text(change.get("name") or change.get("item_name"))
            action = str(change.get("action") or "").lower()
            if item and action == "add":
                return f"Adding {item} to the list"
            if item and action in {"remove", "delete"}:
                return f"Taking {item} off the list"
        return "Updating the shopping list"
    if name == "log_macros_tool":
        meal = _text(args.get("meal_name"))
        person = _text(args.get("user_name"))
        if meal and person:
            return f"Logging {meal} in {person}’s food diary"
        return f"Logging {meal} in the food diary" if meal else "Logging it in the food diary"
    if name == "clear_nutrition_day_tool":
        day = _day_phrase(args.get("diary_date"), today, possessive=False) or "today"
        return f"Getting ready to clear {day} from the food diary"
    if name == "search_products":
        query = _text(
            args.get("query") or args.get("search_query") or args.get("keyword") or args.get("q")
        )
        return f"Looking up {query} on Instamart" if query else "Searching Instamart"
    if name == "update_cart":
        items = _list(args.get("items") or args.get("cart_items") or args.get("products"))
        if items:
            return f"Putting {len(items)} item{'s' if len(items) != 1 else ''} in the Instamart basket"
        return "Updating the Instamart basket"
    if name == "configure_instamart_review_tool":
        address, payment = _text(args.get("address")), _text(args.get("payment_method"))
        if address and payment:
            return f"Choosing {address} for delivery and {payment} to pay"
        if address:
            return f"Choosing {address} for delivery"
        if payment:
            return f"Choosing {payment} to pay"
        return "Checking delivery and payment"
    # A tool this table does not know yet still gets an honest, generic line.
    logger.info("chat_step_unlabelled tool=%s", name)
    return "Looking something up" if name.startswith(("get_", "list_", "search_")) else "Working on it"


def _failed(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    if response.get("isError") is True or response.get("is_error") is True:
        return True
    return str(response.get("status") or "").lower() in {"error", "failed", "blocked"}


class ChatStepTracker:
    """Turns agent events into step events and keeps the turn's timing."""

    def __init__(self, sink: StepSink, today: date | None = None) -> None:
        self._sink = sink
        self.today = today
        self.started = time.monotonic()
        self._open: Dict[str, Dict[str, Any]] = {}
        self._count = 0
        self._busy_since: float | None = None
        self.shown_steps = 0
        self.last_handoff_ms: int | None = None
        self.tool_calls = 0
        self.tool_ms = 0
        # Tool names in call order (names only: never arguments or results),
        # so a turn's log shows which route it took.
        self.tool_names: list[str] = []

    def _ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def _emit(self, event: Dict[str, Any]) -> None:
        try:
            self._sink(event)
        except Exception:  # A closed stream must never break the agent run.
            logger.debug("Dropping a chat step event", exc_info=True)

    def observe(self, event: Any) -> None:
        content = getattr(event, "content", None)
        for part in getattr(content, "parts", None) or []:
            call = getattr(part, "function_call", None)
            if call is not None:
                self._start(call)
            result = getattr(part, "function_response", None)
            if result is not None:
                self._finish(result)

    def _start(self, call: Any) -> None:
        name = str(getattr(call, "name", "") or "")
        if name in DELEGATION_TOOLS:
            if name == "finish_task":
                self.last_handoff_ms = self._ms()
            return
        call_id = str(getattr(call, "id", "") or "") or f"call-{self._count}"
        self._count += 1
        label = step_label(name, dict(getattr(call, "args", None) or {}), self.today)
        record = {"id": f"s{self._count}", "started": time.monotonic(), "label": label}
        if not self._open:
            self._busy_since = record["started"]
        self._open[call_id] = record
        self.tool_calls += 1
        self.tool_names.append(name)
        if label is None:
            return
        self.shown_steps += 1
        self._emit({
            "type": "step", "id": record["id"], "state": "now", "label": label,
            "instamart": name in INSTAMART_TOOLS, "at_ms": self._ms(),
        })

    def _finish(self, result: Any) -> None:
        call_id = str(getattr(result, "id", "") or "")
        record = self._open.pop(call_id, None)
        if record is None:
            return
        if not self._open and self._busy_since is not None:
            # Wall time with at least one tool running, so nested and parallel
            # calls are not counted twice.
            self.tool_ms += int((time.monotonic() - self._busy_since) * 1000)
            self._busy_since = None
        if record["label"] is None:
            return
        state = "snag" if _failed(getattr(result, "response", None)) else "done"
        self._emit({"type": "step", "id": record["id"], "state": state, "at_ms": self._ms()})

    def timing(self) -> Dict[str, int]:
        """Counts and durations only, safe to log."""
        return {
            "total_ms": self._ms(),
            "tool_ms": self.tool_ms,
            "tool_calls": self.tool_calls,
            "shown_steps": self.shown_steps,
            "last_handoff_ms": self.last_handoff_ms,
            "tools": list(self.tool_names),
        }


_tracker: ContextVar[ChatStepTracker | None] = ContextVar("kitch_chat_steps", default=None)


def begin_step_stream(tracker: ChatStepTracker) -> Token:
    return _tracker.set(tracker)


def end_step_stream(token: Token) -> None:
    _tracker.reset(token)


def current_step_tracker() -> ChatStepTracker | None:
    return _tracker.get()


def observe_step_event(event: Any) -> None:
    """Feed one agent event to the live step list, if a streamed turn is running."""
    tracker = _tracker.get()
    if tracker is not None:
        tracker.observe(event)
