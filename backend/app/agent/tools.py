# Kitch: Core ADK 2.0 Custom Tools

import json as _json
import math
import re
from datetime import timedelta
from typing import List, Dict, Any
from google.adk.tools import ToolContext
from app.household_config import DEFAULT_ACTIVE_USER
from app.household_config import canonical_user_name
from app.planning_calendar import calendar_context, parse_iso_date
from app.storage import (
    apply_meal_plan_edits as db_apply_meal_plan_edits,
    get_household_timezone,
    get_meal_schedule as db_get_meal_schedule,
    replace_meal_plan_range as db_replace_meal_plan_range,
    get_pantry_stock as db_get_pantry_stock,
    get_pantry_state as db_get_pantry_state,
    log_macros as db_log_macros,
    get_macro_diary as db_get_macro_diary,
    get_grocery_cart as db_get_grocery_cart,
    apply_native_grocery_cart_changes as db_apply_native_grocery_cart_changes,
    clear_planned_grocery_cart as db_clear_planned_grocery_cart,
    save_recipe_grocery_plan as db_save_recipe_grocery_plan,
    get_recipe_grocery_plan as db_get_recipe_grocery_plan,
    list_recipe_grocery_plans as db_list_recipe_grocery_plans,
    update_macro_entry as db_update_macro_entry,
    delete_macro_entry as db_delete_macro_entry,
    update_nutrition_targets as db_update_nutrition_targets,
    update_household_profile as db_update_household_profile,
    get_household_profile as db_get_household_profile,
    create_pending_agent_action as db_create_pending_agent_action,
    remove_future_meal_plan_entries as db_remove_future_meal_plan_entries,
    update_recipe_grocery_plan as db_update_recipe_grocery_plan,
    delete_recipe_grocery_plan as db_delete_recipe_grocery_plan,
)
from app.providers.registry import provider_registry
from app.providers.base import ProviderOperationError
from app.agent.memory import search_household_memory_tool

# --- Safety Parsing Helper ---
def _ensure_dict(val):
  """Parse val if it's a JSON string, otherwise return as-is."""
  if isinstance(val, str):
    try:
      return _json.loads(val)
    except _json.JSONDecodeError:
      return val
  return val


def _request_user(user_name: str = "", tool_context: ToolContext = None) -> str:
  """Bind user-specific agent tools to the server-owned active-user session."""
  scoped_user = ""
  if tool_context is not None:
    state = getattr(tool_context, "state", None)
    if state is not None:
      scoped_user = str(state.get("user:profile_name", "") or "").strip()
  return canonical_user_name(scoped_user or user_name or DEFAULT_ACTIVE_USER)

def _acting_user(user_name: str = "", tool_context: ToolContext = None) -> str:
  """Who a confirmation is recorded for: the signed-in member when the tool
  runs inside a chat turn, otherwise the name the caller supplied."""
  state = getattr(tool_context, "state", None) if tool_context is not None else None
  scoped_user = str(state.get("user:profile_name", "") or "").strip() if state is not None else ""
  if scoped_user:
    return canonical_user_name(scoped_user)
  return str(user_name or "").strip() or DEFAULT_ACTIVE_USER

# --- Section 1: Standard Meal Planning & Supabase Helpers ---

def get_meal_schedule_dict(
  start_date: str,
  end_date: str,
  user_name: str = "",
) -> Dict[str, Dict[str, str]]:
  """
  Fetch the shared household schedule for an explicit inclusive ISO date range.
  """
  return {
    row["plan_date"]: {
      "weekday": row["weekday"],
      "breakfast": row["breakfast"],
      "lunch": row["lunch"],
      "dinner": row["dinner"],
    }
    for row in db_get_meal_schedule(start_date, end_date)
  }

def get_meal_schedule_tool(
  start_date: str,
  end_date: str,
) -> Dict[str, Dict[str, str]]:
  """
  Read the saved meal plan for an inclusive date range.

  Args:
      start_date: First date, ISO format YYYY-MM-DD.
      end_date: Last date, ISO format YYYY-MM-DD.

  Returns a mapping of date to weekday, breakfast, lunch and dinner. A date or
  slot that is missing has nothing planned.
  """
  return get_meal_schedule_dict(start_date, end_date)

def replace_meal_plan_range_tool(
  start_date: str,
  end_date: str,
  meal_plan: List[Dict[str, Any]],
) -> Dict[str, Any]:
  """
  Save a new meal plan for a date range, replacing whatever was planned on
  those dates. Other dates are untouched. Use update_dated_meals_tool to change
  individual meals.

  Args:
      start_date: First date of the range, ISO YYYY-MM-DD. Not in the past.
      end_date: Last date of the range, ISO YYYY-MM-DD.
      meal_plan: Exactly one object per date in the range:
          {"plan_date": "YYYY-MM-DD", "breakfast": "...", "lunch": "...", "dinner": "..."}
          where each meal is a dish name.
  """
  meal_plan = _ensure_dict(meal_plan)
  if not isinstance(meal_plan, list):
    return {"status": "error", "message": "meal_plan must be a list of dated plan objects"}
  context = calendar_context(get_household_timezone())
  if parse_iso_date(start_date) < context["today"]:
    return {"status": "error", "message": "Past meal-plan dates cannot be created or replaced."}
  saved = db_replace_meal_plan_range(start_date, end_date, meal_plan)
  return {
    "status": "success",
    "affected_dates": [row["plan_date"] for row in saved],
    "message": f"Successfully replaced {len(saved)} dated meal-plan days in durable storage."
  }

def update_dated_meals_tool(
  edits: List[Dict[str, Any]],
) -> Dict[str, Any]:
  """
  Change individual planned meals, leaving every other date and slot as it is.

  Args:
      edits: One object per meal to set:
          {"plan_date": "YYYY-MM-DD", "meal_slot": "breakfast" | "lunch" | "dinner",
           "meal_name": "..."}. Dates must not be in the past.
  """
  edits = _ensure_dict(edits)
  if not isinstance(edits, list) or not edits:
    return {"status": "error", "message": "edits must be a non-empty list"}
  context = calendar_context(get_household_timezone())
  if any(parse_iso_date(str(edit.get("plan_date") or "")) < context["today"] for edit in edits):
    return {"status": "error", "message": "Past meal-plan dates cannot be modified."}
  saved = db_apply_meal_plan_edits(edits)
  return {
    "status": "success",
    "affected_dates": [row["plan_date"] for row in saved],
    "message": f"Successfully updated {len(saved)} dated meal-plan days in durable storage."
  }


def remove_future_meals_tool(
  operations: List[Dict[str, Any]], user_name: str = "",
  tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """
  Remove planned meals from today onwards.

  Args:
      operations: One object per removal:
          {"action": "slot", "plan_date": "YYYY-MM-DD", "meal_slot": "breakfast" | "lunch" | "dinner"}
          {"action": "date", "plan_date": "YYYY-MM-DD"}
          {"action": "range", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"}
          {"action": "all"}  (every saved future plan; give no dates)
      user_name: Leave empty; the signed-in member is used.

  One slot or one date is removed immediately. Several operations, a range, or
  all returns status=confirmation_required and removes nothing until the person
  confirms in the app. Past dates are never touched.
  """
  user_name = _acting_user(user_name, tool_context)
  from app.agent_confirmation import record_confirmation
  parsed = _ensure_dict(operations)
  if not isinstance(parsed, list) or not parsed:
    return {"status": "error", "message": "operations must be a non-empty list"}

  context = calendar_context(get_household_timezone())
  today = context["today"]
  aliases = {
    "remove_slot": "slot", "delete_slot": "slot", "clear_slot": "slot", "remove_meal": "slot",
    "day": "date", "remove_date": "date", "delete_date": "date", "clear_date": "date",
    "remove_range": "range", "delete_range": "range", "clear_range": "range",
  }
  all_actions = {
    "all", "clear", "clear_all", "delete_all", "remove_all", "all_future",
    "clear_future", "clear_all_future", "clear_all_meal_plans", "remove_all_meal_plans",
  }
  normalized: List[Dict[str, Any]] = []

  for raw_operation in parsed:
    if not isinstance(raw_operation, dict):
      return {"status": "error", "message": "Each meal removal operation must be an object."}
    operation = dict(raw_operation)
    raw_action = str(operation.get("action") or "").strip().lower().replace("-", "_").replace(" ", "_")
    has_dates = any(operation.get(key) for key in ("start_date", "end_date", "plan_date", "date"))
    if raw_action in all_actions and not has_dates:
      future_days = db_get_meal_schedule(today.isoformat(), None)
      future_dates = sorted({str(day.get("plan_date") or "") for day in future_days if day.get("plan_date")})
      if not future_dates:
        return {
          "status": "success", "affected_dates": [],
          "message": "There are no saved future meal plans to remove.",
        }
      normalized.append({
        "action": "range", "start_date": future_dates[0], "end_date": future_dates[-1],
      })
      continue

    action = aliases.get(raw_action, raw_action)
    if not action:
      action = "slot" if operation.get("meal_slot") else (
        "range" if operation.get("end_date") else "date"
      )
    if action not in {"slot", "date", "range"}:
      return {
        "status": "error",
        "message": "Meal removals must target a future meal slot, date, date range, or all future plans.",
      }

    start_value = operation.get("start_date") or operation.get("plan_date") or operation.get("date")
    end_value = operation.get("end_date") or start_value
    if not start_value:
      return {"status": "error", "message": "Meal removal requires an exact future date."}
    try:
      start_date = parse_iso_date(str(start_value))
      end_date = parse_iso_date(str(end_value))
    except ValueError:
      return {"status": "error", "message": "Meal removal dates must use exact ISO calendar dates."}
    if start_date < today or end_date < today:
      return {"status": "error", "message": "Past meal plans cannot be modified."}
    if end_date < start_date:
      return {"status": "error", "message": "Meal removal end date cannot precede its start date."}

    normalized_operation: Dict[str, Any] = {
      "action": action, "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
    }
    if action == "slot":
      meal_slot = str(operation.get("meal_slot") or "").strip().lower()
      if meal_slot not in {"breakfast", "lunch", "dinner"}:
        return {"status": "error", "message": "A meal-slot removal must name breakfast, lunch, or dinner."}
      if end_date != start_date:
        return {"status": "error", "message": "A meal-slot removal can target only one exact date."}
      normalized_operation["meal_slot"] = meal_slot
    elif action == "date":
      normalized_operation["end_date"] = start_date.isoformat()
    normalized.append(normalized_operation)

  is_bulk = len(normalized) > 1 or any(op["action"] == "range" for op in normalized)
  if not is_bulk:
    return {"status": "success", **db_remove_future_meal_plan_entries(normalized)}

  if len(normalized) == 1 and normalized[0]["action"] == "range":
    impact_message = (
      f"This removes saved meals from {normalized[0]['start_date']} through "
      f"{normalized[0]['end_date']}. Past meal plans remain unchanged."
    )
  else:
    targets = ", ".join(
      f"{op.get('meal_slot') + ' on ' if op.get('meal_slot') else ''}{op['start_date']}"
      for op in normalized
    )
    impact_message = f"This removes the requested future meal-plan scopes: {targets}."
  pending = db_create_pending_agent_action(
    active_user=user_name, action_type="remove_meal_plans", payload={"operations": normalized},
    impact_summary={"title": "Remove these planned meals?", "message": impact_message},
  )
  action = {"type": "CONFIRM_DESTRUCTIVE_ACTION", "action_id": pending["id"], "impact": pending["impact_summary"]}
  record_confirmation(action)
  return {"status": "confirmation_required", **action}

# --- Section 2: Supabase Pantry Stock & Logs ---
def get_pantry_stock_tool(user_name: str = "") -> List[Dict[str, Any]]:
  """
  Query Supabase to fetch current shared household pantry stock levels.
  """
  return db_get_pantry_stock()

def get_grocery_cart_tool() -> List[Dict[str, Any]]:
  """
  Read the Kitch grocery list (the household's own shopping list, not the
  Instamart cart). Each row has an id to use as item_id when changing it.
  """
  return db_get_grocery_cart()

def modify_native_grocery_cart_tool(
  changes: List[Dict[str, Any]],
) -> Dict[str, Any]:
  """Add, change or remove items on the Kitch grocery list. All changes apply together.

  This changes only the Kitch list. It never touches the Instamart cart, writes
  no recipe, and is not for "we already have X at home" (that is a pantry fact).

  Args:
      changes: One object per change:
          {"action": "add", "name": "Milk", "amount": 2, "unit": "litre", "category": "Dairy"}
              adds to the row with the same name and unit, or creates a manual row.
          {"action": "set", "item_id": "<id from get_grocery_cart_tool>", "amount": 3, "unit": "litre"}
              sets fields on one existing row.
          {"action": "remove", "item_id": "<id from get_grocery_cart_tool>"}
              deletes one existing row.
          For set and remove, "name" may be given instead of item_id only when
          exactly one row has that name.
  """
  parsed = _ensure_dict(changes)
  if not isinstance(parsed, list) or not parsed:
    return {"status": "error", "message": "changes must be a non-empty list"}

  if not all(isinstance(change, dict) for change in parsed):
    return {"status": "error", "message": "Each native-cart change must be an object."}

  current_cart = None
  for change in parsed:
    action = str(change.get("action") or "add").strip().lower()
    if action not in {"set", "update", "remove", "delete"}:
      continue
    if change.get("item_id") is not None or change.get("id") is not None:
      continue
    if current_cart is None:
      current_cart = db_get_grocery_cart()
    requested_name = str(change.get("name") or change.get("item") or "").strip().casefold()
    requested_unit = str(change.get("unit") or "").strip().casefold()
    matches = [
      item for item in current_cart
      if str(item.get("name") or item.get("ingredient_name") or "").strip().casefold() == requested_name
      and (
        not requested_unit
        or str(item.get("unit") or "").strip().casefold() == requested_unit
      )
    ]
    if len(matches) != 1:
      return {
        "status": "error",
        "code": "native_cart_item_not_unique" if matches else "native_cart_item_not_found",
        "message": (
          "More than one native-cart row matches; use the row item_id."
          if matches
          else (
            "No direct native-cart row matches that item. If the user said the item is "
            "already stocked or available at home, reconcile the cart from pantry state "
            "instead of removing a cart row."
          )
        ),
      }
  cart = db_apply_native_grocery_cart_changes(parsed)
  return {
    "status": "success",
    "message": f"Applied {len(parsed)} standalone native-cart change(s) atomically.",
    "applied_changes": parsed,
    "grocery_cart": cart,
    "provider_cart_changed": False,
  }

def clear_planned_grocery_cart_tool() -> Dict[str, Any]:
  """
  Remove every recipe-derived row from the Kitch grocery list. Rows the
  household added by hand stay.
  """
  ok = db_clear_planned_grocery_cart()
  return {"status": "success" if ok else "error"}

def save_recipe_grocery_plan_tool(
    plan: Dict[str, Any],
    cart_items: List[Dict[str, Any]] | None = None,
    update_cart: bool = False,
) -> Dict[str, Any]:
  """
  Save a recipe (or several) so the Recipes page can show it. With
  update_cart=true, also replace the recipe-derived rows on the Kitch grocery
  list with rows for these recipes; hand-added rows stay. Both are saved
  together or not at all.

  Args:
      plan: {"scope": "...", "request": "<what the person asked>",
             "recipeCards": [{"title", "servings", "cookTime", "shortDescription",
                              "ingredients": [{"name", "quantity", "unit"}],
                              "steps": [...], "notes", "date", "mealSlot"}],
             "ingredients": [...combined across cards...],
             "pantryConsiderations": "...", "householdSize": <int>, "notes": "..."}
      cart_items: Leave empty unless update_cart is true. One row per ingredient:
            name, category, amount and unit (the full quantity the recipes
            need), purchaseAmount and purchaseUnit (what is still to buy after
            the pantry covers its share), pantryAllocation.
      update_cart: True only when the person asked for groceries, shopping or
            what to buy. False for a recipe on its own.

  Returns the saved plan_id, needed to update or delete the recipe later.
  """
  plan = _ensure_dict(plan)
  cart_items = _ensure_dict(cart_items or [])

  if not isinstance(plan, dict):
    return {"status": "error", "message": f"Expected a dict for plan, got {type(plan).__name__}"}
  if not isinstance(cart_items, list):
    return {"status": "error", "message": f"Expected a list for cart_items, got {type(cart_items).__name__}"}

  saved = db_save_recipe_grocery_plan(plan=plan, cart_items=cart_items, update_cart=bool(update_cart))
  if not saved:
    return {"status": "error", "message": "Recipe+grocery plan could not be saved."}

  return {
    "status": "success",
    "message": (
      "Saved recipe+ingredient artifact"
      + (" and updated the native household grocery cart." if update_cart else ".")
    ),
    # The model wrote this recipe a moment ago, so only identifiers go back.
    "plan_id": saved.get("id"),
    "recipe_titles": _recipe_titles(saved),
    "grocery_list_updated": bool(update_cart),
    "grocery_list_item_count": len(saved.get("cart") or []) if update_cart else None,
  }


def _recipe_titles(saved: Dict[str, Any]) -> List[str]:
  plan = saved.get("plan") if isinstance(saved.get("plan"), dict) else saved
  cards = plan.get("recipeCards") or plan.get("recipe_cards") or []
  return [str(card.get("title")) for card in cards if isinstance(card, dict) and card.get("title")]

def get_recipe_grocery_plan_tool(plan_id: str) -> Dict[str, Any]:
  """
  Read one saved recipe in full by its plan_id.
  """
  plan = db_get_recipe_grocery_plan(str(plan_id).strip())
  if not plan:
    return {"status": "not_found", "plan": None}
  return {"status": "success", "plan": plan}

def list_recipe_grocery_plans_tool(limit: int = 10) -> Dict[str, Any]:
  """
  List the most recently saved recipes, newest first, with their plan_id.
  """
  try:
    safe_limit = max(1, min(int(limit or 10), 50))
  except (TypeError, ValueError):
    safe_limit = 10
  return {"status": "success", "plans": db_list_recipe_grocery_plans(limit=safe_limit)}


def update_recipe_grocery_plan_tool(
  plan_id: str, plan: Dict[str, Any], cart_items: List[Dict[str, Any]] | None = None,
  update_cart: bool = False,
) -> Dict[str, Any]:
  """Revise a saved recipe in place.

  Args:
      plan_id: The id of the saved recipe.
      plan: The complete revised recipe, same shape as save_recipe_grocery_plan_tool.
      cart_items: Rows for the Kitch grocery list, only when update_cart is true.
      update_cart: True to also replace this recipe's rows on the Kitch grocery list.
  """
  plan = _ensure_dict(plan)
  cart_items = _ensure_dict(cart_items or [])
  if not isinstance(plan, dict) or not isinstance(cart_items, list):
    return {"status": "error", "message": "plan must be an object and cart_items a list. Nothing was saved."}
  saved = db_update_recipe_grocery_plan(str(plan_id).strip(), plan, cart_items, bool(update_cart))
  if not saved:
    return {"status": "error", "message": "That recipe could not be updated. Nothing was saved."}
  return {
    "status": "success", "plan_id": saved.get("id") or plan_id,
    "grocery_list_updated": bool(update_cart),
  }


def delete_recipe_grocery_plan_tool(plan_id: str) -> Dict[str, Any]:
  """Delete one saved recipe by plan_id, along with its rows on the Kitch grocery list."""
  return {"status": "success" if db_delete_recipe_grocery_plan(plan_id) else "not_found"}

def list_grocery_providers_tool() -> Dict[str, Any]:
  """Report which grocery apps exist and whether each is connected. Read-only."""
  return {"status": "success", "providers": provider_registry.descriptors()}


def _provider_operation_error_result(error: ProviderOperationError) -> Dict[str, Any]:
  """Return expected provider failures to the agent instead of crashing chat."""
  return {"status": "error", **error.public_detail()}


async def get_provider_cart_tool(provider: str = "") -> Dict[str, Any]:
  """
  Read the live Instamart cart (items and totals) without changing it.

  Args:
      provider: Leave empty to use the grocery app selected in the app, or
          pass "Instamart".
  """
  from app.main import grocery_checkout_service

  try:
    return await grocery_checkout_service.read_cart_from_chat(
      provider_id=str(provider or "").strip(),
    )
  except ProviderOperationError as error:
    return _provider_operation_error_result(error)


async def instamart_conversation_tool(user_request: str, address: str = "") -> Dict[str, Any]:
  """Hand one Instamart task to the Instamart specialist and return its answer.

  Use for: product search, prices and availability; coupons; order history,
  order or payment status and delivery tracking; emptying the Instamart cart;
  and changes to items that exist only in the Instamart cart. It cannot place,
  pay for or cancel an order.

  Args:
      user_request: The person's request in their own words. The specialist
          cannot see the conversation, so add any detail from earlier turns it
          needs (item, brand, quantity, which order).
      address: A saved delivery address in the person's words when they name
          one ("at Parents Jpr"). The cart moves there first, then the request
          runs at that address. Leave empty to use the address the cart is at.
  """
  from app.main import grocery_checkout_service

  request = str(user_request or "").strip()
  if not request:
    return {"status": "error", "message": "An Instamart request is required."}
  try:
    return await grocery_checkout_service.converse_with_instamart(
      request,
      address_query=str(address or "").strip(),
    )
  except ProviderOperationError as error:
    return _provider_operation_error_result(error)


async def configure_instamart_review_tool(
  address: str = "",
  payment_method: str = "",
) -> Dict[str, Any]:
  """Change the saved delivery address and/or the payment method for the
  Instamart order. A new address rebuilds the Instamart cart for that address,
  because Instamart's stock depends on the store serving it; items added
  outside the Kitch list are kept. This never pays or orders.

  Args:
      address: The person's wording for a saved address, such as "home".
      payment_method: The person's wording for a payment method, such as "UPI".
  """
  from app.main import grocery_checkout_service

  try:
    return await grocery_checkout_service.configure_instamart_review_by_query(
      address_query=str(address or "").strip(),
      payment_method_query=str(payment_method or "").strip(),
    )
  except ProviderOperationError as error:
    return _provider_operation_error_result(error)


# Wording that asks to place or pay for an order, and wording that asks to
# prepare a cart. A request is refused only when it asks for the first and
# none of the second: "place my order now" is refused, while "send my list to
# Instamart so I can order tonight" is ordinary cart preparation.
_ORDER_PLACEMENT = re.compile(
  r"\b(?:place|submit|confirm|complete|finali[sz]e)\b[^.;,!?]{0,24}\border\b"
  r"|\bcheck\s?out\b"
  r"|\bpay\b"
)
_CART_PREPARATION = re.compile(
  r"\b(?:sync|synchroni[sz]e|move|send|transfer|copy|add|remove|delete|put|update|"
  r"change|replace|swap|build|prepare|refresh|rebuild|ready)\b"
)


def is_order_placement_only(user_request: str) -> bool:
  """True when a request asks to place or pay for an order and nothing else."""
  normalized = " ".join(str(user_request or "").casefold().split())
  return bool(_ORDER_PLACEMENT.search(normalized)) and not _CART_PREPARATION.search(normalized)


async def sync_provider_cart_tool(
  user_request: str,
  provider: str = "",
  cart_item_ids: List[str] | None = None,
  address: str = "",
  native_cart_changes: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
  """
  Rebuild the Instamart cart from the Kitch grocery list. Each list item is
  matched to a real Instamart product and the Instamart cart is replaced with
  the result. Reversible; it never orders or pays. It can take a minute or two.

  Args:
      user_request: The person's request in their own words. Brand, pack and
          quantity wishes in it guide product matching.
      provider: Leave empty to use the grocery app selected in the app.
      cart_item_ids: Leave empty to sync every eligible list item, or pass the
          ids of the Kitch list rows to sync.
      address: A saved delivery address in the person's words, such as
          "Parents Jpr" or "work", when they name one. The Instamart cart is
          rebuilt at that address, keeping items added there directly. Leave
          empty to keep the address the cart is at.
      native_cart_changes: Optional edits to apply to the Kitch list first, in
          the same shape as modify_native_grocery_cart_tool changes. Use this
          when the person asks to add, remove or change an item "on Instamart",
          so the list and the Instamart cart stay the same.

  Returns matched_item_count and unavailable_items. Tell the person about every
  unavailable item.
  """
  from app.main import grocery_checkout_service

  request = str(user_request or "").strip()
  if not request:
    return {
      "status": "error",
      "message": "An explicit user request to synchronize an ordering app is required.",
    }
  if is_order_placement_only(request):
    return {
      "status": "blocked",
      "code": "ui_checkout_required",
      "provider_cart_changed": False,
      "native_cart_changed": False,
      "ui_action": None,
      "message": (
        "Kitch can prepare an ordering-app cart, but final order placement is "
        "available only from the reviewed Groceries UI. No cart was changed."
      ),
    }
  try:
    result = await grocery_checkout_service.sync_from_chat(
      provider_id=str(provider or "").strip(),
      cart_item_ids=[str(value) for value in (cart_item_ids or [])],
      user_instruction=request,
      native_cart_changes=native_cart_changes or [],
      address_query=str(address or "").strip(),
    )
  except ProviderOperationError as error:
    return {
      **_provider_operation_error_result(error),
      "native_cart_changed": False,
      "provider_cart_changed": False,
      "ui_action": None,
    }
  review = result.get("review") or {}
  provider_cart_changed = bool(review) and result.get("status") != "error"
  return {
    "status": result.get("status"),
    "provider": result.get("provider") or provider,
    "matched_item_count": len(review.get("matched_items") or []),
    "unavailable_items": review.get("unavailable_items") or [],
    "selected_address_id": review.get("selected_address_id"),
    "address_selection": result.get("address_selection"),
    "native_cart_changed": bool(result.get("native_cart_changed")),
    "provider_cart_changed": provider_cart_changed,
    "message": review.get("message") or result.get("message") or "Provider cart synchronized.",
    "order_placement": "Only from the Groceries screen, after the person reviews the cart.",
    "ui_action": (
      "UPDATE_PROVIDER_CART"
      if provider_cart_changed
      else "UPDATE_GROCERY_CART" if result.get("native_cart_changed") else None
    ),
  }

def get_pantry_state_tool() -> Dict[str, Any]:
  """Read the pantry: its rows, the revision to pass as expected_revision when
  changing it, and when it was last fully reviewed."""
  return db_get_pantry_state()


async def patch_pantry_tool(
  changes: List[Dict[str, Any]], expected_revision: int,
) -> Dict[str, Any]:
  """Change pantry rows. All changes apply together; the grocery list is not touched.

  Args:
      changes: One object per item:
          {"action": "add", "name": "Eggs", "amount": 6, "unit": "piece"}     newly bought stock
          {"action": "set", "name": "Eggs", "amount": 4, "unit": "piece"}     what is there now
          {"action": "adjust", "name": "Milk", "amount": -0.5, "unit": "litre"}  relative change
          {"action": "remove", "name": "Eggs"}                                 delete the row
          add, set and adjust always need a numeric amount.
      expected_revision: The revision from get_pantry_state_tool.
  """
  from app.pantry_service import mutate_pantry
  parsed = _ensure_dict(changes)
  if not isinstance(parsed, list) or not parsed:
    return {"status": "error", "message": "changes must be a non-empty list"}
  for change in parsed:
    if not isinstance(change, dict):
      return {"status": "error", "message": "each pantry change must be an object"}
    action = str(change.get("action") or "").strip().lower()
    if action in {"add", "set", "adjust"}:
      amount = change.get("amount")
      if amount is None or isinstance(amount, bool):
        return {
          "status": "error",
          "message": f"Pantry {action} requires the observed or requested quantity in amount. No change was saved.",
        }
      try:
        numeric_amount = float(amount)
      except (TypeError, ValueError):
        return {"status": "error", "message": f"Pantry {action} amount must be numeric. No change was saved."}
      if not math.isfinite(numeric_amount):
        return {"status": "error", "message": f"Pantry {action} amount must be finite. No change was saved."}
  result = await mutate_pantry(expected_revision=expected_revision, mode="patch", items=parsed)
  return {"status": "success", **result}


async def reconcile_native_cart_with_pantry_tool(
  expected_revision: int,
) -> Dict[str, Any]:
  """Recalculate how much of each grocery-list item still needs buying, given
  what the pantry holds now. Call only when the person asks for the list to be
  updated from the pantry.

  Args:
      expected_revision: The revision from get_pantry_state_tool.
  """
  from app.pantry_service import reconcile_native_cart_with_pantry
  result = await reconcile_native_cart_with_pantry(expected_revision=expected_revision)
  return {"status": "success", **result, "ui_action": "UPDATE_GROCERY_CART"}


async def replace_pantry_tool(
  items: List[Dict[str, Any]], expected_revision: int,
  user_name: str = "", tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """Ask the person to confirm replacing the whole pantry. Nothing changes until
  they confirm in the app.

  Args:
      items: The complete new pantry, each {"name", "amount", "unit"}. An empty
          list means an empty pantry.
      expected_revision: The revision from get_pantry_state_tool.
      user_name: Leave empty; the signed-in member is used.
  """
  from app.agent_confirmation import record_confirmation
  user_name = _acting_user(user_name, tool_context)
  parsed = _ensure_dict(items)
  if not isinstance(parsed, list):
    return {"status": "error", "message": "items must be a list"}
  pending = db_create_pending_agent_action(
    active_user=user_name, action_type="replace_pantry",
    payload={"expected_revision": expected_revision, "items": parsed},
    impact_summary={
      "title": "Replace the complete pantry?",
      "message": (
        "This will mark the pantry empty." if not parsed
        else f"This will replace every pantry row with {len(parsed)} observed item(s)."
      ),
      "item_count": len(parsed),
    },
  )
  action = {
    "type": "CONFIRM_DESTRUCTIVE_ACTION", "action_id": pending["id"],
    "impact": pending["impact_summary"],
  }
  record_confirmation(action)
  return {"status": "confirmation_required", **action}

def log_macros_tool(
    user_name: str, 
    meal_name: str, 
    calories: int, 
    protein: int, 
    carbs: int, 
    fat: int, 
    fiber: int = 0,
    quantity: float = 1,
    unit: str = "serving",
    meal_type: str = "",
    consumed_at: str = "",
    tool_context: ToolContext = None,
) -> str:
  """
  Log one thing the active user ate to their nutrition diary.

  Args:
      user_name: The active user's name. The signed-in member is always used.
      meal_name: What was eaten.
      calories, protein, carbs, fat, fiber: Estimates for the whole portion
          eaten, in kcal and grams.
      quantity, unit: How much was eaten, for display (for example 2, "roti").
      meal_type: "breakfast", "lunch", "snack" or "dinner", only when the person
          names it. Leave empty otherwise.
      consumed_at: ISO date-time of eating. Use the time the person gave, or
          the request time from the turn context.
  """
  active_user = _request_user(user_name, tool_context)
  db_log_macros(
    active_user, meal_name, calories, protein, carbs, fat, fiber,
    quantity, unit, meal_type, consumed_at or None,
  )
  return f"Successfully logged meal '{meal_name}' ({calories} kcal) to {active_user}'s journal."

def get_macro_diary_tool(
  start_date: str = "", end_date: str = "",
  user_name: str = "", tool_context: ToolContext = None,
) -> List[Dict[str, Any]]:
  """
  Read the active user's nutrition diary entries, each with its id, date, meal
  and macros.

  Args:
      start_date: First date, ISO YYYY-MM-DD. Empty means six days before end_date.
      end_date: Last date, ISO YYYY-MM-DD. Empty means today.
      user_name: Leave empty; the signed-in member is used.
  """
  today = calendar_context(get_household_timezone())["today"]
  try:
    last = parse_iso_date(end_date) if str(end_date or "").strip() else today
    first = parse_iso_date(start_date) if str(start_date or "").strip() else last - timedelta(days=6)
  except ValueError:
    return [{"status": "error", "message": "Dates must be ISO calendar dates (YYYY-MM-DD)."}]
  return db_get_macro_diary(
    _request_user(user_name, tool_context), first.isoformat(), last.isoformat(),
  )


def update_nutrition_entry_tool(
  user_name: str, entry_id: int, updates: Dict[str, Any],
  tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """Correct one diary entry.

  Args:
      user_name: The active user's name. The signed-in member is always used.
      entry_id: The entry's id from get_macro_diary_tool.
      updates: Only the fields to change, for example {"calories": 320, "meal_type": "lunch"}.
  """
  return {"status": "success", "entry": db_update_macro_entry(
    _request_user(user_name, tool_context), entry_id, _ensure_dict(updates),
  )}


def delete_nutrition_entry_tool(
  user_name: str, entry_id: int, tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """Delete one diary entry by its id from get_macro_diary_tool."""
  return {"status": "success" if db_delete_macro_entry(
    _request_user(user_name, tool_context), entry_id,
  ) else "not_found"}


def clear_nutrition_day_tool(
  user_name: str, diary_date: str = "", tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """Ask the person to confirm clearing every diary entry for one day. Nothing
  is removed until they confirm in the app.

  Args:
      user_name: The active user's name. The signed-in member is always used.
      diary_date: The day to clear, ISO YYYY-MM-DD. Empty means today.
  """
  from app.agent_confirmation import record_confirmation
  active_user = _request_user(user_name, tool_context)
  pending = db_create_pending_agent_action(
    active_user=active_user, action_type="clear_nutrition_day",
    payload={"user_name": active_user, "date": diary_date},
    impact_summary={
      "title": "Clear this nutrition day?",
      "message": f"This removes every nutrition entry for {active_user} on {diary_date or 'today'}.",
    },
  )
  action = {"type": "CONFIRM_DESTRUCTIVE_ACTION", "action_id": pending["id"], "impact": pending["impact_summary"]}
  record_confirmation(action)
  return {"status": "confirmation_required", **action}


def update_nutrition_targets_tool(
  user_name: str, daily_calorie_target: int = 0,
  protein_target_g: int = 0, carbs_target_g: int = 0, fat_target_g: int = 0,
  tool_context: ToolContext = None,
) -> Dict[str, Any]:
  """Set the active user's daily nutrition goals. Pass only the goals to change;
  a value of 0 leaves that goal as it is."""
  updates = {
    key: value for key, value in {
      "daily_calorie_target": daily_calorie_target,
      "protein_target_g": protein_target_g,
      "carbs_target_g": carbs_target_g,
      "fat_target_g": fat_target_g,
    }.items() if value
  }
  return {"status": "success", "nutrition_targets": db_update_nutrition_targets(
    _request_user(user_name, tool_context), updates,
  )}


def update_household_configuration_tool(
  household_size: int = 0, timezone_name: str = "",
) -> Dict[str, Any]:
  """Change the household's size and/or timezone. Food preferences do not belong here.

  Args:
      household_size: Number of people, or 0 to leave unchanged.
      timezone_name: IANA timezone such as "Asia/Kolkata", or empty to leave unchanged.
  """
  current = db_get_household_profile()
  profile = db_update_household_profile(
    household_size=household_size or current["household_size"],
    timezone_name=timezone_name or current.get("timezone_name"),
  )
  return {"status": "success", "profile": profile}
