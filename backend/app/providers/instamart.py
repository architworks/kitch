"""Swiggy Instamart MCP adapter with confirmed-cart reconciliation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List

from app.providers.base import (
    GroceryProviderAdapter,
    ProviderAttribution,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderOperationError,
)
from app.providers.mcp_client import McpProviderClient, to_plain
from app.commerce_policy import CommerceToolPolicy
from app.providers.swiggy_oauth import SwiggyOAuthBroker
from app.storage import update_provider_connection_status


REQUIRED_INSTAMART_TOOLS = {
    "get_addresses",
    "search_products",
    "your_go_to_items",
    "update_cart",
    "get_cart",
}
ALLOWED_INSTAMART_TOOLS = REQUIRED_INSTAMART_TOOLS | {
    "apply_coupon",
    "clear_cart",
    "list_coupons",
    "get_payment_options",
    "checkout",
    "get_orders",
    "get_order_details",
    "track_order",
    "get_delivery_status",
    "check_payment_status",
    "confirm_order",
}

INSTAMART_CANCELLATION_MESSAGE = (
    "To cancel your order, please call Swiggy customer care at 080-67466729."
)


def instamart_cancellation_guidance(user_request: str) -> str | None:
    """Return Swiggy's mandatory wording for an explicit Instamart cancellation query."""
    request = " ".join(str(user_request or "").casefold().split())
    if (
        "order" in request
        and any(term in request for term in ("cancel", "cancellation"))
        and any(term in request for term in ("instamart", "swiggy"))
    ):
        return INSTAMART_CANCELLATION_MESSAGE
    return None


class InstamartProviderAdapter(GroceryProviderAdapter):
    provider_id = "swiggy_instamart"

    def __init__(
        self,
        *,
        oauth: SwiggyOAuthBroker | None = None,
        client: McpProviderClient | None = None,
    ) -> None:
        self.oauth = oauth or SwiggyOAuthBroker()
        self.environment = self.oauth.environment
        default_url = (
            "https://mcp-staging.swiggy.com/im"
            if self.environment == "staging"
            else "https://mcp.swiggy.com/im"
        )
        self.url = os.environ.get("SWIGGY_INSTAMART_MCP_URL", default_url)
        self.enabled = os.environ.get("SWIGGY_INSTAMART_ENABLED", "false").lower() in {
            "1", "true", "yes"
        }
        self._client = client

    def confirmed_agent_result(
        self,
        native_items: List[Dict[str, Any]],
        selected_address_id: str,
        capture: Any,
    ) -> Dict[str, Any]:
        """Build durable review state from the exact final MCP cart response.

        Gemini supplies semantic mapping metadata. This method performs only
        structural ID/quantity reconciliation against captured ``get_cart``;
        it never re-ranks products or interprets pack descriptions.
        """
        # The agent may repair a rejected update once. Only the last update
        # decides the outcome; the captured get_cart below is the cart truth.
        update_results = capture.tool_results.get("update_cart") or []
        if update_results:
            self._unwrap(update_results[-1])
        raw_cart = self._unwrap_cart(capture.latest("get_cart"))
        confirmed_cart = self._normalize_cart(raw_cart)
        report = capture.structured_result or {}
        report_matches = report.get("matches") if isinstance(report, dict) else []
        unresolved = report.get("unresolved_items") if isinstance(report, dict) else []
        report_matches = report_matches if isinstance(report_matches, list) else []
        unavailable = unresolved if isinstance(unresolved, list) else []
        native_by_id = {
            str(item.get("id")): item
            for item in native_items
            if item.get("id") is not None
        }
        cart_by_id = {
            (
                str(line.get("spin_id") or ""),
                str(line.get("sku_id") or ""),
            ): line
            for line in confirmed_cart.get("items") or []
        }
        confirmed: List[Dict[str, Any]] = []
        matched_native_ids: set[str] = set()
        for metadata in report_matches:
            if not isinstance(metadata, dict):
                continue
            native_id = str(
                metadata.get("native_item_id")
                or (metadata.get("native_item") or {}).get("id")
                or ""
            )
            spin_id = str(
                metadata.get("spin_id")
                or metadata.get("spinId")
                or metadata.get("selected_spin_id")
                or ""
            )
            sku_id = str(
                metadata.get("sku_id")
                or metadata.get("skuId")
                or metadata.get("selected_sku_id")
                or ""
            )
            if not spin_id or not sku_id:
                alternatives = metadata.get("alternatives_considered") or []
                for alternative in alternatives:
                    if not isinstance(alternative, dict):
                        continue
                    alternative_spin_id = str(
                        alternative.get("spin_id")
                        or alternative.get("spinId")
                        or ""
                    )
                    alternative_sku_id = str(
                        alternative.get("sku_id")
                        or alternative.get("skuId")
                        or ""
                    )
                    if (alternative_spin_id, alternative_sku_id) in cart_by_id:
                        spin_id = alternative_spin_id
                        sku_id = alternative_sku_id
                        break
            native = native_by_id.get(native_id)
            actual = cart_by_id.get((spin_id, sku_id))
            try:
                expected_quantity = int(metadata.get("cart_quantity") or 0)
            except (TypeError, ValueError):
                expected_quantity = 0
            if not native or not actual or expected_quantity <= 0 or int(actual.get("quantity") or 0) != expected_quantity:
                unavailable.append({
                    "native_item_id": native_id,
                    "name": (native or {}).get("name") or metadata.get("native_item_name") or "Selected item",
                    "reason": "The agent-selected Instamart SKU and quantity were absent from the confirmed cart.",
                    "matching": metadata,
                })
                continue
            matched_native_ids.add(native_id)
            matching = {
                "matching_mode": "gemini_mcp_agent",
                "requested_quantity": metadata.get("requested_quantity"),
                "requested_unit": metadata.get("requested_unit"),
                "fulfilled_quantity": metadata.get("fulfilled_quantity"),
                "excess_quantity": metadata.get("excess_quantity"),
                "preference_source": metadata.get("preference_source") or "none",
                "alternatives_considered": self._safe_alternatives(
                    metadata.get("alternatives_considered") or []
                ),
                "confidence": metadata.get("confidence"),
                "reason": metadata.get("reasoning") or metadata.get("reason") or "Selected by the Instamart cart agent.",
            }
            confirmed.append({
                "native_item": native,
                "matched_product": {
                    **actual,
                    "name": actual.get("name") or metadata.get("product_name") or "Instamart product",
                    "pack_size": actual.get("pack_size") or metadata.get("pack") or "",
                },
                "matching": matching,
                "cart_item": actual,
            })

        unresolved_ids = {
            str(item.get("native_item_id") or (item.get("native_item") or {}).get("id") or "")
            for item in unavailable
            if isinstance(item, dict)
        }
        for native_id, native in native_by_id.items():
            if native_id not in matched_native_ids and native_id not in unresolved_ids:
                unavailable.append({
                    "native_item_id": native_id,
                    "name": native.get("name"),
                    "reason": "The Instamart agent did not confirm a product for this native item.",
                })

        # Lines the person added outside the Kitch list stay in the order and
        # are shown with it, the same way revalidation shows them.
        confirmed_keys = {self._cart_line_key(item["cart_item"]) for item in confirmed}
        extra_items = [
            line for line in confirmed_cart.get("items") or []
            if self._cart_line_key(line) not in confirmed_keys
        ]
        payment_options = self._payment_options(raw_cart)
        return {
            **self._base_result("adk-mcp-agent-v1", selected_address_id),
            "status": "success" if confirmed or extra_items else "blocked",
            "items": confirmed,
            "unavailable_items": unavailable,
            "replacements": [],
            "changes": [],
            "changed": False,
            "provider_cart": confirmed_cart,
            "cart_summary": self._cart_summary(raw_cart, confirmed),
            "payment_options": payment_options,
            "checkout_context": {
                "payment_methods": payment_options,
                "extra_provider_items": extra_items,
            },
            "agent_matching": {
                "mode": "gemini_mcp_agent",
                "repair_attempted": bool(report.get("repair_attempted")),
                "update_cart_calls": len(capture.tool_results.get("update_cart") or []),
                "get_cart_calls": len(capture.tool_results.get("get_cart") or []),
            },
            "message": (
                f"Instamart confirmed {len(confirmed)} selected item"
                f"{'s' if len(confirmed) != 1 else ''}; {len(unavailable)} item"
                f"{'s were' if len(unavailable) != 1 else ' was'} not found and will not be ordered."
                if confirmed and unavailable
                else "The Instamart cart was prepared by Gemini and confirmed for review."
                if confirmed
                else "Instamart did not confirm a reasonable product for any selected item."
            ),
        }

    async def enrich_agent_result_with_payment(
        self,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Read payment capability outside the agent's MCP allowlist."""
        client = self._client_for_request()
        try:
            async with client.session() as session:
                tools, _ = await self._validated_tools(client, session, set())
                if "get_payment_options" not in tools:
                    return result
                payload = self._unwrap(
                    await client.call_tool(session, "get_payment_options", {})
                )
                options = self._payment_options(payload)
                result["payment_options"] = options
                result["checkout_context"] = {
                    **(result.get("checkout_context") or {}),
                    "payment_methods": options,
                }
                return result
        except Exception as exc:
            self._mark_401(exc)
            context = dict(result.get("checkout_context") or {})
            context["payment_error"] = True
            context.setdefault("payment_methods", result.get("payment_options") or [])
            result["checkout_context"] = context
            return result

    def descriptor(self) -> ProviderDescriptor:
        if not self.enabled:
            state = "disabled"
            message = "Swiggy Instamart is disabled in this environment."
        else:
            connection = self.oauth.connection_status()
            state = str(connection["state"])
            message = str(connection["message"])
        return ProviderDescriptor(
            id=self.provider_id,
            label="Swiggy Instamart",
            brand_label="instamart",
            description="Address-scoped grocery search, confirmed cart review, and guarded checkout.",
            enabled=self.enabled and state != "gated",
            state=state,
            message=message,
            environment=self.environment,
            badge="Staging" if self.environment == "staging" else None,
            requires_connection=True,
            production_gated=state == "gated",
            capabilities=ProviderCapabilities(
                saved_addresses=True,
                cart_sync=True,
                cart_revalidation=True,
                checkout=True,
                payment_status=True,
                order_history=True,
                order_tracking=True,
            ),
            theme={"start": "#ff7f22", "end": "#d84b10"},
            # Swiggy's brand guidelines: the square logo with "Powered by
            # Instamart" wherever Instamart content appears, chat included.
            attribution=ProviderAttribution(text="Powered by Instamart"),
        )

    def _client_for_request(self) -> McpProviderClient:
        if self._client is not None:
            return self._client
        return McpProviderClient(
            url=self.url,
            access_token=self.oauth.access_token(),
            provider_id=self.provider_id,
            environment=self.environment,
        )

    async def readiness(self) -> Dict[str, Any]:
        descriptor = await asyncio.to_thread(self.descriptor)
        if not descriptor.enabled or descriptor.state != "connected":
            return await super().readiness()
        try:
            client = self._client_for_request()
            async with client.session() as session:
                _, version = await self._validated_tools(
                    client,
                    session,
                    REQUIRED_INSTAMART_TOOLS | {"checkout"},
                )
            return {
                "provider": self.provider_id,
                "environment": self.environment,
                "state": "ready",
                "message": "Instamart authentication and required MCP capabilities are ready.",
                "capability_version": version,
            }
        except Exception as exc:
            self._mark_401(exc)
            return {
                "provider": self.provider_id,
                "environment": self.environment,
                "state": "degraded",
                "message": "Instamart is connected, but its required MCP capabilities could not be verified.",
            }

    async def list_addresses(self) -> Dict[str, Any]:
        client = self._client_for_request()
        try:
            async with client.session() as session:
                tools, version = await self._validated_tools(client, session, {"get_addresses"})
                addresses: List[Dict[str, Any]] = []
                seen_address_ids: set[str] = set()
                page = 1
                while True:
                    payload = self._unwrap(
                        await client.call_tool(
                            session,
                            "get_addresses",
                            {"page": page, "pageSize": 10},
                        ),
                        prefer_structured=True,
                    )
                    for address in self._normalize_addresses(payload):
                        if address["id"] in seen_address_ids:
                            continue
                        seen_address_ids.add(address["id"])
                        addresses.append(address)

                    pagination = payload.get("pagination")
                    has_more = (
                        bool(pagination.get("hasMore"))
                        if isinstance(pagination, dict)
                        else False
                    )
                    if not has_more:
                        break
                    if page >= 100:
                        raise ProviderOperationError(
                            provider=self.provider_id,
                            operation="list_addresses",
                            code="provider_response_malformed",
                            message="Instamart returned invalid address pagination.",
                            retryable=True,
                        )
                    page += 1
                return {
                    "status": "success",
                    "provider": self.provider_id,
                    "provider_label": "Swiggy Instamart",
                    "capability_version": version,
                    "addresses": addresses,
                    "message": "Select a Swiggy delivery address before synchronizing Instamart.",
                }
        except ProviderOperationError:
            raise
        except Exception as exc:
            self._mark_401(exc)
            raise ProviderOperationError(
                provider=self.provider_id,
                operation="list_addresses",
                code="provider_address_lookup_failed",
                message="Kitch could not read Swiggy delivery addresses.",
                retryable=True,
            ) from exc

    async def sync_cart(
        self,
        items: List[Dict[str, Any]],
        selected_address_id: str = "",
    ) -> Dict[str, Any]:
        raise ProviderOperationError(
            provider=self.provider_id,
            operation="sync_cart",
            code="agent_cart_service_required",
            message="Instamart cart synchronization must run through the guarded Gemini cart agent service.",
            status_code=500,
        )

    async def revalidate_cart(self, draft: Dict[str, Any]) -> Dict[str, Any]:
        """Refresh an existing review from Swiggy's authoritative cart.

        Gemini is needed to choose products during the initial synchronization,
        but an explicit refresh already has stable Swiggy product identifiers.
        Rebuilding, re-reading, and reconciling those identifiers is
        deterministic and must not fail merely because the language model is
        unavailable.
        """
        selected_address_id = str(draft.get("selected_address_id") or "")
        if not selected_address_id:
            raise ProviderOperationError(
                provider=self.provider_id,
                operation="revalidate_cart",
                code="checkout_draft_incomplete",
                message="The saved Instamart review cannot be refreshed safely.",
                status_code=409,
            )

        client = self._client_for_request()
        async with client.session() as session:
            tools, version = await self._validated_tools(
                client,
                session,
                {"get_cart"},
            )
            raw_cart = self._unwrap_cart(
                await client.call_tool(session, "get_cart", {})
            )
            payment_options: List[Dict[str, Any]] = []
            if "get_payment_options" in tools:
                payment_payload = self._unwrap(
                    await client.call_tool(session, "get_payment_options", {})
                )
                payment_options = self._payment_options(payment_payload)
        live = {
            "capability_version": version,
            "provider_cart": self._normalize_cart(raw_cart),
            "cart_summary": self._cart_summary(raw_cart),
            "payment_options": payment_options,
        }
        provider_cart = live.get("provider_cart") or {}
        live_items = list(provider_cart.get("items") or [])
        live_by_id = {
            self._cart_line_key(item): item
            for item in live_items
            if self._cart_line_key(item)
        }

        refreshed_items: List[Dict[str, Any]] = []
        unavailable_items = [
            dict(item)
            for item in draft.get("unavailable_items") or []
            if isinstance(item, dict)
        ]
        changes: List[Dict[str, Any]] = []
        reviewed_keys: set[str] = set()

        for previous_match in draft.get("matched_items") or []:
            if not isinstance(previous_match, dict):
                continue
            previous_product = (
                previous_match.get("cart_item")
                or previous_match.get("matched_product")
                or {}
            )
            product_key = self._cart_line_key(previous_product)
            native_item = previous_match.get("native_item") or {}
            current_item = live_by_id.get(product_key)
            if current_item is None:
                unavailable_items.append({
                    "native_item_id": str(native_item.get("id") or ""),
                    "name": native_item.get("name") or "Selected item",
                    "reason": "The previously reviewed Instamart product is no longer present in the live cart.",
                })
                changes.append({
                    "type": "provider_item_removed",
                    "native_item": native_item,
                })
                continue
            reviewed_keys.add(product_key)
            refreshed_items.append({
                **previous_match,
                "matched_product": {
                    **(previous_match.get("matched_product") or {}),
                    **current_item,
                },
                "cart_item": current_item,
            })

        # Items the household added straight to Instamart (for example through
        # Kitch's Instamart chat) are part of the order the person reviews; they
        # are shown, not treated as a reason to refuse checkout.
        extra_items = [
            item for item in live_items
            if self._cart_line_key(item) not in reviewed_keys
        ]

        payment_options = list(live.get("payment_options") or [])
        return {
            **self._base_result(
                str(
                    live.get("capability_version")
                    or draft.get("capability_version")
                    or ""
                ),
                selected_address_id,
            ),
            "status": "success" if refreshed_items or extra_items else "blocked",
            "items": refreshed_items,
            "unavailable_items": unavailable_items,
            "replacements": [],
            "changes": changes,
            "changed": bool(changes),
            "provider_cart": provider_cart,
            "cart_summary": live.get("cart_summary") or {},
            "payment_options": payment_options,
            "checkout_context": {
                "payment_methods": payment_options,
                "extra_provider_items": extra_items,
            },
            "message": "Instamart cart availability and totals were refreshed.",
        }

    @staticmethod
    def _cart_line_key(item: Dict[str, Any]) -> str:
        spin_id = item.get("spin_id") or item.get("spinId")
        sku_id = item.get("sku_id") or item.get("skuId")
        if spin_id and sku_id:
            return f"{spin_id}:{sku_id}"
        return str(item.get("candidate_id") or "")

    async def get_cart(self) -> Dict[str, Any]:
        client = self._client_for_request()
        async with client.session() as session:
            _, version = await self._validated_tools(
                client,
                session,
                {"get_cart"},
            )
            payload = self._unwrap_cart(await client.call_tool(session, "get_cart", {}))
            return {
                "status": "success",
                "provider": self.provider_id,
                "capability_version": version,
                "provider_cart": self._normalize_cart(payload),
                "cart_summary": self._cart_summary(payload),
            }

    async def place_order(self, review: Dict[str, Any] | None = None) -> Dict[str, Any]:
        review = review or {}
        selected_payment = str(review.get("selected_payment_method_id") or "")
        allowed_payments = list(review.get("payment_options") or [])
        selected = next(
            (option for option in allowed_payments if str(option.get("id")) == selected_payment),
            None,
        )
        if not selected:
            return self._error(
                "payment_method_required",
                "Select a payment method returned by Instamart before ordering.",
            )
        client = self._client_for_request()
        try:
            async with client.session() as session:
                tools, version = await self._validated_tools(client, session, {"checkout"})
                args: Dict[str, Any] = {"addressId": review.get("selected_address_id")}
                if selected.get("kind") == "upi":
                    args["paymentMethod"] = "UPI"
                    if selected.get("flow") == "upi_qr":
                        args["generateUPIQR"] = True
                    else:
                        args["intentApp"] = selected.get("provider_value") or selected["id"]
                elif selected.get("kind") == "cod":
                    args["paymentMethod"] = selected.get("provider_value") or "Cash"
                elif selected.get("kind") == "swiggy_money":
                    args["paymentMethod"] = "SwiggyPay"
                else:
                    return self._error(
                        "payment_method_invalid",
                        "The selected Instamart payment method is no longer supported.",
                    )
                CommerceToolPolicy.authorize("checkout")
                raw_checkout = await client.call_tool(session, "checkout", args)
                provider_message = self._provider_message(raw_checkout)
                payload = self._unwrap(raw_checkout)
                self._raise_tool_failure(payload, "checkout")
                order_ids = self._find_values(payload, {"orderId", "order_id"})
                status_text = " ".join(str(value) for value in self._find_values(payload, {"status", "paymentStatus"})).lower()
                order_id = self._first(payload, "orderId", "order_id")
                paas_id = self._first(payload, "paasId", "paas_id")
                transaction_id = self._first(payload, "transactionId", "transaction_id")
                pending = "pending" in status_text or bool(paas_id)
                return {
                    "status": "payment_pending" if pending else "success",
                    "provider": self.provider_id,
                    "capability_version": version,
                    "provider_order_ids": list(dict.fromkeys(str(value) for value in order_ids if value)),
                    "order_results": self._normalize_order_results(payload),
                    "payment_state": {
                        "status": "pending" if pending else "confirmed",
                        "paas_id": str(paas_id) if paas_id else None,
                        "order_id": str(order_id) if order_id else None,
                        "transaction_id": str(transaction_id) if transaction_id else None,
                        "upi_intent_url": self._first(payload, "upiIntentUrl", "upi_intent_url"),
                        "bridge_url": self._first(payload, "bridgeUrl", "bridge_url"),
                        "is_qr_flow": bool(self._first(payload, "isQrFlow", "is_qr_flow")),
                        "polling_interval_ms": self._first(payload, "pollingIntervalInMs"),
                        "max_poll_time_ms": self._first(payload, "maxTimeToPollForInMs"),
                    },
                    # Swiggy requires clients to show its returned checkout
                    # message verbatim.  It commonly lives in the MCP envelope,
                    # outside the nested data object used for order details.
                    "message": provider_message or str(
                        payload.get("message") or "Instamart order placed successfully."
                    ),
                }
        except ProviderOperationError as exc:
            return self._error(exc.code, exc.message)
        except Exception as exc:
            self._mark_401(exc)
            history = await self._order_history_after_ambiguous_failure()
            return {
                "status": "unknown",
                "provider": self.provider_id,
                "code": "checkout_ambiguous",
                "message": "Instamart checkout may have reached Swiggy. Kitch blocked another attempt while the order is verified.",
                "ambiguous_order": True,
                "order_results": history,
            }

    async def payment_status(self, review: Dict[str, Any]) -> Dict[str, Any]:
        client = self._client_for_request()
        async with client.session() as session:
            tools, _ = await self._validated_tools(client, session, set())
            if "check_payment_status" not in tools:
                return self._error(
                    "payment_status_unsupported",
                    "Instamart does not currently expose a documented payment-status operation.",
                )
            payment_state = review.get("payment_state") or {}
            order_id = payment_state.get("order_id") or next(
                iter(review.get("provider_order_ids") or []), None
            )
            paas_id = payment_state.get("paas_id")
            if not paas_id:
                return self._error(
                    "provider_payment_reference_missing",
                    "No Instamart payment reference is available to check.",
                )
            payload = self._unwrap(
                await client.call_tool(
                    session,
                    "check_payment_status",
                    {"paasId": paas_id, **({"orderId": order_id} if order_id else {})},
                )
            )
            self._raise_tool_failure(payload, "check_payment_status")
            status = str(self._first(payload, "status") or "pending").lower()
            terminal = bool(self._first(payload, "terminal"))
            terminal_success = bool(self._first(payload, "isTerminalSuccess"))
            confirmed = bool(self._first(payload, "confirmed"))
            confirmation_payload: Dict[str, Any] | None = None
            confirmation_message = ""
            if terminal_success and not confirmed:
                if "confirm_order" not in tools or not order_id:
                    return self._error(
                        "provider_order_confirmation_unavailable",
                        "Instamart received the payment, but Kitch could not safely confirm the order.",
                    )
                CommerceToolPolicy.authorize("confirm_order")
                confirmation_args = {"orderId": order_id, "paasId": paas_id}
                if payment_state.get("transaction_id"):
                    confirmation_args["transactionId"] = payment_state["transaction_id"]
                raw_confirmation = await client.call_tool(
                    session,
                    "confirm_order",
                    confirmation_args,
                )
                confirmation_message = self._provider_message(raw_confirmation)
                confirmation_payload = self._unwrap(raw_confirmation)
                self._raise_tool_failure(confirmation_payload, "confirm_order")
                confirmation_result = str(
                    self._first(confirmation_payload, "result") or ""
                ).casefold()
                confirmed = confirmation_result == "success"
            return {
                "status": (
                    "success"
                    if terminal_success and confirmed
                    else "payment_confirmation_pending"
                    if terminal_success
                    else "payment_failed"
                    if terminal
                    else "payment_pending"
                ),
                "provider": self.provider_id,
                "message": (
                    confirmation_message
                    if confirmation_payload is not None and confirmation_message
                    else str(self._first(payload, "message") or "")
                ),
                "payment_state": {
                    **payment_state,
                    "status": status,
                    "terminal": terminal,
                    "terminal_success": terminal_success,
                    "terminal_failure": bool(self._first(payload, "isTerminalFailure")),
                    "confirmed": confirmed,
                    "order_status": (
                        self._first(confirmation_payload or {}, "orderStatus")
                        or self._first(payload, "orderStatus")
                    ),
                },
            }

    async def _validated_tools(
        self,
        client: McpProviderClient,
        session: Any,
        required: set[str],
    ) -> tuple[Dict[str, Any], str]:
        discovered = await client.list_tools(session)
        tools = {name: tool for name, tool in discovered.items() if name in ALLOWED_INSTAMART_TOOLS}
        missing = sorted(required - set(tools))
        if missing:
            raise ProviderOperationError(
                provider=self.provider_id,
                operation="discover_tools",
                code="provider_contract_incompatible",
                message=f"Instamart is missing required capabilities: {', '.join(missing)}.",
                retryable=False,
            )
        contract = {
            name: McpProviderClient.input_schema(tool)
            for name, tool in sorted(tools.items())
        }
        version = hashlib.sha256(
            json.dumps(contract, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        return tools, version

    def _base_result(self, version: str, address_id: str) -> Dict[str, Any]:
        return {
            "provider": self.provider_id,
            "provider_label": "Swiggy Instamart",
            "capability_version": version,
            "store_context": {
                "status": "ready",
                "state": "store_context_ready",
                "selected_address_id": address_id,
            },
        }

    def _unwrap(self, payload: Any, *, prefer_structured: bool = False) -> Dict[str, Any]:
        value = to_plain(payload)
        if (
            prefer_structured
            and isinstance(value, dict)
            and isinstance(value.get("structuredContent"), dict)
        ):
            self._raise_tool_failure(value, "provider_call")
            value = value["structuredContent"]
        elif isinstance(value, dict) and isinstance(value.get("content"), list):
            for block in value["content"]:
                if not isinstance(block, dict):
                    continue
                text = block.get("text")
                if isinstance(text, str):
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict):
                            value = parsed
                            break
                    except json.JSONDecodeError:
                        continue
        if not isinstance(value, dict):
            raise ProviderOperationError(
                provider=self.provider_id,
                operation="parse_response",
                code="provider_response_malformed",
                message="Instamart returned a malformed response.",
                retryable=True,
            )
        self._raise_tool_failure(value, "provider_call")
        data = value.get("data")
        return data if isinstance(data, dict) else value

    def _provider_message(self, payload: Any) -> str:
        """Return the provider-authored message without reconstructing it."""
        value = to_plain(payload)
        if isinstance(value, dict) and isinstance(value.get("content"), list):
            for block in value["content"]:
                text = block.get("text") if isinstance(block, dict) else None
                if not isinstance(text, str):
                    continue
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict) and parsed.get("message") is not None:
                    return str(parsed["message"])
        if isinstance(value, dict) and value.get("message") is not None:
            return str(value["message"])
        return ""

    @staticmethod
    def _is_out_of_stock_cart(payload: Any) -> bool:
        """Swiggy answers get_cart with an error when nothing in the cart is in
        stock at the cart's address. That is an empty orderable cart, not a
        failure: the cart can still be rebuilt at this or another address."""
        value = to_plain(payload)
        if not isinstance(value, dict):
            return False
        texts: List[str] = []
        for container in (value, value.get("structuredContent"), value.get("structured_content")):
            if not isinstance(container, dict):
                continue
            error = container.get("error")
            texts.append(str(error.get("message") if isinstance(error, dict) else error or ""))
            texts.append(str(container.get("message") or ""))
        for block in value.get("content") or []:
            if isinstance(block, dict):
                texts.append(str(block.get("text") or ""))
        failed = (
            value.get("isError") is True
            or value.get("is_error") is True
            or value.get("success") is False
            or any(
                isinstance(c, dict) and c.get("success") is False
                for c in (value.get("structuredContent"), value.get("structured_content"))
            )
        )
        return failed and any("out of stock" in text.casefold() for text in texts)

    def _unwrap_cart(self, payload: Any) -> Dict[str, Any]:
        if self._is_out_of_stock_cart(payload):
            return {"items": [], "all_items_out_of_stock": True}
        return self._unwrap(payload)

    def _failure_detail(self, payload: Dict[str, Any]) -> str:
        """Swiggy's own reason for a rejection, as plain short text."""
        candidates: List[Any] = [payload.get("message"), payload.get("error")]
        error = payload.get("error")
        if isinstance(error, dict):
            candidates[1:1] = [error.get("message"), error.get("code")]
        for block in payload.get("content") or []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                candidates.append(self._provider_message({"content": [block]}) or block["text"])
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:240]
        return ""

    def _raise_tool_failure(self, payload: Dict[str, Any], operation: str) -> None:
        if (
            payload.get("success") is False
            or payload.get("isError") is True
            or (payload.get("error") and payload.get("success") is not True)
        ):
            detail = self._failure_detail(payload)
            print(f"Instamart rejected {operation}: {detail or 'no reason given'}")
            raise ProviderOperationError(
                provider=self.provider_id,
                operation=operation,
                code="provider_operation_rejected",
                message=(
                    f"Instamart rejected the operation: {detail}"
                    if detail
                    else "Instamart rejected the operation."
                ),
                retryable=False,
            )

    def _normalize_addresses(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        objects = self._all_objects(payload)
        addresses = []
        for value in objects:
            address_id = self._first(value, "id", "addressId", "address_id")
            if not address_id:
                continue
            label = self._first(
                value,
                "label",
                "addressTag",
                "address_tag",
                "addressCategory",
                "address_category",
                "type",
                "name",
                "addressLabel",
            )
            full = self._first(
                value,
                "addressLine",
                "address_line",
                "displayText",
                "display_text",
                "formattedAddress",
                "formatted_address",
                "fullAddress",
                "full_address",
                "address",
            )
            label_text = str(label or "").strip()
            full_text = str(full or "").strip()
            if not label_text and not full_text:
                continue
            category = str(self._first(value, "addressCategory", "address_category") or "").strip()
            normalized = {
                "id": str(address_id),
                "label": label_text or "Saved address",
                "address": full_text or label_text,
            }
            if category and category != label_text:
                normalized["category"] = category
            if bool(self._first(value, "isDefault", "is_default", "default", "selected")):
                normalized["is_default"] = True
            addresses.append(normalized)
        deduped = {address["id"]: address for address in addresses}
        return list(deduped.values())

    def _normalize_cart(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        lines = []
        for value in self._all_objects(payload):
            spin_id = self._first(value, "spinId", "spin_id")
            sku_id = self._first(value, "skuId", "sku_id")
            quantity = self._first(value, "quantity", "qty", "count")
            if not spin_id or not sku_id or quantity is None:
                continue
            normalized_quantity = int(quantity)
            price_minor = self._minor(self._first(
                value,
                "sellingPrice",
                "price",
                "discountedPrice",
                "discountedFinalPrice",
                "finalPrice",
                "itemPrice",
                "unitPrice",
            ))
            line_total_minor = self._minor(self._first(
                value,
                "lineTotal",
                "line_total",
                "itemSubtotal",
                "item_subtotal",
                "totalPrice",
            ))
            if line_total_minor is None and price_minor is not None:
                line_total_minor = price_minor * normalized_quantity
            lines.append(
                {
                    "candidate_id": f"{spin_id}:{sku_id}",
                    "spin_id": str(spin_id),
                    "sku_id": str(sku_id),
                    "name": str(self._first(
                        value,
                        "name",
                        "itemName",
                        "title",
                        "productName",
                    ) or "Instamart product"),
                    "quantity": normalized_quantity,
                    "price_minor": price_minor,
                    "line_total_minor": line_total_minor,
                    "pack_size": str(self._first(
                        value,
                        "packSize",
                        "itemVariant",
                        "quantityDescription",
                        "unit",
                    ) or ""),
                    "image_url": self._first(value, "imageUrl", "image_url", "thumbnail"),
                    "store_id": self._first(value, "storeId", "store_id", "merchantId", "merchant_id"),
                    "store_name": self._first(value, "storeName", "store_name", "merchantName", "merchant_name"),
                }
            )
        items = list({(line["candidate_id"], line["quantity"]): line for line in lines}.values())
        stores = {}
        for item in items:
            store_id = str(item.get("store_id") or "")
            if not store_id:
                continue
            stores.setdefault(
                store_id,
                {"id": store_id, "name": item.get("store_name") or "Instamart store", "item_count": 0},
            )["item_count"] += 1
        return {
            "items": items,
            "stores": list(stores.values()),
            "multi_store": len(stores) > 1,
        }

    def _cart_summary(
        self,
        payload: Dict[str, Any],
        matches: List[Dict[str, Any]] | None = None,
    ) -> Dict[str, Any]:
        objects = self._all_objects(payload)
        total = self._first_minor(
            objects,
            "total",
            "grandTotal",
            "grand_total",
            "cartTotal",
            "cartTotalAmount",
            "toPay",
        )
        subtotal = self._first_minor(objects, "subtotal", "itemTotal", "item_total", "itemsTotal")
        discount = self._first_minor(objects, "discount", "discountAmount", "totalDiscount")
        fees = []
        for value in objects:
            label = self._first(value, "label", "name", "title")
            amount = self._first(value, "amount", "value", "fee")
            normalized_label = str(label or "").strip().lower()
            if subtotal is None and normalized_label in {"item total", "items total", "subtotal"}:
                subtotal = self._minor(amount)
            if discount is None and "discount" in normalized_label:
                discount = self._minor(amount)
            if label and amount is not None and any(word in str(label).lower() for word in ("fee", "charge", "handling", "delivery", "tax")):
                minor = self._minor(amount)
                if minor is not None:
                    fees.append({"label": str(label), "amount_minor": minor})
        summary = {
            "currency": "INR",
            "subtotal_minor": subtotal,
            "discount_minor": discount,
            "fees": list({(fee["label"], fee["amount_minor"]): fee for fee in fees}.values()),
            "total_minor": total,
            "total_source": "provider" if total is not None else "unavailable",
            "total_notice": (
                "Final payable total returned by Swiggy Instamart."
                if total is not None
                else "Instamart did not return a final payable total."
            ),
        }
        # Swiggy's own bill lines, exactly as labelled and formatted by Swiggy.
        # Keyword-filtering them (above) can silently drop a charge such as GST
        # or a platform fee; these lines let the review show every rupee.
        bill_lines: List[Dict[str, Any]] = []
        for breakdown in self._values_for_keys(payload, {"billBreakdown", "bill_breakdown"}):
            if not isinstance(breakdown, dict):
                continue
            for line in breakdown.get("lineItems") or breakdown.get("line_items") or []:
                if not isinstance(line, dict):
                    continue
                label = self._first(line, "label", "name", "title")
                value = self._first(line, "value", "amount", "displayValue")
                if not label or value is None:
                    continue
                bill_lines.append({
                    "label": str(label),
                    "value": str(value),
                    "amount_minor": self._minor(value),
                })
            if bill_lines:
                break
        if bill_lines:
            summary["bill_lines"] = bill_lines
        if subtotal is None and matches:
            values = []
            for match in matches:
                cart_item = match.get("cart_item") or {}
                price = cart_item.get("price_minor")
                quantity = cart_item.get("quantity")
                if price is None or quantity is None:
                    values = []
                    break
                values.append(int(price) * int(quantity))
            if values:
                summary["subtotal_minor"] = sum(values)
                summary["subtotal_source"] = "line_items"
        return summary

    def _payment_options(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        options: List[Dict[str, Any]] = []
        platforms = payload.get("platforms") if isinstance(payload.get("platforms"), dict) else {}
        for surface, flow in (("mobile", "upi_intent"), ("desktop", "upi_qr")):
            surface_payload = platforms.get(surface) if isinstance(platforms, dict) else None
            methods = surface_payload.get("methods") if isinstance(surface_payload, dict) else []
            for value in methods if isinstance(methods, list) else []:
                if not isinstance(value, dict):
                    continue
                identifier = self._first(value, "id", "method", "paymentMethod")
                if not identifier or value.get("enabled") is False:
                    continue
                options.append(
                    {
                        "id": str(identifier),
                        "label": self._payment_label(
                            identifier,
                            self._first(value, "label", "name", "title"),
                        ),
                        "kind": "upi",
                        "provider_value": str(identifier),
                        "flow": flow,
                    }
                )

        values: List[Any] = []
        values.extend(self._values_for_keys(payload, {
            "allMethods", "availablePaymentMethods", "paymentMethods", "payment_methods",
        }))
        cod = payload.get("cod")
        if isinstance(cod, dict):
            if cod.get("available") is True or cod.get("enabled") is True:
                values.append({**cod, "id": self._first(cod, "id") or "COD"})
        elif cod:
            values.append(cod)
        swiggy_money = payload.get("swiggyMoney") or payload.get("swiggy_money")
        if isinstance(swiggy_money, dict):
            if swiggy_money.get("available") is True or swiggy_money.get("enabled") is True:
                values.append({
                    **swiggy_money,
                    "id": self._first(swiggy_money, "id") or "SwiggyPay",
                })
        elif swiggy_money:
            values.append(swiggy_money)
        flattened = [child for value in values for child in (value if isinstance(value, list) else [value])]
        for value in flattened:
            if isinstance(value, str):
                identifier = value
                label = value
            elif isinstance(value, dict):
                identifier = self._first(value, "id", "method", "paymentMethod", "type", "name")
                label = self._first(value, "displayName", "label", "title", "name", "method", "type") or identifier
                if value.get("enabled") is False or value.get("available") is False:
                    continue
            else:
                continue
            kind_hint = str(value.get("kind") or "") if isinstance(value, dict) else ""
            text = f"{identifier} {label} {kind_hint}".lower()
            known_upi_identifiers = {
                "gpay://upi/",
                "phonepe://",
                "paytmmp://",
                "bhim://upi/",
                "credpay://upi/",
                "super://",
                "fpupi://",
                "paywithqr",
            }
            kind = (
                "swiggy_money"
                if any(term in text for term in ("swiggypay", "swiggy money"))
                else
                "upi"
                if str(identifier).casefold() in known_upi_identifiers
                or any(term in text for term in ("upi", "paywithqr"))
                or kind_hint.casefold() in {"qr", "intent"}
                else "cod"
                if any(term in text for term in ("cod", "cash"))
                else "unsupported"
            )
            if kind == "unsupported" or not identifier:
                continue
            options.append(
                {
                    "id": str(identifier),
                    "label": self._payment_label(identifier, label),
                    "kind": kind,
                    "provider_value": "SwiggyPay" if kind == "swiggy_money" else str(identifier),
                    "flow": (
                        "upi_qr"
                        if kind == "upi" and ("paywithqr" in text or kind_hint.casefold() == "qr")
                        else "upi_intent"
                        if kind == "upi"
                        else "wallet"
                        if kind == "swiggy_money"
                        else "cash"
                    ),
                }
            )
        deduped: Dict[str, Dict[str, Any]] = {}
        for option in options:
            key = f"{option['id']}:{option.get('flow', '')}"
            deduped[key] = option
        return list(deduped.values())

    @staticmethod
    def _payment_label(identifier: Any, provider_label: Any = None) -> str:
        """Present provider payment identifiers without changing their submitted value."""
        raw_identifier = str(identifier or "").strip()
        raw_label = str(provider_label or "").strip()
        labels = {
            "gpay://upi/": "Google Pay",
            "phonepe://": "PhonePe",
            "paytmmp://": "Paytm",
            "bhim://upi/": "BHIM",
            "credpay://upi/": "CRED Pay",
            "super://": "super.money",
            "fpupi://": "Flipkart UPI",
            "paywithqr": "Scan QR with any UPI app",
            "cash": "Cash on delivery",
            "cod": "Cash on delivery",
            "swiggypay": "Swiggy Money",
        }
        friendly = labels.get(raw_identifier.casefold())
        if friendly:
            return friendly
        if raw_label and raw_label.casefold() != raw_identifier.casefold():
            return raw_label
        return raw_label or raw_identifier or "Payment method"

    async def _order_history_after_ambiguous_failure(self) -> List[Dict[str, Any]]:
        try:
            client = self._client_for_request()
            async with client.session() as session:
                tools, _ = await self._validated_tools(client, session, set())
                if "get_orders" not in tools:
                    return []
                payload = self._unwrap(await client.call_tool(session, "get_orders", {}))
                return self._normalize_order_results(payload)
        except Exception:
            return []

    def _normalize_order_results(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        # Checkout may split one cart across stores. Preserve every provider
        # result, including a failed store result that has no order ID.
        order_lists = self._lists_for_keys(payload, {"orders", "orderResults", "order_results"})
        if order_lists:
            for value in order_lists[0]:
                if not isinstance(value, dict):
                    continue
                order_id = self._first(value, "orderId", "order_id")
                error = self._first(value, "error", "errorMessage", "error_message")
                results.append({
                    "order_id": str(order_id) if order_id else None,
                    "status": str(
                        self._first(value, "status", "orderStatus", "order_status")
                        or ("failed" if error else "unknown")
                    ),
                    "message": str(
                        self._first(value, "message", "description") or error or ""
                    ),
                })
            return results

        for value in self._all_objects(payload):
            order_id = self._first(value, "orderId", "order_id")
            if order_id:
                results.append(
                    {
                        "order_id": str(order_id),
                        "status": str(self._first(value, "status", "orderStatus") or "unknown"),
                        "message": str(
                            self._first(value, "message", "description", "error") or ""
                        ),
                    }
                )
        return list({result["order_id"]: result for result in results}.values())

    @staticmethod
    def _safe_alternatives(alternatives: Any) -> List[Any]:
        """Keep agent reasoning but never expose unconfirmed candidate prices."""
        if not isinstance(alternatives, list):
            return []
        safe: List[Any] = []
        for alternative in alternatives:
            if not isinstance(alternative, dict):
                safe.append(alternative)
                continue
            safe.append({
                key: value
                for key, value in alternative.items()
                if "price" not in str(key).casefold()
                and str(key).casefold() not in {"mrp", "amount", "value"}
            })
        return safe

    def _mark_401(self, exc: Exception) -> None:
        text = str(exc).lower()
        if "401" in text or "unauthorized" in text:
            update_provider_connection_status(
                self.provider_id,
                self.environment,
                "reconnect_required",
                "provider_unauthorized",
            )

    def _error(self, code: str, message: str) -> Dict[str, Any]:
        return {
            "status": "error",
            "provider": self.provider_id,
            "provider_label": "Swiggy Instamart",
            "code": code,
            "message": message,
        }

    @staticmethod
    def _empty_summary() -> Dict[str, Any]:
        return {
            "currency": "INR",
            "subtotal_minor": None,
            "discount_minor": None,
            "fees": [],
            "total_minor": None,
            "total_source": "unavailable",
            "total_notice": "No confirmed provider cart is available.",
        }

    def _all_objects(self, value: Any) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        if isinstance(value, dict):
            found.append(value)
            for child in value.values():
                found.extend(self._all_objects(child))
        elif isinstance(value, list):
            for child in value:
                found.extend(self._all_objects(child))
        return found

    def _lists_for_keys(self, value: Any, keys: set[str]) -> List[List[Any]]:
        found = []
        if isinstance(value, dict):
            for key, child in value.items():
                if key in keys and isinstance(child, list):
                    found.append(child)
                found.extend(self._lists_for_keys(child, keys))
        elif isinstance(value, list):
            for child in value:
                found.extend(self._lists_for_keys(child, keys))
        return found

    def _values_for_keys(self, value: Any, keys: set[str]) -> List[Any]:
        found = []
        if isinstance(value, dict):
            for key, child in value.items():
                if key in keys:
                    found.append(child)
                found.extend(self._values_for_keys(child, keys))
        elif isinstance(value, list):
            for child in value:
                found.extend(self._values_for_keys(child, keys))
        return found

    def _find_values(self, value: Any, keys: set[str]) -> List[Any]:
        return self._values_for_keys(value, keys)

    @staticmethod
    def _first(value: Dict[str, Any], *keys: str) -> Any:
        for key in keys:
            if value.get(key) is not None:
                return value[key]
        return None

    def _first_minor(self, values: Iterable[Dict[str, Any]], *keys: str) -> int | None:
        for value in values:
            raw = self._first(value, *keys)
            minor = self._minor(raw)
            if minor is not None:
                return minor
        return None

    @staticmethod
    def _minor(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, dict):
            for key in ("amount", "value", "price"):
                if key in value:
                    value = value[key]
                    break
        # Never concatenate multiple numbers from display copy such as
        # "₹70 MRP ₹175". An ambiguous display string is unavailable, not 70175.
        matches = re.findall(r"-?\d[\d,]*(?:\.\d+)?", str(value))
        if len(matches) != 1:
            return None
        text = matches[0].replace(",", "")
        try:
            return int((Decimal(text) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except (InvalidOperation, ValueError):
            return None
