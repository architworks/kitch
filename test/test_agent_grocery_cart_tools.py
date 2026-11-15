"""Focused tests for chat-owned native cart changes and Instamart sync routing."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

os.environ["SUPABASE_URL"] = "https://example.supabase.co"
os.environ["SUPABASE_SECRET_KEY"] = "sb_secret_unit_test_credential_value"
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["SUPABASE_KEY"] = ""

from app.agent import tools  # noqa: E402
from app.providers.base import ProviderOperationError  # noqa: E402


class NativeGroceryCartMutationTests(unittest.TestCase):
    def test_grocery_agent_distinguishes_stocked_items_from_direct_cart_edits(self):
        from app.agent.core import KITCH_STATIC_INSTRUCTION as instruction

        self.assertIn("already at home is a pantry fact, not a list edit", instruction)
        self.assertIn("Do not turn 'we have eggs' into removing eggs from the list", instruction)

    def test_add_creates_a_manual_standalone_row(self):
        saved = {
            "id": "chocolate-1",
            "name": "Dairy Milk chocolate",
            "amount": 1.0,
            "unit": "bar",
            "category": "Snacks",
            "source": "manual",
        }
        changes = [
            {
                "action": "add",
                "name": "Dairy Milk chocolate",
                "amount": 1,
                "unit": "bar",
                "category": "Snacks",
            }
        ]
        with patch.object(
            tools,
            "db_apply_native_grocery_cart_changes",
            return_value=[saved],
        ) as apply:
            result = tools.modify_native_grocery_cart_tool([
                changes[0]
            ])

        self.assertEqual(result["status"], "success")
        self.assertFalse(result["provider_cart_changed"])
        self.assertEqual(result["grocery_cart"], [saved])
        apply.assert_called_once_with(changes)

    def test_multiple_changes_are_sent_to_one_atomic_persistence_call(self):
        changes = [
            {"action": "add", "name": "Eggs", "amount": 6, "unit": "piece"},
            {"action": "remove", "item_id": "00000000-0000-0000-0000-000000000001"},
        ]
        with patch.object(
            tools,
            "db_apply_native_grocery_cart_changes",
            return_value=[],
        ) as apply:
            result = tools.modify_native_grocery_cart_tool(changes)

        self.assertEqual(result["status"], "success")
        self.assertIn("atomically", result["message"])
        apply.assert_called_once_with(changes)

    def test_invalid_change_collection_never_calls_persistence(self):
        with patch.object(tools, "db_apply_native_grocery_cart_changes") as apply:
            result = tools.modify_native_grocery_cart_tool(["not-an-object"])

        self.assertEqual(result["status"], "error")
        apply.assert_not_called()

    def test_missing_named_row_returns_recoverable_error_before_rpc(self):
        with (
            patch.object(tools, "db_get_grocery_cart", return_value=[]),
            patch.object(tools, "db_apply_native_grocery_cart_changes") as apply,
        ):
            result = tools.modify_native_grocery_cart_tool([
                {"action": "remove", "name": "Eggs"}
            ])

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "native_cart_item_not_found")
        self.assertIn("reconcile the cart from pantry state", result["message"])
        apply.assert_not_called()


class ProviderChatSyncToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_checkout_request_is_refused_without_touching_any_cart(self):
        service = AsyncMock()
        fake_main = ModuleType("app.main")
        fake_main.grocery_checkout_service = service

        with patch.dict(sys.modules, {"app.main": fake_main}):
            result = await tools.sync_provider_cart_tool(
                user_request="Place my Instamart order now",
                provider="swiggy_instamart",
                native_cart_changes=[{"action": "add", "name": "Milk", "amount": 1}],
            )

        service.sync_from_chat.assert_not_awaited()
        self.assertEqual(result["code"], "ui_checkout_required")
        self.assertFalse(result["native_cart_changed"])
        self.assertFalse(result["provider_cart_changed"])

    async def test_provider_cart_read_accepts_natural_provider_name(self):
        service = AsyncMock()
        service.read_cart_from_chat.return_value = {
            "status": "success",
            "provider": "swiggy_instamart",
            "items": [{"name": "Eggs", "quantity": 1}],
            "cart_summary": {"total": {"display": "₹120.00"}},
        }
        fake_main = ModuleType("app.main")
        fake_main.grocery_checkout_service = service

        with patch.dict(sys.modules, {"app.main": fake_main}):
            result = await tools.get_provider_cart_tool("Instamart")

        service.read_cart_from_chat.assert_awaited_once_with(
            provider_id="Instamart",
        )
        self.assertEqual(result["provider"], "swiggy_instamart")
        self.assertEqual(result["cart_summary"]["total"]["display"], "₹120.00")

    async def test_disconnected_provider_is_a_tool_result_not_a_chat_exception(self):
        service = AsyncMock()
        service.read_cart_from_chat.side_effect = ProviderOperationError(
            provider="swiggy_instamart",
            operation="read_cart",
            code="provider_not_connected",
            message="Connect a household Swiggy account to use Instamart.",
            status_code=401,
        )
        fake_main = ModuleType("app.main")
        fake_main.grocery_checkout_service = service

        with patch.dict(sys.modules, {"app.main": fake_main}):
            result = await tools.get_provider_cart_tool("Instamart")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "provider_not_connected")
        self.assertEqual(result["provider"], "swiggy_instamart")
        self.assertIn("Connect a household Swiggy account", result["message"])

    async def test_combined_request_mutates_native_cart_before_existing_sync_path(self):
        service = AsyncMock()
        service.sync_from_chat.return_value = {
            "status": "success",
            "native_cart_changed": True,
            "address_selection": "last_selected",
            "review": {
                "matched_items": [{"native_item": {"id": "chocolate-1"}}],
                "unavailable_items": [],
                "selected_address_id": "address-1",
                "message": "Instamart cart confirmed.",
            },
        }
        fake_main = ModuleType("app.main")
        fake_main.grocery_checkout_service = service
        changes = [{
            "action": "add",
            "name": "Dairy Milk chocolate",
            "amount": 1,
            "unit": "bar",
        }]

        with patch.dict(sys.modules, {"app.main": fake_main}):
            result = await tools.sync_provider_cart_tool(
                user_request="Add one Dairy Milk chocolate and sync to Instamart",
                provider="swiggy_instamart",
                native_cart_changes=changes,
            )

        service.sync_from_chat.assert_awaited_once_with(
            provider_id="swiggy_instamart",
            cart_item_ids=[],
            selected_address_id="",
            user_instruction="Add one Dairy Milk chocolate and sync to Instamart",
            native_cart_changes=changes,
        )
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["native_cart_changed"])
        self.assertEqual(result["ui_action"], "UPDATE_PROVIDER_CART")

    async def test_native_changes_are_never_applied_inside_the_coordinator_tool(self):
        service = AsyncMock()
        service.sync_from_chat.return_value = {
            "status": "partial",
            "native_cart_changed": True,
            "provider_cart_changed": False,
            "review": None,
            "message": "Native cart updated; provider sync failed.",
        }
        fake_main = ModuleType("app.main")
        fake_main.grocery_checkout_service = service
        changes = [{"action": "remove", "name": "milk"}]
        with patch.dict(sys.modules, {"app.main": fake_main}):
            result = await tools.sync_provider_cart_tool(
                user_request="Remove milk and sync to Instamart",
                provider="swiggy_instamart",
                native_cart_changes=changes,
            )

        service.sync_from_chat.assert_awaited_once_with(
            provider_id="swiggy_instamart",
            cart_item_ids=[],
            selected_address_id="",
            user_instruction="Remove milk and sync to Instamart",
            native_cart_changes=changes,
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["ui_action"], "UPDATE_GROCERY_CART")
        self.assertFalse(result["provider_cart_changed"])


class AgentTopologyContractTests(unittest.TestCase):
    def test_saved_meal_reads_are_not_expanded_into_recommendations(self):
        core = (ROOT / "backend" / "app" / "agent" / "core.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("Give the exact saved meal and do not add", core)

    def test_one_chat_agent_owns_household_tools_and_no_checkout(self):
        from app.agent import core

        names = {getattr(tool, "__name__", "") for tool in core.kitch_agent.tools}
        for expected in (
            "update_dated_meals_tool", "save_recipe_grocery_plan_tool",
            "modify_native_grocery_cart_tool", "patch_pantry_tool", "log_macros_tool",
            "sync_provider_cart_tool", "get_provider_cart_tool", "instamart_conversation_tool",
        ):
            self.assertIn(expected, names)
        self.assertFalse(core.kitch_agent.sub_agents)
        self.assertFalse(any("checkout" in name or "order" in name for name in names))
        self.assertIs(core.app_instance.root_agent, core.kitch_agent)

    def test_prompt_prefix_is_static_and_turn_context_is_dynamic(self):
        from app.agent import core

        self.assertNotIn("{", core.KITCH_STATIC_INSTRUCTION)
        self.assertIn("{saved_meals?}", core.KITCH_TURN_CONTEXT)
        self.assertEqual(core.kitch_agent.static_instruction, core.KITCH_STATIC_INSTRUCTION)

    def test_ordinary_cart_wording_is_not_mistaken_for_checkout(self):
        for request in (
            "Add milk to my Instamart cart so I can order it later",
            "Move my grocery list to Instamart, I'll order this evening",
            "Sync the cart to Instamart and get it ready for checkout",
            "Sync to Instamart; I will complete the order in the app",
            "Remove eggs from the Instamart cart",
        ):
            self.assertFalse(tools.is_order_placement_only(request), request)
        for request in ("Place my Instamart order now", "Checkout", "Pay for it"):
            self.assertTrue(tools.is_order_placement_only(request), request)

    def test_atomic_native_cart_migration_is_backend_only(self):
        migration = (
            ROOT
            / "backend"
            / "database"
            / "migrations"
            / "20260816_atomic_native_grocery_cart_changes.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("BEGIN;", migration)
        self.assertIn("COMMIT;", migration)
        self.assertIn("apply_native_grocery_cart_changes", migration)
        self.assertIn("FROM PUBLIC, anon, authenticated", migration)
        self.assertIn("TO service_role", migration)


if __name__ == "__main__":
    unittest.main()
