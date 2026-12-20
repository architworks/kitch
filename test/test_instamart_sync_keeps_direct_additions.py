"""Send rebuilds only the lines it built last time and keeps the rest."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.agent.instamart_cart_agent import (  # noqa: E402
    _kitch_line_ids,
    read_scoped_native_cart_tool,
)
from app.commerce_policy import (  # noqa: E402
    CommercePermission,
    CommerceRunCapture,
    commerce_request_context,
)


class SyncKeepsDirectAdditionsTests(unittest.TestCase):
    def test_previous_review_names_only_lines_built_from_the_list(self):
        review = {
            "selected_address_id": "home-1",
            "matched_items": [
                {"cart_item": {"spin_id": "milk-spin", "sku_id": "milk-sku"}},
                {"matched_product": {"spinId": "eggs-spin", "skuId": "eggs-sku"}},
                {"cart_item": {"name": "no ids"}},
            ],
        }
        self.assertEqual(_kitch_line_ids(review), [
            {"spin_id": "milk-spin", "sku_id": "milk-sku"},
            {"spin_id": "eggs-spin", "sku_id": "eggs-sku"},
        ])
        self.assertEqual(_kitch_line_ids(None), [])

    def test_agent_sees_the_lines_to_rebuild_and_an_address_change(self):
        capture = CommerceRunCapture(
            native_items=[{"id": 1, "name": "Milk"}],
            selected_address_id="office-2",
            kitch_line_ids=[{"spin_id": "milk-spin", "sku_id": "milk-sku"}],
            previous_address_id="home-1",
        )
        with commerce_request_context(
            source="ui_sync",
            permissions={CommercePermission.READ},
            operation_id="test",
            capture=capture,
        ):
            scoped = read_scoped_native_cart_tool()
        self.assertEqual(scoped["kitch_line_ids"], [{"spin_id": "milk-spin", "sku_id": "milk-sku"}])
        self.assertTrue(scoped["address_changed"])
        self.assertEqual(scoped["selected_address_id"], "office-2")

    def test_same_address_is_not_an_address_change(self):
        capture = CommerceRunCapture(selected_address_id="home-1", previous_address_id="home-1")
        with commerce_request_context(
            source="ui_sync",
            permissions={CommercePermission.READ},
            operation_id="test",
            capture=capture,
        ):
            self.assertFalse(read_scoped_native_cart_tool()["address_changed"])


if __name__ == "__main__":
    unittest.main()
