"""Supabase access for Kitch's durable structured state.

Every provider failure is converted to a typed PersistenceError. Empty query
results remain valid, but writes must return provider-confirmed rows.
"""

from __future__ import annotations

import logging
import json
import math
import os
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from supabase import Client, create_client

from app.household_config import (
    DEFAULT_HOUSEHOLD_SIZE,
    canonical_user_name,
    get_household_profile_id,
    get_user_id,
)
from app.persistence import (
    PersistenceConfigurationError,
    PersistenceError,
    malformed_persistence_response,
    persistence_error_from_exception,
    resolve_supabase_credentials,
)
from app.planning_calendar import (
    calendar_context,
    check_date_range,
    dates_between,
    monday_for,
    parse_iso_date,
)

logger = logging.getLogger("kitch.storage")


_BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(_BACKEND_DIR / ".env.local")
load_dotenv(_BACKEND_DIR / ".env")

DATABASE_BACKEND = str(
    os.environ.get("KITCH_DATABASE_BACKEND", "supabase") or "supabase"
).strip().lower()
if DATABASE_BACKEND == "sqlite":
    from app.sqlite_supabase import create_sqlite_client

    SUPABASE_URL = ""
    SUPABASE_KEY_TYPE = "sqlite"
    supabase = create_sqlite_client()
elif DATABASE_BACKEND == "supabase":
    SUPABASE_URL, _SUPABASE_ELEVATED_KEY, SUPABASE_KEY_TYPE = (
        resolve_supabase_credentials(os.environ)
    )
    supabase: Client = create_client(SUPABASE_URL, _SUPABASE_ELEVATED_KEY)
else:
    raise PersistenceConfigurationError(
        "KITCH_DATABASE_BACKEND must be either sqlite or supabase."
    )

REQUIRED_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "profiles": (
        "id",
        "full_name",
        "household_size",
        "timezone_name",
        "pantry_revision",
        "pantry_reviewed_at",
        "created_at",
    ),
    "nutrition_targets": (
        "profile_id", "daily_calorie_target", "protein_target_g",
        "carbs_target_g", "fat_target_g", "updated_at",
    ),
    "provider_selection_state": (
        "profile_id", "selected_provider", "updated_at",
    ),
    "meal_plans": (
        "id",
        "profile_id",
        "plan_date",
        "breakfast_name",
        "lunch_name",
        "dinner_name",
        "created_at",
        "updated_at",
    ),
    "pantry_stock": (
        "id",
        "profile_id",
        "ingredient_name",
        "amount",
        "unit",
        "updated_at",
    ),
    "recipe_grocery_plans": (
        "id",
        "profile_id",
        "scope",
        "request_text",
        "recipe_cards",
        "ingredients",
        "pantry_considerations",
        "household_size",
        "notes",
        "source",
        "updates_cart",
        "cart_item_count",
        "created_at",
        "updated_at",
    ),
    "grocery_cart_items": (
        "id",
        "profile_id",
        "recipe_grocery_plan_id",
        "ingredient_name",
        "amount",
        "unit",
        "category",
        "source",
        "checked",
        "purchase_amount",
        "purchase_unit",
        "pantry_allocation",
        "created_at",
        "updated_at",
    ),
    "macro_diary": (
        "id",
        "profile_id",
        "meal_name",
        "quantity",
        "unit",
        "meal_type",
        "calories",
        "protein_g",
        "carbs_g",
        "fat_g",
        "fiber_g",
        "consumed_at",
        "updated_at",
    ),
    "provider_checkout_drafts": (
        "id",
        "profile_id",
        "provider",
        "provider_environment",
        "capability_version",
        "selected_address_id",
        "selected_native_item_ids",
        "native_items",
        "mapped_items",
        "matched_items",
        "unavailable_items",
        "replacements",
        "changes",
        "provider_cart",
        "cart_summary",
        "checkout_context",
        "store_context",
        "payment_options",
        "selected_payment_method_id",
        "selected_payment_method",
        "payment_state",
        "order_review_acknowledged",
        "can_place_order",
        "order_blockers",
        "confirmation_token",
        "snapshot_hash",
        "checkout_attempt_id",
        "provider_order_ids",
        "order_results",
        "ambiguous_order",
        "status",
        "last_validated_at",
        "operation_id",
        "lease_expires_at",
        "expires_at",
        "created_at",
        "updated_at",
    ),
    "provider_connections": (
        "id", "profile_id", "provider", "provider_environment",
        "access_token_ciphertext", "token_type", "scope", "expires_at",
        "status", "last_error_code", "connected_at", "updated_at",
    ),
    "provider_oauth_clients": (
        "id", "provider", "provider_environment", "client_id",
        "registration", "created_at", "updated_at",
    ),
    "provider_oauth_flows": (
        "id", "profile_id", "provider", "provider_environment", "state_hash",
        "code_verifier_ciphertext", "client_id", "redirect_uri", "expires_at",
        "used_at", "created_at",
    ),
    "pending_agent_actions": (
        "id", "profile_id", "active_user", "action_type", "payload",
        "impact_summary", "status", "expires_at", "consumed_at",
        "created_at", "updated_at",
    ),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _older_than(value: Any, *, days: int) -> bool:
    """Return whether a persisted UTC timestamp is outside its retention window."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return True
    return parsed.astimezone(timezone.utc) < datetime.now(timezone.utc) - timedelta(days=days)


_DROPPED_CONNECTION_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ConnectError,
)


def _execute(operation: str, table: str, query: Callable[[], Any]) -> Any:
    try:
        response = query()
    except PersistenceError:
        raise
    except Exception as error:
        raise persistence_error_from_exception(operation, table, error) from error
    if response is None or not hasattr(response, "data"):
        raise malformed_persistence_response(operation, table)
    return response.data


def _read_rows(operation: str, table: str, query: Callable[[], Any]) -> list[dict[str, Any]]:
    data = _execute(operation, table, query)
    if not isinstance(data, list):
        raise malformed_persistence_response(operation, table)
    return data


def _confirmed_row(
    operation: str,
    table: str,
    query: Callable[[], Any],
) -> dict[str, Any]:
    rows = _read_rows(operation, table, query)
    if not rows or not isinstance(rows[0], dict):
        raise malformed_persistence_response(operation, table)
    return rows[0]


def _coerce_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {
            "1",
            "true",
            "yes",
            "y",
            "checked",
            "stocked",
        }
    return bool(value)


def _first_present(item: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if item.get(key) is not None:
            return item[key]
    return None


def _first_text(item: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        text = str(item.get(key) or "").strip()
        if text:
            return text
    return ""


def _parse_quantity(value: Any) -> float | None:
    """Parse a finite quantity such as 3, "0.5", "1/2" or "1 1/2"."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        else:
            parts = str(value).split()
            if not parts:
                return None
            number = 0.0
            for part in parts:
                numerator, _, denominator = part.partition("/")
                number += float(numerator) / float(denominator or 1)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return number if math.isfinite(number) else None


def _normalize_grocery_item(item: Dict[str, Any]) -> Dict[str, Any] | None:
    name = str(
        item.get("name")
        or item.get("ingredient_name")
        or item.get("item")
        or ""
    ).strip()
    if not name:
        return None
    purchase_amount = _first_present(item, "purchaseAmount", "purchase_amount")
    purchase_unit = _first_text(item, "purchaseUnit", "purchase_unit")
    parsed_purchase_amount = _parse_quantity(purchase_amount)
    amount = _parse_quantity(
        _first_present(
            item, "amount", "requiredAmount", "required_amount", "quantity", "qty"
        )
    ) or parsed_purchase_amount or 1
    unit = (
        _first_text(item, "unit", "requiredUnit", "required_unit")
        or purchase_unit
        or "piece"
    )
    source = str(item.get("source") or "agent").strip().lower() or "agent"
    if source not in {"agent", "manual"}:
        source = "agent"
    return {
        "id": item.get("id"),
        "name": name,
        "amount": amount,
        "unit": unit,
        "category": str(
            item.get("category") or item.get("section") or "General"
        ).strip()
        or "General",
        "source": source,
        "checked": _coerce_bool(item.get("checked", False)),
        "purchaseAmount": parsed_purchase_amount
        if parsed_purchase_amount is not None
        else amount,
        "purchaseUnit": purchase_unit or unit,
        "pantryAllocation": _coerce_json(
            item.get("pantryAllocation", item.get("pantry_allocation", {})), {}
        ),
        "recipeGroceryPlanId": (
            item.get("recipeGroceryPlanId")
            or item.get("recipe_grocery_plan_id")
        ),
    }


def _grocery_rows_to_items(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    mapped: list[dict[str, Any]] = []
    for row in rows:
        item = _normalize_grocery_item(row)
        if item:
            mapped.append(item)
    return mapped


def _grocery_item_to_row(
    item: Dict[str, Any],
    profile_id: str | None = None,
    recipe_grocery_plan_id: str | None = None,
) -> Dict[str, Any]:
    row = {
        "ingredient_name": item["name"],
        "amount": item["amount"],
        "unit": item["unit"],
        "category": item["category"],
        "source": item["source"],
        "checked": item["checked"],
        "purchase_amount": item["purchaseAmount"],
        "purchase_unit": item["purchaseUnit"],
        "pantry_allocation": item["pantryAllocation"],
    }
    if profile_id:
        row["profile_id"] = profile_id
    plan_id = (
        item.get("recipeGroceryPlanId")
        or item.get("recipe_grocery_plan_id")
        or recipe_grocery_plan_id
    )
    if plan_id:
        row["recipe_grocery_plan_id"] = plan_id
    return row


def _recipe_card_ingredients(recipe_cards: List[Dict[str, Any]]) -> List[Any]:
    ingredients: list[Any] = []
    for card in recipe_cards:
        if isinstance(card, dict):
            card_ingredients = (
                card.get("ingredients")
                or card.get("ingredientList")
                or card.get("ingredient_list")
                or []
            )
            if isinstance(card_ingredients, list):
                ingredients.extend(card_ingredients)
    return ingredients


def _recipe_ingredient_requirements(
    ingredients: List[Any],
) -> Dict[str, tuple[float, str]]:
    """Total required amount and unit per recipe ingredient name.

    Names listed with conflicting units, or without a usable amount, are left
    out so their cart rows keep the agent-supplied quantity.
    """
    totals: dict[str, tuple[float, str] | None] = {}
    for ingredient in ingredients:
        if not isinstance(ingredient, dict):
            continue
        key = _first_text(
            ingredient, "name", "ingredient_name", "item", "ingredient"
        ).casefold()
        if not key:
            continue
        amount = _parse_quantity(
            _first_present(ingredient, "amount", "quantity", "qty")
        )
        unit = _first_text(ingredient, "unit")
        previous = totals.get(key, (0.0, unit))
        if (
            previous is None
            or amount is None
            or amount <= 0
            or previous[1].casefold() != unit.casefold()
        ):
            totals[key] = None
            continue
        totals[key] = (previous[0] + amount, previous[1])
    return {key: total for key, total in totals.items() if total is not None}


def _apply_recipe_requirement(
    item: Dict[str, Any], requirements: Dict[str, tuple[float, str]]
) -> Dict[str, Any]:
    """Use the recipe ingredient as a cart row's required amount and unit.

    The planner may describe a row only by its purchase quantity or under
    alias keys; the saved recipe ingredient is the source of truth for what
    the household needs. Purchase quantities stay as the planner derived them.
    """
    requirement = requirements.get(item["name"].casefold())
    if requirement:
        amount, unit = requirement
        item["amount"] = amount
        item["unit"] = unit or item["unit"]
    return item


def _normalize_recipe_grocery_plan(
    plan: Dict[str, Any],
    cart_items: List[Dict[str, Any]] | None = None,
    update_cart: bool = False,
) -> Dict[str, Any] | None:
    if not isinstance(plan, dict):
        return None
    scope = _coerce_json(plan.get("scope") or plan.get("scope_metadata") or {}, {})
    if not isinstance(scope, dict):
        scope = {"label": str(scope)}
    raw_cards = (
        plan.get("recipeCards")
        or plan.get("recipe_cards")
        or plan.get("recipes")
        or plan.get("recipe")
        or []
    )
    if isinstance(raw_cards, dict):
        raw_cards = [raw_cards]
    if not isinstance(raw_cards, list):
        raw_cards = []
    recipe_cards = [
        card if isinstance(card, dict) else {"title": str(card).strip()}
        for card in raw_cards
        if isinstance(card, dict) or str(card).strip()
    ]
    ingredients = (
        plan.get("ingredients")
        or plan.get("ingredientList")
        or plan.get("ingredient_list")
        or _recipe_card_ingredients(recipe_cards)
    )
    if isinstance(ingredients, dict):
        ingredients = [ingredients]
    if not isinstance(ingredients, list):
        ingredients = []
    pantry_considerations = (
        plan.get("pantryConsiderations")
        or plan.get("pantry_considerations")
        or plan.get("pantryNotes")
        or plan.get("pantry_notes")
        or []
    )
    if isinstance(pantry_considerations, str):
        pantry_considerations = [pantry_considerations]
    if not isinstance(pantry_considerations, list):
        pantry_considerations = []
    try:
        household_size = int(
            plan.get("householdSize")
            or plan.get("household_size")
            or DEFAULT_HOUSEHOLD_SIZE
        )
    except (TypeError, ValueError):
        household_size = DEFAULT_HOUSEHOLD_SIZE
    source = str(plan.get("source") or "agent").strip().lower()
    if source not in {"agent", "manual"}:
        source = "agent"
    created_at = plan.get("createdAt") or plan.get("created_at") or _now_iso()
    updated_at = plan.get("updatedAt") or plan.get("updated_at") or created_at
    return {
        "id": str(plan.get("id") or uuid4()),
        "scope": scope,
        "scopeLabel": str(
            plan.get("scopeLabel")
            or plan.get("scope_label")
            or scope.get("label")
            or scope.get("type")
            or "Recipe + grocery plan"
        ),
        "request": str(
            plan.get("request")
            or plan.get("requestText")
            or plan.get("request_text")
            or ""
        ).strip(),
        "recipeCards": recipe_cards,
        "ingredients": ingredients,
        "pantryConsiderations": pantry_considerations,
        "householdSize": max(1, household_size),
        "notes": str(plan.get("notes") or plan.get("instructions") or "").strip(),
        "source": source,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "updatesCart": bool(update_cart),
        "cartItemCount": len(cart_items or []) if update_cart else 0,
    }


def _recipe_rows_to_plans(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    plans: list[dict[str, Any]] = []
    for row in rows:
        scope = _coerce_json(row.get("scope"), {})
        cards = _coerce_json(row.get("recipe_cards"), [])
        ingredients = _coerce_json(row.get("ingredients"), [])
        pantry = _coerce_json(row.get("pantry_considerations"), [])
        plan = {
            "id": str(row.get("id")),
            "scope": scope if isinstance(scope, dict) else {},
            "scopeLabel": (
                (scope or {}).get("label")
                if isinstance(scope, dict)
                else "Recipe + grocery plan"
            ),
            "request": row.get("request_text") or "",
            "recipeCards": cards if isinstance(cards, list) else [],
            "ingredients": ingredients if isinstance(ingredients, list) else [],
            "pantryConsiderations": pantry if isinstance(pantry, list) else [],
            "householdSize": row.get("household_size") or DEFAULT_HOUSEHOLD_SIZE,
            "notes": row.get("notes") or "",
            "source": row.get("source") or "agent",
            "updatesCart": bool(row.get("updates_cart", False)),
            "cartItemCount": row.get("cart_item_count", 0),
            "createdAt": row.get("created_at"),
            "updatedAt": row.get("updated_at"),
        }
        plan["recipeCount"] = len(plan["recipeCards"])
        plan["ingredientCount"] = len(plan["ingredients"])
        plans.append(plan)
    return plans


def _recipe_plan_metadata(
    plan: Dict[str, Any] | None,
) -> Dict[str, Any] | None:
    if not plan:
        return None
    return {
        "id": plan.get("id"),
        "scope": plan.get("scope") or {},
        "scopeLabel": plan.get("scopeLabel") or "Recipe + grocery plan",
        "request": plan.get("request") or "",
        "householdSize": plan.get("householdSize") or DEFAULT_HOUSEHOLD_SIZE,
        "recipeCount": len(plan.get("recipeCards") or []),
        "ingredientCount": len(plan.get("ingredients") or []),
        "updatesCart": bool(plan.get("updatesCart")),
        "cartItemCount": plan.get("cartItemCount", 0),
        "createdAt": plan.get("createdAt"),
        "updatedAt": plan.get("updatedAt"),
    }


# Profiles
def ensure_google_household(
    google_subject: str,
    email: str,
    display_name: str,
    timezone_name: str,
) -> Dict[str, Any]:
    if DATABASE_BACKEND != "supabase":
        raise PersistenceConfigurationError("Google household identity is hosted-only.")
    claim_email = os.environ.get("KITCH_LEGACY_HOUSEHOLD_OWNER_EMAIL", "").strip().casefold()
    claim_legacy = bool(claim_email and email.strip().casefold() == claim_email)
    data = _execute(
        "ensure_google_household",
        "households,household_accounts,profiles",
        lambda: supabase.rpc("ensure_google_household", {
            "p_google_subject": google_subject,
            "p_email": email,
            "p_display_name": display_name,
            "p_timezone_name": timezone_name,
            "p_claim_legacy": claim_legacy,
        }).execute(),
    )
    if not isinstance(data, dict) or not isinstance(data.get("members"), list):
        raise malformed_persistence_response(
            "ensure_google_household", "households,household_accounts,profiles"
        )
    return data


class HouseholdJoinError(ValueError):
    """A join request the person can fix: a stale link, a taken profile, or an
    account that already belongs to another household."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_JOIN_ERROR_CODES = ("invite_invalid", "already_in_household", "profile_unavailable")


def consume_ai_quota(buckets: list[str], limits: list[int], windows: list[int]) -> Dict[str, Any]:
    """Count one AI request against every bucket, or refuse with a retry delay.

    Failures raise PersistenceError without being recorded against the
    request: the caller lets the request through when the counters are
    unavailable, so a quota outage must not fail it afterwards.
    """
    try:
        data = supabase.rpc("consume_ai_quota", {
            "p_buckets": buckets, "p_limits": limits, "p_windows": windows,
        }).execute().data
    except Exception as error:
        raise PersistenceError(
            operation="consume_ai_quota", table="ai_usage_windows",
            supabase_code=str(getattr(error, "code", None) or type(error).__name__),
        ) from error
    if not isinstance(data, dict) or "allowed" not in data:
        raise PersistenceError(
            operation="consume_ai_quota", table="ai_usage_windows",
            supabase_code="invalid_persistence_response", retryable=False,
        )
    return data


def record_usage_event(row: Dict[str, Any]) -> None:
    """Store one usage-metrics row. Failures are logged, never raised or recorded."""
    try:
        supabase.table("usage_events").insert(row).execute()
    except Exception as error:  # metrics must never break a request
        logger.warning("Usage metrics write failed: %s", type(error).__name__)


def delete_usage_events(*, household_key: str | None = None, user_key: str | None = None) -> None:
    """Remove usage metrics for a deleted household or a departing member.

    Failures are logged, never raised: deletion of the account must not fail
    over metrics, and the rows expire within 90 days anyway.
    """
    column, value = ("household_key", household_key) if household_key else ("user_key", user_key)
    if not value:
        return
    try:
        supabase.table("usage_events").delete().eq(column, value).execute()
    except Exception as error:  # rows expire within 90 days regardless
        logger.warning("Usage metrics deletion failed: %s", type(error).__name__)


def get_household_account_context(google_subject: str) -> Dict[str, Any] | None:
    """Return the account's household, role, own profile and setup state."""
    data = _execute(
        "household_account_context", "households,household_accounts,profiles",
        lambda: supabase.rpc("household_account_context", {
            "p_google_subject": google_subject,
        }).execute(),
    )
    return data if isinstance(data, dict) else None


def join_household_with_invite(
    google_subject: str,
    email: str,
    display_name: str,
    invite_token_hash: str,
    profile_id: str | None,
) -> Dict[str, Any]:
    try:
        response = supabase.rpc("join_household_with_invite", {
            "p_google_subject": google_subject,
            "p_email": email,
            "p_display_name": display_name,
            "p_invite_token_hash": invite_token_hash,
            "p_profile_id": profile_id,
        }).execute()
    except Exception as error:
        message = str(getattr(error, "message", "") or error)
        for code in _JOIN_ERROR_CODES:
            if code in message:
                raise HouseholdJoinError(code) from error
        raise persistence_error_from_exception(
            "join_household_with_invite", "households,household_accounts,profiles", error,
        ) from error
    data = getattr(response, "data", None)
    if not isinstance(data, dict) or not isinstance(data.get("members"), list):
        raise malformed_persistence_response(
            "join_household_with_invite", "households,household_accounts,profiles"
        )
    return data


class OwnershipTransferError(ValueError):
    """An ownership change the person can fix: pick someone who has signed in."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def transfer_household_ownership(google_subject: str, new_owner_profile_id: str) -> Dict[str, Any]:
    """Make another signed-in member the owner; returns the caller's new context."""
    try:
        response = supabase.rpc("transfer_household_ownership", {
            "p_google_subject": google_subject,
            "p_new_owner_profile_id": new_owner_profile_id,
        }).execute()
    except Exception as error:
        message = str(getattr(error, "message", "") or error)
        for code in ("owner_required", "new_owner_needs_account", "already_owner"):
            if code in message:
                raise OwnershipTransferError(code) from error
        raise persistence_error_from_exception(
            "transfer_household_ownership", "household_accounts", error,
        ) from error
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        raise malformed_persistence_response("transfer_household_ownership", "household_accounts")
    return data


class MemberRemovalError(ValueError):
    """A member removal the owner can understand and fix."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def remove_household_member(google_subject: str, profile_id: str) -> Dict[str, Any]:
    """Owner removes another member; returns what was removed and the new context."""
    try:
        response = supabase.rpc("remove_household_member", {
            "p_google_subject": google_subject,
            "p_profile_id": profile_id,
        }).execute()
    except Exception as error:
        message = str(getattr(error, "message", "") or error)
        for code in ("owner_required", "cannot_remove_self", "member_not_found", "household_anchor"):
            if code in message:
                raise MemberRemovalError(code) from error
        raise persistence_error_from_exception(
            "remove_household_member", "household_accounts,profiles", error,
        ) from error
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        raise malformed_persistence_response("remove_household_member", "household_accounts,profiles")
    return data


def complete_household_setup(
    google_subject: str,
    owner_name: str,
    member_names: List[str],
    household_size: int,
) -> Dict[str, Any]:
    data = _execute(
        "complete_household_setup", "households,profiles",
        lambda: supabase.rpc("complete_household_setup", {
            "p_google_subject": google_subject,
            "p_owner_name": owner_name,
            "p_member_names": member_names,
            "p_household_size": household_size,
        }).execute(),
    )
    if not isinstance(data, dict):
        raise malformed_persistence_response("complete_household_setup", "households,profiles")
    return data


def set_household_invite(household_id: str, token_hash: str | None, expires_at: str | None) -> None:
    _execute(
        "set_household_invite", "households",
        lambda: supabase.table("households").update({
            "invite_token_hash": token_hash,
            "invite_expires_at": expires_at,
            "updated_at": _now_iso(),
        }).eq("id", household_id).execute(),
    )


def get_household_invite(household_id: str) -> Dict[str, Any]:
    rows = _read_rows(
        "get_household_invite", "households",
        lambda: supabase.table("households").select("invite_token_hash,invite_expires_at")
        .eq("id", household_id).limit(1).execute(),
    )
    row = rows[0] if rows else {}
    expires_at = row.get("invite_expires_at")
    active = bool(row.get("invite_token_hash")) and bool(expires_at) and (
        datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) > datetime.now(timezone.utc)
    )
    return {"active": active, "expires_at": expires_at if active else None}


def get_invite_preview(token_hash: str) -> Dict[str, Any] | None:
    """Public view of a valid invite: who owns it and which members are unclaimed."""
    rows = _read_rows(
        "get_invite_preview", "households",
        lambda: supabase.table("households").select("id,invite_expires_at")
        .eq("invite_token_hash", token_hash).gt("invite_expires_at", _now_iso())
        .limit(1).execute(),
    )
    if not rows:
        return None
    household_id = rows[0]["id"]
    profiles = _read_rows(
        "get_invite_preview", "profiles",
        lambda: supabase.table("profiles").select("id,full_name,member_order,created_at")
        .eq("household_id", household_id).execute(),
    )
    accounts = _read_rows(
        "get_invite_preview", "household_accounts",
        lambda: supabase.table("household_accounts").select("profile_id,role")
        .eq("household_id", household_id).execute(),
    )
    claimed = {str(account["profile_id"]) for account in accounts}
    owner_profile = next((str(a["profile_id"]) for a in accounts if a.get("role") == "owner"), "")
    ordered = sorted(profiles, key=lambda p: (p.get("member_order") or 0, str(p.get("created_at") or "")))
    owner_name = next((p["full_name"] for p in ordered if str(p["id"]) == owner_profile), "")
    return {
        "owner_name": owner_name,
        "expires_at": rows[0]["invite_expires_at"],
        "members": [
            {"id": str(p["id"]), "name": p["full_name"]}
            for p in ordered if str(p["id"]) not in claimed
        ],
    }


def get_legal_consent(google_subject: str) -> Dict[str, Any]:
    """Return the legal-notice version a hosted owner last accepted, if any."""
    rows = _read_rows(
        "get_legal_consent", "household_accounts",
        lambda: supabase.table("household_accounts")
        .select("terms_version,terms_accepted_at,age_confirmed_at")
        .eq("google_subject", google_subject).limit(1).execute(),
    )
    return rows[0] if rows else {}


def record_legal_consent(google_subject: str, version: str) -> Dict[str, Any]:
    """Store an owner's explicit acceptance of the notice and 18+ confirmation."""
    now = _now_iso()
    return _confirmed_row(
        "record_legal_consent", "household_accounts",
        lambda: supabase.table("household_accounts").update({
            "terms_version": version,
            "terms_accepted_at": now,
            "age_confirmed_at": now,
        }).eq("google_subject", google_subject).execute(),
    )


def delete_household_account(google_subject: str) -> bool:
    """Delete a hosted owner's account and every row of their household."""
    if DATABASE_BACKEND != "supabase":
        raise PersistenceConfigurationError("Account deletion is hosted-only.")
    data = _execute(
        "delete_household_account", "households,household_accounts",
        lambda: supabase.rpc("delete_household_account", {
            "p_google_subject": google_subject,
        }).execute(),
    )
    return bool(data)


def get_profile(user_name: str) -> Dict[str, Any]:
    profile_id = get_user_id(user_name)
    rows = _read_rows(
        "get_profile",
        "profiles",
        lambda: supabase.table("profiles")
        .select("*")
        .eq("id", profile_id)
        .limit(1)
        .execute(),
    )
    return rows[0] if rows else {}


def get_household_profile() -> Dict[str, Any]:
    rows = _read_rows(
        "get_household_profile",
        "profiles",
        lambda: supabase.table("profiles")
        .select("*")
        .eq("id", get_household_profile_id())
        .limit(1)
        .execute(),
    )
    if not rows:
        error = PersistenceError(
            operation="get_household_profile",
            table="profiles",
            supabase_code="household_profile_missing",
            retryable=False,
        )
        from app.persistence import record_persistence_failure

        record_persistence_failure(error)
        raise error
    return rows[0]


def update_household_profile(
    household_size: int,
    timezone_name: str | None = None,
) -> Dict[str, Any]:
    payload = {
        "household_size": household_size,
    }
    if timezone_name is not None:
        from zoneinfo import ZoneInfo

        ZoneInfo(timezone_name)
        payload["timezone_name"] = timezone_name
    return _confirmed_row(
        "update_household_profile",
        "profiles",
        lambda: supabase.table("profiles").update(payload)
        .eq("id", get_household_profile_id())
        .execute(),
    )


def get_household_members() -> List[Dict[str, Any]]:
    """Return factual configured household-member profiles."""
    if DATABASE_BACKEND == "sqlite":
        rows = _read_rows(
            "get_household_members", "profiles",
            lambda: supabase.table("profiles").select("id,full_name").execute(),
        )
    else:
        from app.auth import require_identity
        identity = require_identity()
        rows = _read_rows(
            "get_household_members", "profiles",
            lambda: supabase.table("profiles").select("id,full_name")
            .eq("household_id", identity.household_id).execute(),
        )
    owner_id = get_household_profile_id()
    return sorted(
        ({"id": row["id"], "name": row["full_name"]} for row in rows),
        key=lambda row: (row["id"] != owner_id, row["name"].lower()),
    )


def update_household_member(member_id: str, full_name: str) -> Dict[str, Any]:
    cleaned = str(full_name or "").strip()
    if not cleaned or len(cleaned) > 80:
        raise ValueError("Member name must contain between 1 and 80 characters.")
    if any(
        str(member["id"]) != str(member_id)
        and str(member["name"]).strip().casefold() == cleaned.casefold()
        for member in get_household_members()
    ):
        raise ValueError("Each household member needs a distinct name.")
    if DATABASE_BACKEND == "sqlite":
        row = _confirmed_row(
            "update_household_member", "profiles",
            lambda: supabase.table("profiles").update({"full_name": cleaned})
            .eq("id", member_id).execute(),
        )
        if not row:
            raise ValueError("Household member was not found.")
        return row
    from app.auth import require_identity
    identity = require_identity()
    return _confirmed_row(
        "update_household_member", "profiles",
        lambda: supabase.table("profiles").update({
            "full_name": cleaned, "updated_at": _now_iso(),
        }).eq("id", member_id).eq("household_id", identity.household_id).execute(),
    )


def get_household_bootstrap() -> Dict[str, Any]:
    """Return initialization state without requiring a local profile first."""
    if DATABASE_BACKEND == "sqlite":
        return supabase.bootstrap_status()
    members = get_household_members()
    profile = get_household_profile()
    return {
        "initialized": True,
        "owner_profile_id": profile["id"],
        "timezone": profile.get("timezone_name"),
        "members": members,
    }


def bootstrap_household(members: List[str], timezone_name: str) -> Dict[str, Any]:
    """Create one empty local household from user-entered member names."""
    if DATABASE_BACKEND != "sqlite":
        raise PersistenceConfigurationError(
            "Browser household bootstrap is available only with SQLite storage."
        )
    return supabase.bootstrap_household(members, timezone_name)


def get_nutrition_targets(user_name: str) -> Dict[str, Any]:
    rows = _read_rows(
        "get_nutrition_targets",
        "nutrition_targets",
        lambda: supabase.table("nutrition_targets").select("*")
        .eq("profile_id", get_user_id(user_name)).limit(1).execute(),
    )
    if not rows:
        raise PersistenceError(
            operation="get_nutrition_targets",
            table="nutrition_targets",
            supabase_code="nutrition_targets_missing",
            retryable=False,
        )
    return rows[0]


def update_nutrition_targets(user_name: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {
        "daily_calorie_target", "protein_target_g", "carbs_target_g", "fat_target_g",
    }
    payload = {key: int(value) for key, value in updates.items() if key in allowed}
    if not payload or any(value <= 0 for value in payload.values()):
        raise ValueError("Nutrition targets must contain positive target values")
    payload["updated_at"] = _now_iso()
    return _confirmed_row(
        "update_nutrition_targets",
        "nutrition_targets",
        lambda: supabase.table("nutrition_targets").update(payload)
        .eq("profile_id", get_user_id(user_name)).execute(),
    )


def get_selected_grocery_provider() -> str:
    rows = _read_rows(
        "get_selected_grocery_provider",
        "provider_selection_state",
        lambda: supabase.table("provider_selection_state")
        .select("selected_provider")
        .eq("profile_id", get_household_profile_id()).limit(1).execute(),
    )
    return str(rows[0].get("selected_provider") or "").strip() if rows else ""


def set_selected_grocery_provider(provider_id: str) -> Dict[str, Any]:
    selected = str(provider_id or "").strip()
    if not selected:
        raise ValueError("selected_provider is required")
    return _confirmed_row(
        "set_selected_grocery_provider",
        "provider_selection_state",
        lambda: supabase.table("provider_selection_state").upsert({
            "profile_id": get_household_profile_id(),
            "selected_provider": selected,
            "updated_at": _now_iso(),
        }, on_conflict="profile_id").execute(),
    )


# Date-specific meal plans
def get_household_timezone() -> str:
    return str(get_household_profile().get("timezone_name") or "Asia/Kolkata")


def _meal_row_to_day(row: Dict[str, Any]) -> Dict[str, Any]:
    plan_date = parse_iso_date(str(row.get("plan_date")))
    return {
        "plan_date": plan_date.isoformat(),
        "weekday": plan_date.strftime("%A"),
        "breakfast": str(row.get("breakfast_name") or "").strip(),
        "lunch": str(row.get("lunch_name") or "").strip(),
        "dinner": str(row.get("dinner_name") or "").strip(),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def get_meal_schedule(
    start_date: str | date | None = None,
    end_date: str | date | None = None,
) -> List[Dict[str, Any]]:
    query = (
        supabase.table("meal_plans")
        .select("*")
        .eq("profile_id", get_household_profile_id())
    )
    if start_date is not None:
        query = query.gte("plan_date", parse_iso_date(start_date).isoformat())
    if end_date is not None:
        query = query.lte("plan_date", parse_iso_date(end_date).isoformat())
    rows = _read_rows(
        "get_meal_schedule",
        "meal_plans",
        lambda: query.order("plan_date").execute(),
    )
    return [_meal_row_to_day(row) for row in rows]


def get_meal_plan_snapshot() -> Dict[str, Dict[str, str]]:
    return {
        row["plan_date"]: {
            "breakfast": row["breakfast"],
            "lunch": row["lunch"],
            "dinner": row["dinner"],
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }
        for row in get_meal_schedule()
    }


def delete_past_meal_plans() -> int:
    """Delete dated plans before today in the authoritative household timezone."""
    today = calendar_context(get_household_timezone())["today"].isoformat()
    deleted = _read_rows(
        "delete_past_meal_plans",
        "meal_plans",
        lambda: supabase.table("meal_plans")
        .delete()
        .eq("profile_id", get_household_profile_id())
        .lt("plan_date", today)
        .execute(),
    )
    return len(deleted)


def replace_meal_plan_range(
    start_date: str | date,
    end_date: str | date,
    meal_plan: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    start = parse_iso_date(start_date)
    end = parse_iso_date(end_date)
    today = calendar_context(get_household_timezone())["today"]
    if start < today:
        raise ValueError("Past meal-plan dates cannot be created or replaced")
    expected_dates = [item.isoformat() for item in dates_between(start, end)]
    normalized: list[dict[str, str]] = []
    for item in meal_plan:
        if not isinstance(item, dict):
            raise ValueError("Each meal-plan day must be an object")
        normalized.append(
            {
                "plan_date": parse_iso_date(str(item.get("plan_date") or "")).isoformat(),
                "breakfast": str(item.get("breakfast") or "").strip(),
                "lunch": str(item.get("lunch") or "").strip(),
                "dinner": str(item.get("dinner") or "").strip(),
            }
        )
    if sorted(item["plan_date"] for item in normalized) != expected_dates:
        raise ValueError("Meal-plan dates must exactly cover the requested range")
    if any(not item[slot] for item in normalized for slot in ("breakfast", "lunch", "dinner")):
        raise ValueError("Every planned date requires breakfast, lunch, and dinner")

    rows = _read_rows(
        "replace_meal_plan_range",
        "meal_plans",
        lambda: supabase.rpc(
            "replace_meal_plan_range",
            {
                "p_profile_id": get_household_profile_id(),
                "p_start_date": start.isoformat(),
                "p_end_date": end.isoformat(),
                "p_days": normalized,
            },
        ).execute(),
    )
    if len(rows) != len(expected_dates):
        raise malformed_persistence_response("replace_meal_plan_range", "meal_plans")
    return [_meal_row_to_day(row) for row in rows]


def apply_meal_plan_edits(edits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized: list[dict[str, str]] = []
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Each meal-plan edit must be an object")
        slot = str(edit.get("meal_slot") or "").strip().lower()
        meal_name = str(edit.get("meal_name") or "").strip()
        if slot not in {"breakfast", "lunch", "dinner"} or not meal_name:
            raise ValueError("Each edit requires plan_date, meal_slot, and meal_name")
        normalized.append(
            {
                "plan_date": parse_iso_date(str(edit.get("plan_date") or "")).isoformat(),
                "meal_slot": slot,
                "meal_name": meal_name,
            }
        )
    if not normalized:
        raise ValueError("At least one meal-plan edit is required")
    today = calendar_context(get_household_timezone())["today"]
    if any(parse_iso_date(edit["plan_date"]) < today for edit in normalized):
        raise ValueError("Past meal-plan dates cannot be modified")
    rows = _read_rows(
        "apply_meal_plan_edits",
        "meal_plans",
        lambda: supabase.rpc(
            "apply_meal_plan_edits",
            {
                "p_profile_id": get_household_profile_id(),
                "p_edits": normalized,
            },
        ).execute(),
    )
    expected_dates = {edit["plan_date"] for edit in normalized}
    if {str(row.get("plan_date")) for row in rows} != expected_dates:
        raise malformed_persistence_response("apply_meal_plan_edits", "meal_plans")
    return [_meal_row_to_day(row) for row in rows]


MAX_MEAL_REMOVAL_OPERATIONS = 31


def _check_meal_removal_operations(operations: List[Dict[str, Any]]) -> None:
    """Bound removal requests before the database expands them day by day."""
    if len(operations) > MAX_MEAL_REMOVAL_OPERATIONS:
        raise ValueError(
            f"Remove at most {MAX_MEAL_REMOVAL_OPERATIONS} meal-plan scopes at a time."
        )
    for operation in operations:
        if not isinstance(operation, dict):
            raise ValueError("Each meal-plan removal must be an object")
        start = parse_iso_date(operation.get("start_date"))
        end = parse_iso_date(operation.get("end_date") or operation.get("start_date"))
        check_date_range(start, end)


def remove_future_meal_plan_entries(operations: List[Dict[str, Any]]) -> Dict[str, Any]:
    _check_meal_removal_operations(operations)
    data = _execute(
        "remove_future_meal_plan_entries", "meal_plans",
        lambda: supabase.rpc("remove_future_meal_plan_entries", {
            "p_profile_id": get_household_profile_id(), "p_operations": operations,
        }).execute(),
    )
    if not isinstance(data, dict):
        raise malformed_persistence_response("remove_future_meal_plan_entries", "meal_plans")
    return data


def build_meal_plan_week(
    week_start: str | date | None = None,
    timezone_name: str | None = None,
) -> Dict[str, Any]:
    timezone_name = timezone_name or get_household_timezone()
    context = calendar_context(timezone_name)
    start = monday_for(context["today"]) if week_start is None else parse_iso_date(week_start)
    if start.weekday() != 0:
        raise ValueError("week_start must be a Monday")
    end = start + timedelta(days=6)
    schedule_start = min(start, context["today"])
    schedule_rows = get_meal_schedule(schedule_start, None)
    saved = {
        row["plan_date"]: row
        for row in schedule_rows
        if start <= parse_iso_date(row["plan_date"]) <= end
    }
    days = []
    for planned_date in dates_between(start, end):
        iso = planned_date.isoformat()
        row = saved.get(iso, {})
        days.append(
            {
                "plan_date": iso,
                "weekday": planned_date.strftime("%A"),
                "breakfast": row.get("breakfast", ""),
                "lunch": row.get("lunch", ""),
                "dinner": row.get("dinner", ""),
                "is_today": planned_date == context["today"],
                "is_past": planned_date < context["today"],
            }
        )

    future_rows = [
        row for row in schedule_rows
        if parse_iso_date(row["plan_date"]) >= context["today"]
    ]
    next_planned_date = future_rows[0]["plan_date"] if future_rows else None
    current_slot_index = 0 if context["now"].hour < 11 else 1 if context["now"].hour < 16 else 2
    slots = ("breakfast", "lunch", "dinner")
    next_meal = None
    for row in future_rows:
        row_date = parse_iso_date(row["plan_date"])
        first_slot = current_slot_index if row_date == context["today"] else 0
        for index in range(first_slot, len(slots)):
            slot = slots[index]
            if row.get(slot):
                next_meal = {
                    "plan_date": row["plan_date"],
                    "weekday": row["weekday"],
                    "meal_slot": slot,
                    "meal_name": row[slot],
                }
                break
        if next_meal:
            break

    return {
        "timezone": timezone_name,
        "today": context["today"].isoformat(),
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "days": days,
        "next_planned_date": next_planned_date,
        "next_meal": next_meal,
    }


# Pantry
def get_pantry_stock(user_name: str | None = None) -> List[Dict[str, Any]]:
    rows = _read_rows(
        "get_pantry_stock",
        "pantry_stock",
        lambda: supabase.table("pantry_stock")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .execute(),
    )
    return [
        {
            "id": row.get("id"),
            "name": row["ingredient_name"],
            "amount": float(row["amount"]),
            "unit": row["unit"],
            "updatedAt": row.get("updated_at"),
        }
        for row in rows
    ]


def get_pantry_state() -> Dict[str, Any]:
    profile = get_household_profile()
    return {
        "revision": int(profile.get("pantry_revision") or 0),
        "reviewedAt": profile.get("pantry_reviewed_at"),
        "items": get_pantry_stock(),
    }


def apply_pantry_inventory_change(
    *,
    expected_revision: int,
    mode: str,
    items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    data = _execute(
        "apply_pantry_inventory_change",
        "pantry_stock",
        lambda: supabase.rpc(
            "apply_pantry_inventory_change",
            {
                "p_profile_id": get_household_profile_id(),
                "p_expected_revision": int(expected_revision),
                "p_mode": mode,
                "p_items": items,
            },
        ).execute(),
    )
    if not isinstance(data, dict):
        raise malformed_persistence_response("apply_pantry_inventory_change", "pantry_stock")
    pantry_rows = _coerce_json(data.get("pantry"), [])
    data["pantry"] = [
        {
            "id": row.get("id"), "name": row.get("ingredient_name"),
            "amount": float(row.get("amount") or 0), "unit": row.get("unit") or "piece",
            "updatedAt": row.get("updated_at"),
        }
        for row in pantry_rows if isinstance(row, dict)
    ]
    return data


def apply_pantry_cart_reconciliation(
    *, expected_revision: int, cart_reconciliation: List[Dict[str, Any]],
) -> Dict[str, Any]:
    data = _execute(
        "apply_pantry_cart_reconciliation",
        "grocery_cart_items",
        lambda: supabase.rpc(
            "apply_pantry_cart_reconciliation",
            {
                "p_profile_id": get_household_profile_id(),
                "p_expected_revision": int(expected_revision),
                "p_cart_reconciliation": cart_reconciliation,
            },
        ).execute(),
    )
    if not isinstance(data, dict):
        raise malformed_persistence_response("apply_pantry_cart_reconciliation", "grocery_cart_items")
    cart_rows = _coerce_json(data.get("grocery_cart"), [])
    data["grocery_cart"] = _grocery_rows_to_items(cart_rows)
    return data


# Grocery cart
def get_grocery_cart(user_name: str | None = None) -> List[Dict[str, Any]]:
    rows = _read_rows(
        "get_grocery_cart",
        "grocery_cart_items",
        lambda: supabase.table("grocery_cart_items")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .order("category")
        .order("ingredient_name")
        .execute(),
    )
    return _grocery_rows_to_items(rows)


def apply_native_grocery_cart_changes(
    changes: List[Dict[str, Any]],
    user_name: str | None = None,
) -> List[Dict[str, Any]]:
    """Atomically apply explicit standalone native-cart changes."""
    data = _execute(
        "apply_native_grocery_cart_changes",
        "grocery_cart_items",
        lambda: supabase.rpc(
            "apply_native_grocery_cart_changes",
            {
                "p_profile_id": get_household_profile_id(),
                "p_changes": changes,
            },
        ).execute(),
    )
    if not isinstance(data, list):
        raise malformed_persistence_response(
            "apply_native_grocery_cart_changes",
            "grocery_cart_items",
        )
    return _grocery_rows_to_items(data)


def replace_planned_grocery_cart(
    items: List[Dict[str, Any]],
    user_name: str | None = None,
    recipe_grocery_plan_id: str | None = None,
) -> List[Dict[str, Any]]:
    normalized = [
        item
        for item in (
            _normalize_grocery_item({**raw, "source": "agent"}) for raw in items
        )
        if item
    ]
    cart_rows = [_grocery_item_to_row(item) for item in normalized]
    data = _execute(
        "replace_planned_grocery_cart",
        "grocery_cart_items",
        lambda: supabase.rpc(
            "replace_planned_grocery_cart",
            {
                "p_profile_id": get_household_profile_id(),
                "p_cart_items": cart_rows,
                "p_recipe_grocery_plan_id": recipe_grocery_plan_id,
            },
        ).execute(),
    )
    if not isinstance(data, list):
        raise malformed_persistence_response(
            "replace_planned_grocery_cart", "grocery_cart_items"
        )
    return _grocery_rows_to_items(data)


def add_grocery_cart_item(
    item: Dict[str, Any],
    user_name: str | None = None,
) -> Dict[str, Any]:
    normalized = _normalize_grocery_item(
        {**item, "source": item.get("source") or "manual"}
    )
    if not normalized:
        raise ValueError("A grocery item name is required.")
    row = _confirmed_row(
        "add_grocery_cart_item",
        "grocery_cart_items",
        lambda: supabase.table("grocery_cart_items")
        .insert(
            _grocery_item_to_row(normalized, get_household_profile_id())
        )
        .execute(),
    )
    return _grocery_rows_to_items([row])[0]


def update_grocery_cart_item(
    item_id: str,
    updates: Dict[str, Any],
    user_name: str | None = None,
) -> Dict[str, Any]:
    field_map = {
        "name": "ingredient_name",
        "amount": "amount",
        "unit": "unit",
        "category": "category",
        "source": "source",
        "checked": "checked",
        "purchaseAmount": "purchase_amount",
        "purchase_amount": "purchase_amount",
        "purchaseUnit": "purchase_unit",
        "purchase_unit": "purchase_unit",
        "pantryAllocation": "pantry_allocation",
    }
    allowed_updates = {
        field_map[key]: value
        for key, value in updates.items()
        if key in field_map
    }
    if not allowed_updates:
        raise ValueError("No supported grocery item fields were provided.")
    if "ingredient_name" in allowed_updates:
        allowed_updates["ingredient_name"] = str(
            allowed_updates["ingredient_name"] or ""
        ).strip()
        if not allowed_updates["ingredient_name"]:
            raise ValueError("A grocery item name is required.")
    if "amount" in allowed_updates and "purchase_amount" not in allowed_updates:
        allowed_updates["purchase_amount"] = allowed_updates["amount"]
        allowed_updates["pantry_allocation"] = {}
    if "unit" in allowed_updates and "purchase_unit" not in allowed_updates:
        allowed_updates["purchase_unit"] = allowed_updates["unit"]
    row = _confirmed_row(
        "update_grocery_cart_item",
        "grocery_cart_items",
        lambda: supabase.table("grocery_cart_items")
        .update(allowed_updates)
        .eq("profile_id", get_household_profile_id())
        .eq("id", item_id)
        .execute(),
    )
    return _grocery_rows_to_items([row])[0]


def delete_grocery_cart_item(
    item_id: str,
    user_name: str | None = None,
) -> bool:
    """Delete one native cart row; False when it was already gone.

    A repeated delete (a double click, or a retry after a slow response)
    finds nothing left, which is not a storage failure.
    """
    rows = _read_rows(
        "delete_grocery_cart_item",
        "grocery_cart_items",
        lambda: supabase.table("grocery_cart_items")
        .delete()
        .eq("profile_id", get_household_profile_id())
        .eq("id", item_id)
        .execute(),
    )
    return bool(rows)


def clear_planned_grocery_cart(user_name: str | None = None) -> bool:
    profile_id = get_household_profile_id()
    replace_planned_grocery_cart([], user_name=user_name)
    return not any(
        item.get("source") == "agent" for item in get_grocery_cart(user_name)
    )


# Durable provider checkout drafts
_PROVIDER_DRAFT_JSON_FIELDS = {
    "selected_native_item_ids",
    "native_items",
    "mapped_items",
    "matched_items",
    "unavailable_items",
    "replacements",
    "changes",
    "provider_cart",
    "cart_summary",
    "checkout_context",
    "store_context",
    "payment_options",
    "selected_payment_method",
    "payment_state",
    "order_blockers",
    "provider_order_ids",
    "order_results",
}

_PROVIDER_DRAFT_WRITABLE_FIELDS = {
    "selected_address_id",
    "capability_version",
    "selected_native_item_ids",
    "native_items",
    "mapped_items",
    "matched_items",
    "unavailable_items",
    "replacements",
    "changes",
    "provider_cart",
    "cart_summary",
    "checkout_context",
    "store_context",
    "payment_options",
    "selected_payment_method_id",
    "selected_payment_method",
    "payment_state",
    "order_review_acknowledged",
    "can_place_order",
    "order_blockers",
    "confirmation_token",
    "snapshot_hash",
    "checkout_attempt_id",
    "provider_order_ids",
    "order_results",
    "ambiguous_order",
    "status",
    "last_validated_at",
}


def _provider_draft_expiry_iso() -> str:
    hours = max(1, int(os.environ.get("KITCH_PROVIDER_DRAFT_RETENTION_HOURS", "24")))
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _normalize_provider_checkout_draft_row(row: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(row)
    for field in _PROVIDER_DRAFT_JSON_FIELDS:
        default = {} if field in {
            "cart_summary",
            "checkout_context",
            "store_context",
            "payment_state",
            "selected_payment_method",
        } else []
        normalized[field] = _coerce_json(normalized.get(field), default)
    return normalized


def get_provider_checkout_draft(
    provider: str,
    provider_environment: str,
) -> Dict[str, Any] | None:
    purge_expired_provider_checkout_drafts()
    rows = _read_rows(
        "get_provider_checkout_draft",
        "provider_checkout_drafts",
        lambda: supabase.table("provider_checkout_drafts")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .limit(1)
        .execute(),
    )
    if not rows:
        return None
    return _normalize_provider_checkout_draft_row(rows[0])


def save_provider_checkout_draft(
    draft: Dict[str, Any],
    provider: str,
    provider_environment: str,
) -> Dict[str, Any]:
    payload = {
        key: value
        for key, value in draft.items()
        if key in _PROVIDER_DRAFT_WRITABLE_FIELDS
    }
    payload.update(
        {
            "profile_id": get_household_profile_id(),
            "provider": provider,
            "provider_environment": provider_environment,
            "updated_at": _now_iso(),
            "expires_at": _provider_draft_expiry_iso(),
        }
    )
    row = _confirmed_row(
        "save_provider_checkout_draft",
        "provider_checkout_drafts",
        lambda: supabase.table("provider_checkout_drafts")
        .upsert(payload, on_conflict="profile_id,provider,provider_environment")
        .execute(),
    )
    return _normalize_provider_checkout_draft_row(row)


def purge_expired_provider_checkout_drafts() -> int:
    """Delete expired checkout material across all households."""
    data = _execute(
        "purge_expired_provider_checkout_drafts",
        "provider_checkout_drafts",
        lambda: supabase.table("provider_checkout_drafts")
        .delete()
        .lte("expires_at", _now_iso())
        .execute(),
    )
    return len(data) if isinstance(data, list) else 0


def delete_provider_checkout_draft(provider: str, provider_environment: str) -> bool:
    _confirmed_row(
        "delete_provider_checkout_draft",
        "provider_checkout_drafts",
        lambda: supabase.table("provider_checkout_drafts")
        .delete()
        .eq("profile_id", get_household_profile_id())
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .execute(),
    )
    return True


def claim_provider_checkout_operation(
    operation_id: str,
    provider: str,
    provider_environment: str,
    lease_seconds: int = 120,
) -> bool:
    data = _execute(
        "claim_provider_checkout_operation",
        "provider_checkout_drafts",
        lambda: supabase.rpc(
            "claim_provider_checkout_operation",
            {
                "p_profile_id": get_household_profile_id(),
                "p_provider": provider,
                "p_provider_environment": provider_environment,
                "p_operation_id": operation_id,
                "p_lease_seconds": lease_seconds,
            },
        ).execute(),
    )
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, bool):
        raise malformed_persistence_response(
            "claim_provider_checkout_operation", "provider_checkout_drafts"
        )
    return data


def release_provider_checkout_operation(
    operation_id: str,
    provider: str,
    provider_environment: str,
) -> bool:
    params = {
        "p_profile_id": get_household_profile_id(),
        "p_provider": provider,
        "p_provider_environment": provider_environment,
        "p_operation_id": operation_id,
    }

    def release() -> Any:
        query = lambda: supabase.rpc("release_provider_checkout_operation", params).execute()
        try:
            return query()
        except _DROPPED_CONNECTION_ERRORS as error:
            # Releasing a lease is idempotent, so a pooled connection the
            # server already closed is retried once on a fresh one instead of
            # failing the chat turn or checkout step that just finished.
            logger.warning(
                "Retrying release_provider_checkout_operation after %s",
                type(error).__name__,
            )
            return query()

    data = _execute(
        "release_provider_checkout_operation",
        "provider_checkout_drafts",
        release,
    )
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, bool):
        raise malformed_persistence_response(
            "release_provider_checkout_operation", "provider_checkout_drafts"
        )
    return data


# Household-owned provider OAuth and delegated connections
def get_provider_connection(
    provider: str,
    provider_environment: str,
) -> Dict[str, Any] | None:
    rows = _read_rows(
        "get_provider_connection",
        "provider_connections",
        lambda: supabase.table("provider_connections")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .limit(1)
        .execute(),
    )
    if not rows:
        return None
    connection = rows[0]
    retention_days = max(
        1, int(os.environ.get("KITCH_EXPIRED_PROVIDER_CONNECTION_RETENTION_DAYS", "30"))
    )
    if _older_than(connection.get("expires_at"), days=retention_days):
        delete_provider_connection(provider, provider_environment)
        return None
    return connection


def save_provider_connection(
    provider: str,
    provider_environment: str,
    connection: Dict[str, Any],
) -> Dict[str, Any]:
    payload = {
        "profile_id": get_household_profile_id(),
        "provider": provider,
        "provider_environment": provider_environment,
        "access_token_ciphertext": connection["access_token_ciphertext"],
        "token_type": connection.get("token_type") or "Bearer",
        "scope": connection.get("scope") or "",
        "expires_at": connection["expires_at"],
        "status": connection.get("status") or "connected",
        "last_error_code": connection.get("last_error_code"),
        "updated_at": _now_iso(),
    }
    return _confirmed_row(
        "save_provider_connection",
        "provider_connections",
        lambda: supabase.table("provider_connections")
        .upsert(payload, on_conflict="profile_id,provider,provider_environment")
        .execute(),
    )


def update_provider_connection_status(
    provider: str,
    provider_environment: str,
    status: str,
    last_error_code: str | None = None,
) -> Dict[str, Any]:
    return _confirmed_row(
        "update_provider_connection_status",
        "provider_connections",
        lambda: supabase.table("provider_connections")
        .update({
            "status": status,
            "last_error_code": last_error_code,
            "updated_at": _now_iso(),
        })
        .eq("profile_id", get_household_profile_id())
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .execute(),
    )


def delete_provider_connection(provider: str, provider_environment: str) -> bool:
    _confirmed_row(
        "delete_provider_connection",
        "provider_connections",
        lambda: supabase.table("provider_connections")
        .delete()
        .eq("profile_id", get_household_profile_id())
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .execute(),
    )
    return True


def get_provider_oauth_client(
    provider: str,
    provider_environment: str,
) -> Dict[str, Any] | None:
    rows = _read_rows(
        "get_provider_oauth_client",
        "provider_oauth_clients",
        lambda: supabase.table("provider_oauth_clients")
        .select("*")
        .eq("provider", provider)
        .eq("provider_environment", provider_environment)
        .limit(1)
        .execute(),
    )
    return rows[0] if rows else None


def save_provider_oauth_client(
    provider: str,
    provider_environment: str,
    client_id: str,
    registration: Dict[str, Any],
) -> Dict[str, Any]:
    return _confirmed_row(
        "save_provider_oauth_client",
        "provider_oauth_clients",
        lambda: supabase.table("provider_oauth_clients")
        .upsert(
            {
                "provider": provider,
                "provider_environment": provider_environment,
                "client_id": client_id,
                "registration": registration,
                "updated_at": _now_iso(),
            },
            on_conflict="provider,provider_environment",
        )
        .execute(),
    )


def create_provider_oauth_flow(flow: Dict[str, Any]) -> Dict[str, Any]:
    profile_id = get_household_profile_id()
    oauth_cutoff = (
        datetime.now(timezone.utc)
        - timedelta(hours=max(1, int(os.environ.get("KITCH_OAUTH_FLOW_RETENTION_HOURS", "24"))))
    ).isoformat()
    _read_rows(
        "purge_provider_oauth_flows",
        "provider_oauth_flows",
        lambda: supabase.table("provider_oauth_flows").delete()
        .eq("profile_id", profile_id)
        .lt("expires_at", oauth_cutoff)
        .execute(),
    )
    payload = {
        **flow,
        "profile_id": profile_id,
    }
    return _confirmed_row(
        "create_provider_oauth_flow",
        "provider_oauth_flows",
        lambda: supabase.table("provider_oauth_flows").insert(payload).execute(),
    )


def consume_provider_oauth_flow(state_hash: str) -> Dict[str, Any] | None:
    now = _now_iso()
    rows = _read_rows(
        "consume_provider_oauth_flow",
        "provider_oauth_flows",
        lambda: supabase.table("provider_oauth_flows")
        .update({"used_at": now})
        .eq("profile_id", get_household_profile_id())
        .eq("state_hash", state_hash)
        .is_("used_at", "null")
        .gt("expires_at", now)
        .execute(),
    )
    return rows[0] if rows else None


# Recipe and grocery artifacts
def save_recipe_grocery_plan(
    plan: Dict[str, Any],
    cart_items: List[Dict[str, Any]] | None = None,
    update_cart: bool = False,
    user_name: str | None = None,
) -> Dict[str, Any]:
    cart_items = cart_items or []
    normalized_plan = _normalize_recipe_grocery_plan(
        plan, cart_items, update_cart
    )
    if not normalized_plan:
        raise ValueError("A structured recipe grocery plan is required.")
    if get_recipe_grocery_plan(normalized_plan["id"]) is None:
        # A model-supplied id that this household does not own is saved as a
        # new plan, so it can never overwrite another household's plan.
        normalized_plan["id"] = str(uuid4())
    requirements = _recipe_ingredient_requirements(normalized_plan["ingredients"])
    normalized_cart = [
        _apply_recipe_requirement(item, requirements)
        for item in (
            _normalize_grocery_item({**raw, "source": "agent"})
            for raw in cart_items
        )
        if item
    ]
    rpc_cart_rows = [_grocery_item_to_row(item) for item in normalized_cart]
    data = _execute(
        "save_recipe_grocery_plan",
        "recipe_grocery_plans,grocery_cart_items",
        lambda: supabase.rpc(
            "save_recipe_grocery_plan_with_cart",
            {
                "p_plan_id": normalized_plan["id"],
                "p_profile_id": get_household_profile_id(),
                "p_scope": normalized_plan["scope"],
                "p_request_text": normalized_plan["request"],
                "p_recipe_cards": normalized_plan["recipeCards"],
                "p_ingredients": normalized_plan["ingredients"],
                "p_pantry_considerations": normalized_plan[
                    "pantryConsiderations"
                ],
                "p_household_size": normalized_plan["householdSize"],
                "p_notes": normalized_plan["notes"],
                "p_source": normalized_plan["source"],
                "p_updates_cart": bool(update_cart),
                "p_cart_items": rpc_cart_rows,
                "p_created_at": normalized_plan["createdAt"],
                "p_updated_at": normalized_plan["updatedAt"],
            },
        ).execute(),
    )
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        raise malformed_persistence_response(
            "save_recipe_grocery_plan",
            "recipe_grocery_plans,grocery_cart_items",
        )
    plan_row = data.get("plan")
    cart_rows = data.get("cart")
    if not isinstance(plan_row, dict) or not isinstance(cart_rows, list):
        raise malformed_persistence_response(
            "save_recipe_grocery_plan",
            "recipe_grocery_plans,grocery_cart_items",
        )
    saved_plan = _recipe_rows_to_plans([plan_row])[0]
    if update_cart:
        saved_plan["cart"] = _grocery_rows_to_items(cart_rows)
    return saved_plan


def get_recipe_grocery_plan(
    plan_id: str,
    user_name: str | None = None,
) -> Dict[str, Any] | None:
    rows = _read_rows(
        "get_recipe_grocery_plan",
        "recipe_grocery_plans",
        lambda: supabase.table("recipe_grocery_plans")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .eq("id", plan_id)
        .limit(1)
        .execute(),
    )
    plans = _recipe_rows_to_plans(rows)
    return plans[0] if plans else None


def list_recipe_grocery_plans(
    limit: int = 10,
    user_name: str | None = None,
) -> List[Dict[str, Any]]:
    try:
        safe_limit = max(1, min(int(limit or 10), 50))
    except (TypeError, ValueError):
        safe_limit = 10
    rows = _read_rows(
        "list_recipe_grocery_plans",
        "recipe_grocery_plans",
        lambda: supabase.table("recipe_grocery_plans")
        .select("*")
        .eq("profile_id", get_household_profile_id())
        .order("created_at", desc=True)
        .limit(safe_limit)
        .execute(),
    )
    return _recipe_rows_to_plans(rows)


def update_recipe_grocery_plan(
    plan_id: str, plan: Dict[str, Any], cart_items: List[Dict[str, Any]] | None = None,
    update_cart: bool = False,
) -> Dict[str, Any]:
    existing = get_recipe_grocery_plan(plan_id)
    if not existing:
        raise ValueError("Recipe+grocery plan not found")
    return save_recipe_grocery_plan(
        plan={
            **existing,
            **plan,
            "id": plan_id,
            "createdAt": existing.get("createdAt"),
            "updatedAt": _now_iso(),
        },
        cart_items=cart_items or [], update_cart=update_cart,
    )


def delete_recipe_grocery_plan(plan_id: str) -> bool:
    data = _execute(
        "delete_recipe_grocery_plan", "recipe_grocery_plans",
        lambda: supabase.rpc("delete_recipe_grocery_plan", {
            "p_profile_id": get_household_profile_id(), "p_plan_id": plan_id,
        }).execute(),
    )
    return data is True


def get_latest_recipe_grocery_plan_metadata(
    user_name: str | None = None,
) -> Dict[str, Any] | None:
    plans = list_recipe_grocery_plans(limit=1, user_name=user_name)
    return _recipe_plan_metadata(plans[0]) if plans else None


# Macro diary
NUTRITION_MEAL_TYPES = ("breakfast", "lunch", "snack", "dinner")


def _nutrition_timestamp(value: str | datetime | None = None) -> datetime:
    """Resolve an explicit consumption time or default to now in household time."""
    zone = ZoneInfo(get_household_timezone())
    if value is None or (isinstance(value, str) and not value.strip()):
        return datetime.now(zone)
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed_day = parse_iso_date(raw)
            current = datetime.now(zone)
            parsed = datetime.combine(parsed_day, current.timetz().replace(tzinfo=None), tzinfo=zone)
    return parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed.astimezone(zone)


def infer_nutrition_meal_type(
    consumed_at: str | datetime | None = None,
    explicit_meal_type: str | None = None,
) -> str:
    """Use explicit meal context when supplied; otherwise use household-local time."""
    explicit = str(explicit_meal_type or "").strip().lower()
    if explicit:
        if explicit not in NUTRITION_MEAL_TYPES:
            raise ValueError("meal_type must be breakfast, lunch, snack, or dinner")
        return explicit
    hour = _nutrition_timestamp(consumed_at).hour
    if 5 <= hour <= 10:
        return "breakfast"
    if 11 <= hour <= 15:
        return "lunch"
    if 16 <= hour <= 18:
        return "snack"
    return "dinner"


def _nutrition_day_bounds(
    day: str | date,
    timezone_name: str | None = None,
) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone_name or get_household_timezone())
    target = parse_iso_date(day)
    start = datetime.combine(target, datetime_time.min, tzinfo=zone)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def _macro_diary_entry(
    row: Dict[str, Any],
    timezone_name: str | None = None,
) -> Dict[str, Any]:
    consumed_at = str(row["consumed_at"])
    local_time = datetime.fromisoformat(consumed_at.replace("Z", "+00:00")).astimezone(
        ZoneInfo(timezone_name or get_household_timezone())
    )
    return {
        "id": row.get("id"),
        "name": row["meal_name"],
        "quantity": row.get("quantity", 1),
        "unit": row.get("unit") or "serving",
        "meal_type": row["meal_type"],
        "calories": row["calories"],
        "macros": {
            "protein": row["protein_g"],
            "carbs": row["carbs_g"],
            "fat": row["fat_g"],
            "fiber": row["fiber_g"],
        },
        "consumed_at": consumed_at,
        "date": local_time.date().isoformat(),
        "time": local_time.strftime("%H:%M"),
    }


def get_macro_diary(
    user_name: str,
    start_date: str | date | None = None,
    end_date: str | date | None = None,
    timezone_name: str | None = None,
) -> List[Dict[str, Any]]:
    resolved_timezone = timezone_name or get_household_timezone()

    def execute_query():
        query = (
            supabase.table("macro_diary").select("*")
            .eq("profile_id", get_user_id(user_name))
        )
        if start_date is not None:
            start, _ = _nutrition_day_bounds(start_date, resolved_timezone)
            query = query.gte("consumed_at", start.isoformat())
        if end_date is not None:
            _, end = _nutrition_day_bounds(end_date, resolved_timezone)
            query = query.lt("consumed_at", end.isoformat())
        return query.order("consumed_at").execute()

    rows = _read_rows(
        "get_macro_diary",
        "macro_diary",
        execute_query,
    )
    return [_macro_diary_entry(row, resolved_timezone) for row in rows]


def get_nutrition_dashboard(
    user_name: str, start_date: str | date, end_date: str | date,
) -> Dict[str, Any]:
    start = parse_iso_date(start_date)
    end = parse_iso_date(end_date)
    check_date_range(start, end)
    entries = get_macro_diary(user_name, start, end)
    entries_by_day: Dict[str, List[Dict[str, Any]]] = {
        day.isoformat(): [] for day in dates_between(start, end)
    }
    for entry in entries:
        entries_by_day.setdefault(entry["date"], []).append(entry)
    days = []
    for day in dates_between(start, end):
        day_entries = entries_by_day[day.isoformat()]
        days.append({
            "date": day.isoformat(),
            "weekday": day.strftime("%A"),
            "entries": day_entries,
            "totals": {
                "calories": sum(float(entry["calories"]) for entry in day_entries),
                "protein": sum(float(entry["macros"]["protein"]) for entry in day_entries),
                "carbs": sum(float(entry["macros"]["carbs"]) for entry in day_entries),
                "fat": sum(float(entry["macros"]["fat"]) for entry in day_entries),
                "fiber": sum(float(entry["macros"]["fiber"]) for entry in day_entries),
            },
        })
    zone = ZoneInfo(get_household_timezone())
    return {
        "timezone": str(zone),
        "today": datetime.now(zone).date().isoformat(),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days": days,
        "targets": get_nutrition_targets(user_name),
    }


def log_macros(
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
    consumed_at: str | datetime | None = None,
) -> Dict[str, Any]:
    timestamp = _nutrition_timestamp(consumed_at)
    resolved_meal_type = infer_nutrition_meal_type(timestamp, meal_type)
    return _confirmed_row(
        "log_macros",
        "macro_diary",
        lambda: supabase.table("macro_diary")
        .insert(
            {
                "profile_id": get_user_id(user_name),
                "meal_name": meal_name,
                "quantity": quantity,
                "unit": str(unit or "serving").strip() or "serving",
                "meal_type": resolved_meal_type,
                "calories": calories,
                "protein_g": protein,
                "carbs_g": carbs,
                "fat_g": fat,
                "fiber_g": fiber,
                "consumed_at": timestamp.astimezone(timezone.utc).isoformat(),
            }
        )
        .execute(),
    )


def clear_macro_diary(user_name: str) -> bool:
    profile_id = get_user_id(user_name)
    _execute(
        "clear_macro_diary",
        "macro_diary",
        lambda: supabase.table("macro_diary")
        .delete()
        .eq("profile_id", profile_id)
        .execute(),
    )
    return len(get_macro_diary(user_name)) == 0


def clear_macro_diary_day(user_name: str, day: str | date | None = None) -> int:
    timezone_name = get_household_timezone()
    target = parse_iso_date(day) if day else datetime.now(ZoneInfo(timezone_name)).date()
    start = datetime.combine(target, datetime.min.time(), tzinfo=ZoneInfo(timezone_name))
    end = start + timedelta(days=1)
    rows = _read_rows(
        "clear_macro_diary_day", "macro_diary",
        lambda: supabase.table("macro_diary").delete()
        .eq("profile_id", get_user_id(user_name))
        .gte("consumed_at", start.astimezone(timezone.utc).isoformat())
        .lt("consumed_at", end.astimezone(timezone.utc).isoformat()).execute(),
    )
    return len(rows)


def update_macro_entry(user_name: str, entry_id: int, updates: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {
        "meal_name": "meal_name", "calories": "calories",
        "protein": "protein_g", "carbs": "carbs_g", "fat": "fat_g", "fiber": "fiber_g",
        "quantity": "quantity", "unit": "unit", "meal_type": "meal_type",
    }
    payload = {column: updates[key] for key, column in allowed.items() if key in updates}
    if "consumed_at" in updates:
        payload["consumed_at"] = _nutrition_timestamp(updates["consumed_at"]).astimezone(timezone.utc).isoformat()
        if "meal_type" not in updates:
            payload["meal_type"] = infer_nutrition_meal_type(updates["consumed_at"])
    if "meal_type" in updates:
        payload["meal_type"] = infer_nutrition_meal_type(
            updates.get("consumed_at"), str(updates["meal_type"])
        )
    if not payload:
        raise ValueError("At least one nutrition field is required")
    payload["updated_at"] = _now_iso()
    return _confirmed_row(
        "update_macro_entry", "macro_diary",
        lambda: supabase.table("macro_diary").update(payload)
        .eq("profile_id", get_user_id(user_name)).eq("id", int(entry_id)).execute(),
    )


def delete_macro_entry(user_name: str, entry_id: int) -> bool:
    rows = _read_rows(
        "delete_macro_entry", "macro_diary",
        lambda: supabase.table("macro_diary").delete()
        .eq("profile_id", get_user_id(user_name)).eq("id", int(entry_id)).execute(),
    )
    return len(rows) == 1


def create_pending_agent_action(
    *, active_user: str, action_type: str, payload: Dict[str, Any], impact_summary: Dict[str, Any]
) -> Dict[str, Any]:
    return _confirmed_row(
        "create_pending_agent_action", "pending_agent_actions",
        lambda: supabase.table("pending_agent_actions").insert({
            "profile_id": get_household_profile_id(), "active_user": active_user,
            "action_type": action_type, "payload": payload,
            "impact_summary": impact_summary,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        }).execute(),
    )


def get_pending_agent_action(action_id: str) -> Dict[str, Any] | None:
    rows = _read_rows(
        "get_pending_agent_action", "pending_agent_actions",
        lambda: supabase.table("pending_agent_actions").select("*")
        .eq("profile_id", get_household_profile_id()).eq("id", action_id).limit(1).execute(),
    )
    return rows[0] if rows else None


def claim_pending_agent_action(action_id: str) -> Dict[str, Any] | None:
    data = _execute(
        "claim_pending_agent_action", "pending_agent_actions",
        lambda: supabase.rpc("claim_pending_agent_action", {
            "p_profile_id": get_household_profile_id(), "p_action_id": action_id,
        }).execute(),
    )
    if data is None:
        return None
    if not isinstance(data, dict):
        raise malformed_persistence_response(
            "claim_pending_agent_action", "pending_agent_actions"
        )
    return data


def consume_pending_agent_action(action_id: str, status: str) -> Dict[str, Any]:
    if status not in {"confirmed", "cancelled", "expired", "failed"}:
        raise ValueError("Invalid pending-action terminal status")
    expected_status = "executing" if status in {"confirmed", "failed"} else "pending"
    return _confirmed_row(
        "consume_pending_agent_action", "pending_agent_actions",
        lambda: supabase.table("pending_agent_actions").update({
            "status": status, "consumed_at": _now_iso(), "updated_at": _now_iso(),
        }).eq("profile_id", get_household_profile_id()).eq("id", action_id)
        .eq("status", expected_status).execute(),
    )


def validate_persistence_readiness() -> Dict[str, Any]:
    """Verify credential access, required schema, and household configuration."""
    for table, columns in REQUIRED_TABLE_COLUMNS.items():
        _read_rows(
            "readiness_check",
            table,
            lambda table=table, columns=columns: supabase.table(table)
            .select(",".join(columns))
            .limit(1)
            .execute(),
        )
    if DATABASE_BACKEND == "supabase":
        hosted_identity_schema = {
            "households": ("id", "timezone_name", "legacy_claimable", "created_at", "updated_at"),
            "household_accounts": (
                "google_subject", "household_id", "owner_profile_id", "email",
                "created_at", "last_seen_at",
            ),
            "profiles": ("household_id", "member_order", "updated_at"),
        }
        for table, columns in hosted_identity_schema.items():
            _read_rows(
                "readiness_check", table,
                lambda table=table, columns=columns: supabase.table(table)
                .select(",".join(columns)).limit(1).execute(),
            )
    result = {
        "status": "ready",
        "backend": DATABASE_BACKEND,
        "durable": True,
        "credential_type": SUPABASE_KEY_TYPE,
        "tables": list(REQUIRED_TABLE_COLUMNS) + (
            ["households", "household_accounts"] if DATABASE_BACKEND == "supabase" else []
        ),
    }
    if DATABASE_BACKEND == "sqlite" or __import__("app.auth", fromlist=["current_identity"]).current_identity():
        result["household_profile_id"] = get_household_profile()["id"]
    return result
