"""The Instamart cart lives at one address, and chat and the app agree on it."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.checkout_drafts import _order_blockers, has_cart_review  # noqa: E402
from app.commerce_policy import CommerceRunCapture  # noqa: E402
from app.grocery_checkout import GroceryCheckoutService  # noqa: E402
from app.providers.base import ProviderOperationError  # noqa: E402
from app.providers.instamart import InstamartProviderAdapter  # noqa: E402


ADDRESSES = {"addresses": [
    {"id": "work-1", "label": "Work", "address": "Tech park, Pune"},
    {"id": "priya-2", "label": "Priya", "category": "Home", "address": "Flat 12, Pune"},
    {"id": "homejpr-3", "label": "Home jpr", "category": "Other", "address": "House 4, Jaipur"},
    {"id": "jpr-4", "label": "Parents Jpr", "category": "Home", "address": "House 4, Park Road, Jaipur"},
]}


class FakeRegistry:
    def __init__(self, adapter):
        self.adapter = adapter

    def get(self, _provider_id):
        return self.adapter


def adapter(**overrides):
    return SimpleNamespace(
        descriptor=lambda: SimpleNamespace(environment="production", label="Swiggy Instamart"),
        list_addresses=AsyncMock(return_value=ADDRESSES),
        **overrides,
    )


def service(provider_adapter, agent=None):
    return GroceryCheckoutService(
        registry=FakeRegistry(provider_adapter),
        cart_mapper=AsyncMock(side_effect=lambda items: items),
        instamart_agent=agent,
    )


def review_row(address="work-1", native_ids=None):
    return {
        "id": "draft-1",
        "provider": "swiggy_instamart",
        "provider_environment": "production",
        "status": "ready",
        "selected_address_id": address,
        "selected_native_item_ids": native_ids or [],
        "native_items": [{"id": i, "name": "Milk"} for i in (native_ids or [])],
        "matched_items": [],
        "checkout_context": {"extra_provider_items": [{"spin_id": "maggi", "sku_id": "m1", "name": "Maggi"}]},
        "provider_cart": {"items": [{"spin_id": "maggi", "sku_id": "m1", "name": "Maggi", "quantity": 2}]},
    }


class AddressMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_tag_wins_over_partial_matches(self):
        resolved = await service(adapter()).resolve_address_query(adapter(), "swiggy_instamart", "parents JPR")
        self.assertEqual(resolved, "jpr-4")

    async def test_category_shared_by_two_addresses_asks_which(self):
        with self.assertRaises(ProviderOperationError) as caught:
            await service(adapter()).resolve_address_query(adapter(), "swiggy_instamart", "home")
        self.assertEqual(caught.exception.code, "provider_address_ambiguous")
        self.assertIn("Priya (Home)", caught.exception.message)
        self.assertIn("Parents Jpr (Home)", caught.exception.message)

    async def test_unknown_words_list_the_saved_addresses(self):
        with self.assertRaises(ProviderOperationError) as caught:
            await service(adapter()).resolve_address_query(adapter(), "swiggy_instamart", "mumbai")
        self.assertEqual(caught.exception.code, "provider_address_not_found")
        self.assertIn("Parents Jpr", caught.exception.message)

    async def test_no_words_means_no_change(self):
        provider = adapter()
        self.assertEqual(await service(provider).resolve_address_query(provider, "swiggy_instamart", ""), "")
        provider.list_addresses.assert_not_awaited()


class ChatAtAnotherAddressTests(unittest.IsolatedAsyncioTestCase):
    async def test_cart_moves_before_the_request_runs_at_the_named_address(self):
        provider = adapter()
        helper = SimpleNamespace(converse=AsyncMock(return_value=SimpleNamespace(
            capture=CommerceRunCapture(), final_text="Added milk.",
        )))
        checkout = service(provider, helper)
        checkout.sync = AsyncMock(return_value={"status": "success", "review": {}})
        checkout.revalidate = AsyncMock(return_value={"draft": {"selected_address_id": "jpr-4"}})
        with (
            patch("app.grocery_checkout.get_provider_checkout_draft", return_value=review_row()),
            patch("app.grocery_checkout.claim_provider_checkout_operation", return_value=True),
            patch("app.grocery_checkout.release_provider_checkout_operation", return_value=True),
        ):
            result = await checkout.converse_with_instamart("add milk", address_query="Parents Jpr")

        move = checkout.sync.await_args.args[1]
        self.assertEqual(move["selected_address_id"], "jpr-4")
        self.assertEqual(move["list_items"], "none")
        self.assertEqual(helper.converse.await_args.kwargs["selected_address_id"], "jpr-4")
        self.assertEqual(result["selected_address_id"], "jpr-4")
        self.assertEqual(result["ui_action"], "UPDATE_PROVIDER_CART")

    async def test_same_address_does_not_move_the_cart(self):
        provider = adapter()
        helper = SimpleNamespace(converse=AsyncMock(return_value=SimpleNamespace(
            capture=CommerceRunCapture(), final_text="Here is your cart.",
        )))
        checkout = service(provider, helper)
        checkout.sync = AsyncMock()
        with (
            patch("app.grocery_checkout.get_provider_checkout_draft", return_value=review_row("jpr-4")),
            patch("app.grocery_checkout.claim_provider_checkout_operation", return_value=True),
            patch("app.grocery_checkout.release_provider_checkout_operation", return_value=True),
        ):
            await checkout.converse_with_instamart("what's in my cart", address_query="Parents Jpr")
        checkout.sync.assert_not_awaited()

    async def test_a_cart_built_only_through_chat_gets_a_review_at_the_address_used(self):
        capture = CommerceRunCapture()
        capture.record_tool_arguments("update_cart", {"selectedAddressId": "jpr-4", "items": []})
        capture.record_tool_result("update_cart", {"success": True})
        live = {
            "status": "success",
            "items": [],
            "store_context": {"status": "ready"},
            "checkout_context": {"extra_provider_items": [{"spin_id": "milk", "sku_id": "x"}]},
            "cart_summary": {"total_minor": 3000},
            "payment_options": [{"id": "Cash"}],
        }
        provider = adapter(revalidate_cart=AsyncMock(return_value=live))
        helper = SimpleNamespace(converse=AsyncMock(return_value=SimpleNamespace(
            capture=capture, final_text="Added milk.",
        )))
        checkout = service(provider, helper)
        with (
            patch("app.grocery_checkout.get_provider_checkout_draft", return_value=None),
            patch("app.grocery_checkout.claim_provider_checkout_operation", return_value=True),
            patch("app.grocery_checkout.release_provider_checkout_operation", return_value=True),
            patch("app.grocery_checkout.save_initial_draft", return_value={"selected_address_id": "jpr-4"}) as save,
        ):
            result = await checkout.converse_with_instamart("add milk to my Instamart cart")

        self.assertEqual(provider.revalidate_cart.await_args.args[0]["selected_address_id"], "jpr-4")
        self.assertEqual(save.call_args.args[0], [])
        self.assertEqual(save.call_args.args[3], "jpr-4")
        self.assertEqual(result["review"], {"selected_address_id": "jpr-4"})


class CartReviewRulesTests(unittest.TestCase):
    def test_a_review_of_direct_lines_only_is_a_review(self):
        self.assertTrue(has_cart_review(review_row()))
        self.assertFalse(has_cart_review({"selected_address_id": "work-1"}))
        self.assertFalse(has_cart_review(None))

    def test_direct_lines_alone_are_orderable(self):
        result = {
            "items": [],
            "checkout_context": {"extra_provider_items": [{"spin_id": "maggi"}]},
            "store_context": {"status": "ready"},
            "cart_summary": {"total_minor": 2800},
            "payment_options": [{"id": "Cash"}],
        }
        self.assertEqual(_order_blockers([], result, "Swiggy Instamart"), [])
        result["checkout_context"] = {}
        self.assertIn("nothing orderable", _order_blockers([], result, "Swiggy Instamart")[0])


class OutOfStockCartTests(unittest.TestCase):
    OUT_OF_STOCK = {
        "content": [{"type": "text", "text": "All items in your cart are currently out of stock.\nReport ID: X"}],
        "structuredContent": {"success": False, "error": {"message": "All items in your cart are currently out of stock."}},
        "isError": True,
    }

    def test_out_of_stock_cart_reads_as_empty_not_as_a_rejection(self):
        provider = InstamartProviderAdapter(oauth=SimpleNamespace(environment="staging"))
        self.assertEqual(provider._unwrap_cart(self.OUT_OF_STOCK)["items"], [])

    def test_other_failures_still_raise(self):
        provider = InstamartProviderAdapter(oauth=SimpleNamespace(environment="staging"))
        with self.assertRaises(ProviderOperationError):
            provider._unwrap_cart({"success": False, "message": "Session expired"})

    def test_sync_result_for_an_out_of_stock_cart_is_blocked_not_an_error(self):
        provider = InstamartProviderAdapter(oauth=SimpleNamespace(environment="staging"))
        capture = CommerceRunCapture()
        capture.record_tool_result("update_cart", {"success": True})
        capture.record_tool_result("get_cart", self.OUT_OF_STOCK)
        capture.structured_result = {"matches": [], "unresolved_items": []}
        result = provider.confirmed_agent_result([{"id": 1, "name": "Milk"}], "jpr-4", capture)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["unavailable_items"][0]["name"], "Milk")


if __name__ == "__main__":
    unittest.main()
