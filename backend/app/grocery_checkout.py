"""Provider-neutral durable grocery checkout orchestration."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List
from uuid import uuid4

from app.checkout_drafts import (
    has_cart_review,
    draft_row_to_review,
    refresh_checkout_eligibility,
    save_initial_draft,
    save_order_outcome,
    save_revalidated_draft,
    update_draft_review_fields,
)
from app.providers.base import ProviderOperationError
from app.providers.registry import ProviderRegistry, provider_registry
from app.agent.instamart_cart_agent import InstamartCartAgentService
from app.commerce_policy import (
    CommercePermission,
    commerce_request_context,
)
from app.storage import (
    apply_native_grocery_cart_changes,
    claim_provider_checkout_operation,
    delete_provider_checkout_draft,
    get_grocery_cart,
    get_provider_checkout_draft,
    get_selected_grocery_provider,
    release_provider_checkout_operation,
    save_provider_checkout_draft,
)


CartMapper = Callable[[List[Dict[str, Any]]], Awaitable[List[Dict[str, Any]]]]
CHECKOUT_OPERATION_LEASE_SECONDS = 300
# A review read from Instamart this recently is what the person just looked at;
# re-reading it again at the moment they press Place order adds latency and
# false alarms, not safety.
def _require_household_owner(action: str) -> None:
    """The household's grocery-app account belongs to its owner.

    Members share the plan, pantry and shopping list, but only the owner sees
    the grocery app's addresses, payment options and live cart, prepares the
    app cart and places orders, from the Groceries screen or from chat.
    """
    from app.auth import current_identity

    identity = current_identity()
    if identity is not None and not identity.is_owner:
        raise ProviderOperationError(
            provider="household",
            operation="owner_required",
            code="owner_required",
            message=f"Only the household owner can {action}.",
            status_code=403,
        )


# A checkout that has been submitted to the provider stays locked until its
# outcome is known, so it can never be reopened and bought twice. Swiggy's
# guidance is that an ambiguous result is never permission to resubmit, so the
# lock never expires by itself: after IN_FLIGHT_HOLD_SECONDS the owner may
# release it explicitly, having checked their orders in the Swiggy app.
IN_FLIGHT_STATUSES = {"checkout_pending", "payment_pending", "unknown"}
IN_FLIGHT_HOLD_SECONDS = 30 * 60


def _attempt_in_flight(review: Dict[str, Any] | None) -> bool:
    return bool(review) and str(review.get("status") or "") in IN_FLIGHT_STATUSES


def _attempt_age_seconds(review: Dict[str, Any], now: datetime | None = None) -> float | None:
    raw = str(review.get("updated_at") or "")
    try:
        updated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - updated).total_seconds()


def _rupees(minor: Any) -> str:
    try:
        value = int(minor) / 100
    except (TypeError, ValueError):
        return "an unknown amount"
    return f"₹{value:,.0f}" if value == int(value) else f"₹{value:,.2f}"


def describe_material_changes(changes: List[Dict[str, Any]], provider_label: str) -> str:
    """One plain sentence a person can act on, built from the material changes."""
    parts: List[str] = []
    for change in changes or []:
        kind = change.get("type")
        if kind == "bill_changed":
            fees = [
                f"{fee['label']} {_rupees(fee['amount_minor'])} added"
                for fee in change.get("added_fees") or []
            ] + [
                f"{fee['label']} went from {_rupees(fee['previous_minor'])} to {_rupees(fee['amount_minor'])}"
                for fee in change.get("changed_fees") or []
            ]
            total = (
                f"total {_rupees(change.get('previous_total_minor'))} → {_rupees(change.get('total_minor'))}"
                if change.get("total_minor") is not None
                else "the payable total is no longer available"
            )
            parts.append("; ".join([*fees, total]))
        elif kind == "product_changed":
            name = (change.get("native_item") or {}).get("name") or "An item"
            parts.append(f"{name}: {', '.join(change.get('fields') or ['details'])} changed")
        elif kind == "extra_items_changed":
            parts.append("items added directly in Instamart changed")
        elif kind == "payment_method_changed":
            parts.append("the payment method you chose is no longer offered")
        elif kind in {"membership_changed", "provider_item_removed", "added"}:
            parts.append("the items in the cart changed")
    parts = list(dict.fromkeys(parts))
    if not parts:
        return f"{provider_label} changed the cart after you reviewed it. Check it and place the order again."
    return f"{provider_label} changed the order after you reviewed it: {'; '.join(parts)}. Check the new total and place the order again."


class GroceryCheckoutService:
    def __init__(
        self,
        *,
        registry: ProviderRegistry = provider_registry,
        cart_mapper: CartMapper | None = None,
        instamart_agent: InstamartCartAgentService | None = None,
    ) -> None:
        self.registry = registry
        self.cart_mapper = cart_mapper
        self.instamart_agent = instamart_agent or InstamartCartAgentService()

    def providers(self) -> Dict[str, Any]:
        return {"providers": self.registry.descriptors()}

    async def addresses(self, provider_id: str) -> Dict[str, Any]:
        _require_household_owner("see grocery-app addresses")
        adapter = self.registry.get(provider_id)
        return await adapter.list_addresses()

    def draft(self, provider_id: str) -> Dict[str, Any]:
        from app.auth import current_identity

        adapter = self.registry.get(provider_id)
        descriptor = adapter.descriptor()
        environment = descriptor.environment
        row = get_provider_checkout_draft(provider_id, environment)
        identity = current_identity()
        if identity is not None and not identity.is_owner:
            # Members see whether the household's order went through, never
            # the owner's addresses, payment options or app cart.
            status = str((row or {}).get("status") or "")
            return {
                "status": "success",
                "provider": provider_id,
                "draft": None,
                "order_status": (
                    {"status": status, "updated_at": (row or {}).get("updated_at")}
                    if status in {"checkout_pending", "payment_pending", "unknown", "ordered"}
                    else None
                ),
            }
        if row:
            row = refresh_checkout_eligibility(row, descriptor.label)
        review = draft_row_to_review(row)
        if not has_cart_review(row):
            review = None
        return {"status": "success", "provider": provider_id, "draft": review}

    async def read_cart_from_chat(self, provider_id: str = "") -> Dict[str, Any]:
        """Read the live provider cart without changing provider or Kitch state."""
        _require_household_owner("see the grocery-app cart")
        live = await self.live_cart(provider_id)
        canonical_provider = str(live.get("provider") or "")
        provider_cart = live.get("provider_cart") or {}
        raw_items = (
            provider_cart.get("items")
            if isinstance(provider_cart, dict)
            and isinstance(provider_cart.get("items"), list)
            else []
        )
        items = [self._readable_cart_item(item) for item in raw_items]
        summary = self._readable_cart_summary(live.get("cart_summary") or {})
        return {
            "status": "success",
            "provider": canonical_provider,
            "provider_label": live.get("provider_label"),
            "source": "live_provider_cart",
            "read_at": live.get("read_at"),
            "items": items,
            "item_count": len(items),
            "cart_summary": summary,
            "multi_store": bool(
                isinstance(provider_cart, dict)
                and provider_cart.get("multi_store")
            ),
            "message": live.get("message"),
        }

    async def live_cart(self, provider_id: str = "") -> Dict[str, Any]:
        """Fetch the provider cart exactly as it exists, without checkout logic."""
        _require_household_owner("see the grocery-app cart")
        canonical_provider = ProviderRegistry.canonical_id(provider_id)
        if not canonical_provider:
            canonical_provider = ProviderRegistry.canonical_id(
                get_selected_grocery_provider()
            )
        if canonical_provider not in ProviderRegistry.FACTORIES:
            raise ProviderOperationError(
                provider=canonical_provider or "unselected",
                operation="read_cart",
                code="provider_selection_required",
                message=(
                    "Select and connect an ordering app in Groceries before "
                    "asking about its cart."
                ),
                status_code=422,
            )

        adapter = self.registry.get(canonical_provider)
        descriptor = adapter.descriptor()
        operation_id = str(uuid4())
        with commerce_request_context(
            source="chat_provider_cart_read",
            permissions={CommercePermission.READ},
            operation_id=operation_id,
        ):
            result = await adapter.get_cart()
        self._raise_result_error(canonical_provider, "read_cart", result)
        provider_cart = result.get("provider_cart") or {}
        return {
            "status": "success",
            "provider": canonical_provider,
            "provider_label": descriptor.label,
            "source": "live_provider_cart",
            "read_at": datetime.now(timezone.utc).isoformat(),
            "provider_cart": provider_cart,
            "cart_summary": result.get("cart_summary") or {},
            "message": (
                f"Read the current {descriptor.label} cart without changing it."
            ),
        }

    @staticmethod
    def _money_value(value: Any, currency: str = "INR") -> Dict[str, Any] | None:
        if value is None:
            return None
        try:
            minor = int(value)
        except (TypeError, ValueError):
            return None
        major = minor / 100
        symbol = "₹" if currency == "INR" else f"{currency} "
        return {
            "minor": minor,
            "amount": major,
            "display": f"{symbol}{major:,.2f}",
        }

    @classmethod
    def _readable_cart_item(cls, item: Any) -> Dict[str, Any]:
        value = item if isinstance(item, dict) else {}
        return {
            "name": str(value.get("name") or "Provider product"),
            "pack": str(
                value.get("pack_size") or value.get("packSize") or ""
            ),
            "quantity": value.get("quantity"),
            "unit_price": cls._money_value(
                value.get("price_minor", value.get("price"))
            ),
            "line_total": cls._money_value(
                value.get("line_total_minor", value.get("lineTotal"))
            ),
            "store_name": value.get("store_name") or value.get("storeName"),
        }

    @classmethod
    def _readable_cart_summary(cls, summary: Dict[str, Any]) -> Dict[str, Any]:
        currency = str(summary.get("currency") or "INR")
        return {
            "currency": currency,
            "subtotal": cls._money_value(summary.get("subtotal_minor"), currency),
            "discount": cls._money_value(summary.get("discount_minor"), currency),
            "fees": [
                {
                    "label": str(fee.get("label") or "Fee"),
                    "amount": cls._money_value(fee.get("amount_minor"), currency),
                }
                for fee in summary.get("fees") or []
                if isinstance(fee, dict)
            ],
            "total": cls._money_value(summary.get("total_minor"), currency),
            "total_source": summary.get("total_source") or "unavailable",
            "notice": summary.get("total_notice") or "",
        }

    async def sync(
        self,
        provider_id: str,
        payload: Dict[str, Any],
        *,
        authority_source: str = "ui_sync",
    ) -> Dict[str, Any]:
        _require_household_owner("prepare a grocery-app cart")
        adapter = self.registry.get(provider_id)
        descriptor = adapter.descriptor()
        operation_id = str(uuid4())
        self._claim(provider_id, descriptor.environment, operation_id)
        native_cart_changed = False
        try:
            self._refuse_if_in_flight(provider_id, descriptor.environment, "sync_cart")
            native_cart_changes = payload.get("native_cart_changes") or []
            if native_cart_changes:
                apply_native_grocery_cart_changes(native_cart_changes)
                native_cart_changed = True
            selected_ids = {str(value) for value in payload.get("cart_item_ids", [])}
            selected_address_id = str(payload.get("selected_address_id") or "").strip()
            if not selected_address_id:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="sync_cart",
                    code="provider_address_required",
                    message=f"Select a {descriptor.label} delivery address before synchronizing the cart.",
                    status_code=422,
                )
            cart_items = get_grocery_cart()
            export_items = [
                {
                    **item,
                    "requiredAmount": float(item.get("amount") or 0),
                    "requiredUnit": item.get("unit") or "piece",
                    "amount": float(item.get("purchaseAmount") or 0),
                    "unit": item.get("purchaseUnit") or item.get("unit") or "piece",
                }
                for item in cart_items
                if float(item.get("purchaseAmount") or 0) > 0
                and (not selected_ids or str(item.get("id")) in selected_ids)
            ]
            previous_row = get_provider_checkout_draft(provider_id, descriptor.environment)
            previous_review = draft_row_to_review(previous_row) if has_cart_review(previous_row) else None
            if payload.get("list_items") == "none":
                # Move or keep the app's cart without sending list items, for
                # example when only the address changes for a chat-built cart.
                export_items = []
            if not export_items and not (provider_id == "swiggy_instamart" and previous_review):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="sync_cart",
                    code="native_cart_empty",
                    message="Select at least one eligible native-cart item.",
                    status_code=422,
                )
            if provider_id == "swiggy_instamart":
                outcome = await self.instamart_agent.synchronize(
                    adapter=adapter,
                    native_items=export_items,
                    selected_address_id=selected_address_id,
                    source=authority_source,
                    user_instruction=str(payload.get("user_instruction") or ""),
                    previous_review=previous_review,
                    operation_id=operation_id,
                )
                result = adapter.confirmed_agent_result(
                    export_items,
                    selected_address_id,
                    outcome.capture,
                )
                result = await adapter.enrich_agent_result_with_payment(result)
                mapped_items = export_items
            else:
                mapped_items = (
                    await self.cart_mapper(export_items)
                    if self.cart_mapper
                    else export_items
                )
                result = await adapter.sync_cart(
                    mapped_items,
                    selected_address_id=selected_address_id,
                )
            self._raise_result_error(provider_id, "sync_cart", result)
            review = save_initial_draft(
                export_items,
                mapped_items,
                result,
                selected_address_id,
                provider_id,
                descriptor.environment,
                descriptor.label,
            )
            return {
                "status": result.get("status", "blocked"),
                "provider": provider_id,
                "native_cart_changed": native_cart_changed,
                "review": review,
            }
        except ProviderOperationError as error:
            if authority_source == "chat_sync" and native_cart_changed:
                return {
                    "status": "partial",
                    "provider": provider_id,
                    "native_cart_changed": True,
                    "provider_cart_changed": False,
                    "review": None,
                    "message": (
                        f"The native Kitch cart was updated, but the {descriptor.label} "
                        f"cart was not synchronized: {error.message}"
                    ),
                }
            raise
        finally:
            release_provider_checkout_operation(
                operation_id,
                provider_id,
                descriptor.environment,
            )

    def update_draft(
        self,
        provider_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        _require_household_owner("change the grocery order")
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        # Review edits take the same lease as sync and ordering, so they cannot
        # land between an order's final checks and its submission.
        operation_id = str(uuid4())
        self._claim(provider_id, environment, operation_id)
        try:
            return self._update_draft_locked(provider_id, environment, payload)
        finally:
            release_provider_checkout_operation(operation_id, provider_id, environment)

    def _update_draft_locked(
        self,
        provider_id: str,
        environment: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        row = get_provider_checkout_draft(provider_id, environment)
        if not has_cart_review(row):
            raise ProviderOperationError(
                provider=provider_id,
                operation="update_checkout",
                code="checkout_draft_missing",
                message="No provider checkout draft exists.",
                status_code=404,
            )
        self._refuse_if_in_flight(provider_id, environment, "update_checkout", row)
        if payload.get("order_review_acknowledged") and (
            payload.get("seen_snapshot_hash") != row.get("snapshot_hash")
        ):
            # The person may only approve the exact review they were shown. If
            # another member replaced the cart or the address meanwhile, send
            # the new review back for them to look at first.
            raise ProviderOperationError(
                provider=provider_id,
                operation="update_checkout",
                code="checkout_snapshot_changed",
                message="The order changed since you opened it. Review the updated cart before placing it.",
                status_code=409,
                draft=draft_row_to_review(row),
            )
        allowed: Dict[str, Any] = {}
        if "selected_payment_method_id" in payload:
            selected_id = payload.get("selected_payment_method_id")
            options = list(row.get("payment_options") or [])
            selected = next(
                (option for option in options if str(option.get("id")) == str(selected_id)),
                None,
            ) if selected_id else None
            if selected_id and not selected:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="update_checkout",
                    code="payment_method_invalid",
                    message="Select a payment method returned by the current provider cart.",
                    status_code=422,
                )
            allowed["selected_payment_method_id"] = str(selected_id) if selected_id else None
            allowed["selected_payment_method"] = selected
        if "order_review_acknowledged" in payload:
            allowed["order_review_acknowledged"] = bool(payload["order_review_acknowledged"])
        if not allowed:
            raise ProviderOperationError(
                provider=provider_id,
                operation="update_checkout",
                code="checkout_update_empty",
                message="No supported checkout fields were provided.",
                status_code=422,
            )
        return {
            "status": "success",
            "provider": provider_id,
            "draft": update_draft_review_fields(row, allowed),
        }

    async def revalidate(self, provider_id: str) -> Dict[str, Any]:
        _require_household_owner("refresh the grocery order")
        adapter = self.registry.get(provider_id)
        descriptor = adapter.descriptor()
        operation_id = str(uuid4())
        self._claim(provider_id, descriptor.environment, operation_id)
        try:
            row = get_provider_checkout_draft(provider_id, descriptor.environment)
            if not has_cart_review(row):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="revalidate_cart",
                    code="checkout_draft_missing",
                    message="No provider checkout draft exists.",
                    status_code=404,
                )
            self._refuse_if_in_flight(provider_id, descriptor.environment, "revalidate_cart", row)
            current_review = draft_row_to_review(row) or {}
            result = await self._revalidate_provider(
                provider_id,
                adapter,
                current_review,
                operation_id=operation_id,
                source="ui_revalidation",
            )
            self._raise_result_error(provider_id, "revalidate_cart", result)
            review, changed = save_revalidated_draft(row, result)
            return {
                "status": result.get("status", "blocked"),
                "provider": provider_id,
                "changed": changed,
                "changes": result.get("changes") or [],
                "draft": review,
            }
        finally:
            release_provider_checkout_operation(
                operation_id,
                provider_id,
                descriptor.environment,
            )

    async def place_order(
        self,
        provider_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        _require_household_owner("place grocery orders")
        adapter = self.registry.get(provider_id)
        descriptor = adapter.descriptor()
        operation_id = str(uuid4())
        self._claim(provider_id, descriptor.environment, operation_id)
        try:
            row = get_provider_checkout_draft(provider_id, descriptor.environment)
            review = draft_row_to_review(row)
            if not row or not review or payload.get("review_id") != review.get("review_id"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="checkout_draft_missing",
                    message="The provider checkout draft was not found.",
                    status_code=404,
                )
            if review.get("status") in {"checkout_pending", "payment_pending", "unknown", "ordered"}:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="checkout_already_started",
                    message="This checkout has already started and cannot be submitted again.",
                    status_code=409,
                    draft=review,
                )
            if not review.get("can_place_order") or review.get("order_blockers"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="checkout_blocked",
                    message="The reviewed provider cart is not eligible for ordering.",
                    status_code=403,
                )
            if payload.get("confirmation_token") != review.get("confirmation_token"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="approval_token_invalid",
                    message="Final approval is missing or expired.",
                    status_code=403,
                )
            if payload.get("approved_snapshot_hash") != review.get("snapshot_hash"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="checkout_snapshot_changed",
                    message="The provider review changed after approval.",
                    status_code=409,
                )
            if not payload.get("order_review_acknowledged") or not review.get("order_review_acknowledged"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="checkout_acknowledgement_required",
                    message="Explicit final order acknowledgement is required.",
                    status_code=403,
                )
            if not review.get("selected_payment_method_id"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="payment_method_required",
                    message="Select a provider-returned payment method before ordering.",
                    status_code=422,
                )
            # Always re-read the live provider cart inside the lease, right
            # before submitting. A captured agent read, a recent refresh or a
            # concurrent chat edit is never trusted for the purchase itself.
            validation = await self._revalidate_provider(
                provider_id,
                adapter,
                review,
                operation_id=operation_id,
                source="ui_order_preflight",
            )
            self._raise_result_error(provider_id, "place_order_revalidation", validation)
            refreshed, changed = save_revalidated_draft(row, validation)
            # Only material changes (items, quantities, extra lines, a higher or
            # missing total, a different payment method) need the person's eyes
            # again; cosmetic drift does not.
            if changed or not refreshed.get("can_place_order"):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="place_order",
                    code="provider_cart_changed",
                    message=describe_material_changes(
                        refreshed.get("changes") or [],
                        descriptor.label,
                    ),
                    status_code=409,
                    draft=refreshed,
                )

            checkout_attempt_id = str(uuid4())
            pending_row = save_provider_checkout_draft(
                {
                    "status": "checkout_pending",
                    "checkout_attempt_id": checkout_attempt_id,
                    "ambiguous_order": False,
                },
                provider_id,
                descriptor.environment,
            )
            with commerce_request_context(
                source="ui_place_order",
                permissions={CommercePermission.READ, CommercePermission.CHECKOUT},
                operation_id=operation_id,
            ):
                outcome = await adapter.place_order(
                    draft_row_to_review(pending_row) or refreshed
                )
            outcome["checkout_attempt_id"] = checkout_attempt_id
            final_review = save_order_outcome(pending_row, outcome)
            return {
                "status": outcome.get("status", "error"),
                "provider": provider_id,
                "result": outcome,
                "review": final_review,
            }
        finally:
            release_provider_checkout_operation(
                operation_id,
                provider_id,
                descriptor.environment,
            )

    def release_unresolved_attempt(
        self,
        provider_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Let the owner start over after checking an unresolved order in Swiggy.

        Kitch never resubmits an order whose outcome it could not confirm. Only
        an explicit owner action, after the hold, clears it. The unconfirmed
        attempt is then deleted, like any order that did not go through; the
        owner prepares a fresh cart.
        """
        _require_household_owner("start a new grocery order")
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        if payload.get("checked_in_provider_app") is not True:
            raise ProviderOperationError(
                provider=provider_id,
                operation="release_attempt",
                code="provider_check_required",
                message="Check this order in the Swiggy app first, then confirm.",
                status_code=422,
            )
        operation_id = str(uuid4())
        self._claim(provider_id, environment, operation_id)
        try:
            row = get_provider_checkout_draft(provider_id, environment)
            if not _attempt_in_flight(row):
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="release_attempt",
                    code="no_unresolved_attempt",
                    message="There is no unresolved order to clear.",
                    status_code=409,
                )
            age = _attempt_age_seconds(row)
            if age is not None and age < IN_FLIGHT_HOLD_SECONDS:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="release_attempt",
                    code="attempt_still_settling",
                    message="This order may still be going through. Check it again in a few minutes.",
                    status_code=409,
                    draft=draft_row_to_review(row),
                )
            delete_provider_checkout_draft(provider_id, environment)
            return {
                "status": "success",
                "provider": provider_id,
                "draft": None,
            }
        finally:
            release_provider_checkout_operation(operation_id, provider_id, environment)

    async def payment_status(self, provider_id: str) -> Dict[str, Any]:
        _require_household_owner("check grocery payments")
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        row = get_provider_checkout_draft(provider_id, environment)
        if not row:
            raise ProviderOperationError(
                provider=provider_id,
                operation="payment_status",
                code="checkout_draft_missing",
                message="No provider checkout draft exists.",
                status_code=404,
            )
        operation_id = str(uuid4())
        with commerce_request_context(
            source="ui_place_order",
            permissions={CommercePermission.READ, CommercePermission.CHECKOUT},
            operation_id=operation_id,
        ):
            outcome = await adapter.payment_status(draft_row_to_review(row) or {})
        self._raise_result_error(provider_id, "payment_status", outcome)
        return {
            "status": outcome.get("status", "success"),
            "provider": provider_id,
            "review": save_order_outcome(row, outcome),
        }

    async def resolve_address_query(self, adapter: Any, provider_id: str, query: str) -> str:
        """Match the person's words to one saved address of the connected account.

        Swiggy names an address by its tag ("Parents Jpr"), its category
        ("Home") and its address line. An exact tag or category wins; otherwise
        the words must appear in exactly one address. Several matches are
        returned by name so Kitch can ask which one was meant.
        """
        needle = " ".join(str(query or "").casefold().split())
        if not needle:
            return ""
        addresses = [
            value for value in (await adapter.list_addresses()).get("addresses") or []
            if isinstance(value, dict) and value.get("id")
        ]

        def norm(value: Any) -> str:
            return " ".join(str(value or "").casefold().split())

        def name(value: Dict[str, Any]) -> str:
            category = value.get("category")
            return f"{value.get('label')} ({category})" if category else str(value.get("label"))

        tiers = [
            [a for a in addresses if needle in {norm(a.get("label")), norm(a.get("id"))}],
            [a for a in addresses if needle == norm(a.get("category"))],
            [a for a in addresses if needle in norm(a.get("label"))],
            [a for a in addresses if needle in norm(a.get("address"))],
        ]
        for matches in tiers:
            if len(matches) == 1:
                return str(matches[0]["id"])
            if len(matches) > 1:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="resolve_address",
                    code="provider_address_ambiguous",
                    message=(
                        "Several saved addresses match that: "
                        + ", ".join(name(a) for a in matches[:6])
                        + ". Which one should Kitch use?"
                    ),
                    status_code=422,
                )
        raise ProviderOperationError(
            provider=provider_id,
            operation="resolve_address",
            code="provider_address_not_found",
            message=(
                "No saved address matches that. Saved addresses: "
                + ", ".join(name(a) for a in addresses[:10])
                + "."
            ),
            status_code=422,
        )

    async def configure_instamart_review_from_chat(
        self,
        *,
        selected_address_id: str = "",
        selected_payment_method_id: str = "",
    ) -> Dict[str, Any]:
        """Persist safe review choices while keeping final approval in the UI."""
        _require_household_owner("change the grocery order")
        provider_id = "swiggy_instamart"
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        row = get_provider_checkout_draft(provider_id, environment)
        if not has_cart_review(row):
            raise ProviderOperationError(
                provider=provider_id,
                operation="configure_review",
                code="checkout_draft_missing",
                message="Prepare an Instamart cart before changing its address or payment method.",
                status_code=404,
            )

        review = draft_row_to_review(row) or {}
        if selected_address_id:
            addresses = await adapter.list_addresses()
            valid_ids = {
                str(value.get("id"))
                for value in addresses.get("addresses") or []
                if isinstance(value, dict) and value.get("id")
            }
            if selected_address_id not in valid_ids:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="configure_review",
                    code="provider_address_invalid",
                    message="Select an address returned by the current Swiggy account.",
                    status_code=422,
                )
            result = await self.sync(
                provider_id,
                self._move_payload(review, selected_address_id),
                authority_source="chat_sync",
            )
            review = result.get("review") or {}

        if selected_payment_method_id:
            updated = self.update_draft(
                provider_id,
                {"selected_payment_method_id": selected_payment_method_id},
            )
            review = updated.get("draft") or review

        if not selected_address_id and not selected_payment_method_id:
            raise ProviderOperationError(
                provider=provider_id,
                operation="configure_review",
                code="checkout_update_empty",
                message="Choose an address or payment method to update.",
                status_code=422,
            )
        return {
            "status": "success",
            "provider": provider_id,
            "selected_address_id": review.get("selected_address_id"),
            "selected_payment_method_id": review.get("selected_payment_method_id"),
            "order_review_acknowledged": False,
            "message": (
                "The delivery address changed and the Instamart cart was rebuilt for it, keeping items "
                "added outside the Kitch list. "
                "Final review and ordering remain in Groceries."
                if selected_address_id
                else "The Instamart review choice was saved. Final review and ordering remain in Groceries."
            ),
            "review": review,
        }

    @staticmethod
    def _move_payload(review: Dict[str, Any], address_id: str) -> Dict[str, Any]:
        """Rebuild the reviewed cart at another address: the same list items
        (none when the cart was built only through chat) plus every line the
        person added directly, which the sync keeps."""
        native_ids = review.get("selected_native_item_ids") or []
        payload: Dict[str, Any] = {
            "cart_item_ids": native_ids,
            "selected_address_id": address_id,
            "user_instruction": "Move the cart to the newly chosen delivery address.",
        }
        if not native_ids:
            payload["list_items"] = "none"
        return payload

    async def configure_instamart_review_by_query(
        self,
        *,
        address_query: str = "",
        payment_method_query: str = "",
    ) -> Dict[str, Any]:
        """Resolve text only against choices already returned for the current draft."""
        _require_household_owner("change the grocery order")
        provider_id = "swiggy_instamart"
        adapter = self.registry.get(provider_id)
        row = get_provider_checkout_draft(provider_id, adapter.descriptor().environment)
        if not has_cart_review(row):
            raise ProviderOperationError(
                provider=provider_id,
                operation="configure_review",
                code="checkout_draft_missing",
                message="Prepare an Instamart cart before changing its address or payment method.",
                status_code=404,
            )

        def resolve(
            query: str,
            values: List[Dict[str, Any]],
            fields: tuple[str, ...],
        ) -> str:
            needle = " ".join(str(query or "").casefold().split())
            if not needle:
                return ""
            exact: List[str] = []
            partial: List[str] = []
            for value in values:
                if not isinstance(value, dict) or not value.get("id"):
                    continue
                texts = {
                    " ".join(str(value.get(field) or "").casefold().split())
                    for field in fields
                    if value.get(field)
                }
                if needle in texts:
                    exact.append(str(value["id"]))
                elif any(needle in text or text in needle for text in texts):
                    partial.append(str(value["id"]))
            matches = list(dict.fromkeys(exact or partial))
            if len(matches) != 1:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="configure_review",
                    code="provider_review_choice_ambiguous",
                    message="Choose one address or payment method exactly as Instamart returned it.",
                    status_code=422,
                )
            return matches[0]

        selected_address_id = await self.resolve_address_query(
            adapter, provider_id, address_query
        )

        selected_payment_method_id = ""
        if str(payment_method_query or "").strip():
            review = draft_row_to_review(row) or {}
            selected_payment_method_id = resolve(
                payment_method_query,
                list(review.get("payment_options") or []),
                ("id", "label", "provider_value"),
            )

        return await self.configure_instamart_review_from_chat(
            selected_address_id=selected_address_id,
            selected_payment_method_id=selected_payment_method_id,
        )

    async def converse_with_instamart(
        self,
        user_request: str,
        address_query: str = "",
    ) -> Dict[str, Any]:
        """Delegate provider-specific, non-checkout chat to the Instamart agent.

        The helper works at the address the cart is at. When the person names
        another address, the cart moves there first (keeping lines they added
        directly), so every change happens in one store and the review always
        records where the cart is.
        """
        _require_household_owner("use the grocery app")
        provider_id = "swiggy_instamart"
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        requested_address = await self.resolve_address_query(adapter, provider_id, address_query)
        row = get_provider_checkout_draft(provider_id, environment)
        review = draft_row_to_review(row) if has_cart_review(row) else None
        cart_address = str((review or {}).get("selected_address_id") or "")
        moved = False
        if requested_address and review and requested_address != cart_address:
            await self.sync(
                provider_id,
                self._move_payload(review, requested_address),
                authority_source="chat_sync",
            )
            moved = True
        address_for_helper = requested_address or cart_address

        operation_id = str(uuid4())
        self._claim(provider_id, environment, operation_id)
        try:
            self._refuse_if_in_flight(provider_id, environment, "converse")
            outcome = await self.instamart_agent.converse(
                adapter=adapter,
                user_request=user_request,
                selected_address_id=address_for_helper,
            )
        finally:
            release_provider_checkout_operation(operation_id, provider_id, environment)
        mutation_tools = {"update_cart", "clear_cart", "apply_coupon"}
        mutated = bool(mutation_tools.intersection(outcome.capture.tool_results))
        review = None
        if mutated or moved:
            row = get_provider_checkout_draft(provider_id, environment)
            try:
                if has_cart_review(row):
                    refreshed = await self.revalidate(provider_id)
                else:
                    used = outcome.capture.tool_arguments.get("update_cart") or []
                    address_used = str(
                        (used[-1] if used else {}).get("selectedAddressId")
                        or (used[-1] if used else {}).get("addressId")
                        or address_for_helper
                    )
                    refreshed = await self._record_direct_cart(
                        provider_id, adapter, address_used
                    )
                review = refreshed.get("draft")
            except ProviderOperationError as exc:
                review = exc.draft
        return {
            "status": "success",
            "provider": provider_id,
            "message": outcome.final_text or "Instamart completed the requested operation.",
            "provider_cart_changed": mutated or moved,
            "selected_address_id": (review or {}).get("selected_address_id") or address_for_helper or None,
            "review": review,
            "ui_action": "UPDATE_PROVIDER_CART" if mutated or moved or review else None,
        }

    async def _record_direct_cart(
        self,
        provider_id: str,
        adapter: Any,
        address_id: str,
    ) -> Dict[str, Any]:
        """Start a review for a cart built only through chat, so the app knows
        which address the cart is at and can show and order it."""
        descriptor = adapter.descriptor()
        if not address_id:
            return {"draft": None}
        operation_id = str(uuid4())
        self._claim(provider_id, descriptor.environment, operation_id)
        try:
            result = await adapter.revalidate_cart(
                {"selected_address_id": address_id, "matched_items": []}
            )
            if not (result.get("checkout_context") or {}).get("extra_provider_items"):
                return {"draft": None}
            review = save_initial_draft(
                [], [], result, address_id, provider_id,
                descriptor.environment, descriptor.label,
            )
            return {"draft": review}
        finally:
            release_provider_checkout_operation(operation_id, provider_id, descriptor.environment)

    async def sync_from_chat(
        self,
        *,
        provider_id: str = "",
        cart_item_ids: List[str] | None = None,
        selected_address_id: str = "",
        user_instruction: str = "",
        native_cart_changes: List[Dict[str, Any]] | None = None,
        address_query: str = "",
    ) -> Dict[str, Any]:
        """Synchronize an explicitly requested or UI-selected provider cart."""
        _require_household_owner("prepare a grocery-app cart")
        provider_id = ProviderRegistry.canonical_id(provider_id)
        if not provider_id:
            provider_id = ProviderRegistry.canonical_id(
                get_selected_grocery_provider()
            )
        if provider_id not in ProviderRegistry.FACTORIES:
            raise ProviderOperationError(
                provider=provider_id or "unselected", operation="chat_sync_cart",
                code="provider_selection_required",
                message="Select and connect an ordering app in Groceries before synchronizing from chat.",
                status_code=422,
            )
        adapter = self.registry.get(provider_id)
        environment = adapter.descriptor().environment
        address_id = str(selected_address_id or "").strip() or await self.resolve_address_query(
            adapter, provider_id, address_query
        )
        if not address_id:
            existing = get_provider_checkout_draft(provider_id, environment)
            address_id = str((existing or {}).get("selected_address_id") or "").strip()
        used_default = False
        if not address_id:
            try:
                address_result = await adapter.list_addresses()
            except ProviderOperationError:
                if not native_cart_changes:
                    raise
                address_result = {"addresses": []}
            addresses = list(address_result.get("addresses") or [])
            selected = next(
                (address for address in addresses if address.get("is_default")),
                addresses[0] if addresses else None,
            )
            if not selected and not native_cart_changes:
                raise ProviderOperationError(
                    provider=provider_id,
                    operation="chat_sync_cart",
                    code="provider_address_required",
                    message=f"Connect {adapter.descriptor().label} and add a saved delivery address before moving the cart from chat.",
                    status_code=422,
                )
            if selected:
                address_id = str(selected.get("id") or "")
                used_default = True
        result = await self.sync(
            provider_id,
            {
                "cart_item_ids": cart_item_ids or [],
                "selected_address_id": address_id,
                "user_instruction": user_instruction,
                "native_cart_changes": native_cart_changes or [],
            },
            authority_source="chat_sync",
        )
        result["address_selection"] = "provider_default" if used_default else "last_selected"
        return result

    async def _revalidate_provider(
        self,
        provider_id: str,
        adapter: Any,
        review: Dict[str, Any],
        *,
        operation_id: str,
        source: str,
    ) -> Dict[str, Any]:
        del provider_id
        with commerce_request_context(
            source=source,
            permissions={CommercePermission.READ},
            operation_id=operation_id,
        ):
            refreshed = await adapter.revalidate_cart(review)
        return self._annotate_revalidation_changes(review, refreshed)

    @staticmethod
    def _annotate_revalidation_changes(
        previous_review: Dict[str, Any],
        refreshed: Dict[str, Any],
    ) -> Dict[str, Any]:
        previous = list(previous_review.get("matched_items") or [])
        current = list(refreshed.get("items") or [])
        previous_by_native = {
            str((item.get("native_item") or {}).get("id")): item
            for item in previous
        }
        replacements: List[Dict[str, Any]] = list(
            refreshed.get("replacements") or []
        )
        changes: List[Dict[str, Any]] = list(refreshed.get("changes") or [])
        for match in current:
            native_id = str((match.get("native_item") or {}).get("id"))
            old = previous_by_native.get(native_id)
            if not old:
                changes.append({"type": "added", "native_item": match.get("native_item")})
                continue
            old_product = old.get("matched_product") or {}
            new_product = match.get("matched_product") or {}
            old_id = old_product.get("candidate_id")
            new_id = new_product.get("candidate_id")
            if old_id != new_id:
                replacements.append({
                    "native_item": match.get("native_item"),
                    "previous_product": old_product,
                    "replacement_product": new_product,
                })
                continue
            old_cart = old.get("cart_item") or {}
            new_cart = match.get("cart_item") or {}
            changed_fields = [
                key
                for key in ("price_minor", "line_total_minor", "pack_size", "quantity", "store_id")
                if old_cart.get(key) != new_cart.get(key)
            ]
            if changed_fields:
                changes.append({
                    "type": "product_changed",
                    "native_item": match.get("native_item"),
                    "fields": changed_fields,
                })
        if len(previous) != len(current):
            changes.append({"type": "membership_changed"})

        def extras(review: Dict[str, Any]) -> List[tuple]:
            return sorted(
                (str(item.get("candidate_id") or ""), item.get("quantity"))
                for item in (review.get("checkout_context") or {}).get("extra_provider_items") or []
                if isinstance(item, dict)
            )

        if extras(previous_review) != extras(refreshed):
            changes.append({"type": "extra_items_changed"})
        # The bill matters only when the person would pay more (or the total
        # disappears). Relabelled fees, a lower total, a reordered payment list
        # or reworded unavailable reasons never change what is bought.
        previous_summary = previous_review.get("cart_summary") or {}
        current_summary = refreshed.get("cart_summary") or {}
        previous_total = previous_summary.get("total_minor")
        current_total = current_summary.get("total_minor")
        if current_total is None or (
            previous_total is not None and current_total > previous_total
        ):
            previous_fees = {
                str(fee.get("label")): fee.get("amount_minor")
                for fee in previous_summary.get("fees") or []
            }
            current_fees = {
                str(fee.get("label")): fee.get("amount_minor")
                for fee in current_summary.get("fees") or []
            }
            changes.append({
                "type": "bill_changed",
                "previous_total_minor": previous_total,
                "total_minor": current_total,
                "added_fees": [
                    {"label": label, "amount_minor": amount}
                    for label, amount in current_fees.items()
                    if label not in previous_fees
                ],
                "changed_fees": [
                    {"label": label, "amount_minor": amount, "previous_minor": previous_fees[label]}
                    for label, amount in current_fees.items()
                    if label in previous_fees and previous_fees[label] != amount
                ],
            })
        refreshed["replacements"] = replacements
        refreshed["changes"] = changes
        refreshed["changed"] = bool(replacements or changes)
        return refreshed

    @staticmethod
    def _refuse_if_in_flight(
        provider: str,
        environment: str,
        operation: str,
        row: Dict[str, Any] | None = None,
    ) -> None:
        current = row if row is not None else get_provider_checkout_draft(provider, environment)
        if _attempt_in_flight(current):
            raise ProviderOperationError(
                provider=provider,
                operation=operation,
                code="checkout_already_started",
                message=(
                    "An order from this review is still being placed, paid or confirmed. "
                    "Check it in the Swiggy app; once it has settled you can start a new order."
                ),
                status_code=409,
                draft=draft_row_to_review(current),
            )

    def _claim(self, provider: str, environment: str, operation_id: str) -> None:
        if not claim_provider_checkout_operation(
            operation_id,
            provider,
            environment,
            lease_seconds=CHECKOUT_OPERATION_LEASE_SECONDS,
        ):
            raise ProviderOperationError(
                provider=provider,
                operation="checkout_lease",
                code="provider_checkout_busy",
                message="Another checkout operation is already running for this provider.",
                retryable=True,
                status_code=409,
            )

    @staticmethod
    def _raise_result_error(
        provider: str,
        operation: str,
        result: Dict[str, Any],
    ) -> None:
        if result.get("status") != "error":
            return
        code = str(result.get("code") or "provider_operation_failed")
        raise ProviderOperationError(
            provider=provider,
            operation=operation,
            code=code,
            message=str(result.get("message") or "The ordering provider operation failed."),
            retryable=code not in {
                "address_required",
                "cart_empty",
                "payment_method_required",
                "provider_contract_incompatible",
            },
            status_code=401 if code == "provider_auth_required" else 502,
        )
