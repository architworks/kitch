import unittest
from datetime import date
from types import SimpleNamespace

from app.chat_steps import ChatStepTracker, observe_step_event, step_label

TODAY = date(2026, 11, 12)  # a Thursday


class StepLabelTests(unittest.TestCase):
    def test_kitchen_voice_lines_name_what_they_act_on(self):
        self.assertEqual(step_label("get_pantry_state_tool", {}), "Checking the pantry")
        self.assertEqual(
            step_label("get_meal_schedule_tool", {"start_date": "2026-11-13", "end_date": "2026-11-13"}, TODAY),
            "Reading tomorrow’s plan",
        )
        self.assertEqual(
            step_label("get_meal_schedule_tool", {"start_date": "2026-11-12", "end_date": "2026-11-18"}, TODAY),
            "Reading this week’s plan",
        )
        self.assertEqual(
            step_label("update_dated_meals_tool", {"edits": [
                {"plan_date": "2026-11-14", "meal_slot": "Dinner", "meal_name": "matar paneer"},
            ]}, TODAY),
            "Writing matar paneer into Saturday’s dinner",
        )
        self.assertEqual(step_label("search_products", {"query": "paneer"}), "Looking up paneer on Instamart")
        self.assertEqual(
            step_label("update_cart", {"items": [{}, {}]}), "Putting 2 items in the Instamart basket",
        )
        self.assertEqual(
            step_label("configure_instamart_review_tool", {"address": "Home"}), "Choosing Home for delivery",
        )

    def test_small_steps_and_wrappers_are_not_shown(self):
        for name in (
            "get_current_datetime", "transfer_to_agent", "instamart_conversation_tool",
            "chef_planner", "finish_task",
        ):
            self.assertIsNone(step_label(name, {}))

    def test_unknown_tools_get_an_honest_generic_line(self):
        self.assertEqual(step_label("get_something_new", {}), "Looking something up")
        self.assertEqual(step_label("do_something_new", {}), "Working on it")

    def test_long_subjects_are_shortened(self):
        label = step_label("search_products", {"query": "x" * 200})
        self.assertLess(len(label), 80)


class TrackerTests(unittest.TestCase):
    @staticmethod
    def _event(call=None, result=None):
        part = SimpleNamespace(function_call=call, function_response=result)
        return SimpleNamespace(content=SimpleNamespace(parts=[part]))

    def test_observing_without_a_streamed_turn_does_nothing(self):
        observe_step_event(self._event(call=SimpleNamespace(id="a", name="get_cart", args={})))

    def test_nested_calls_count_tool_time_once_and_a_broken_sink_is_ignored(self):
        def sink(_):
            raise RuntimeError("stream closed")

        tracker = ChatStepTracker(sink)
        tracker.observe(self._event(call=SimpleNamespace(id="w", name="instamart_conversation_tool", args={})))
        tracker.observe(self._event(call=SimpleNamespace(id="n", name="get_cart", args={})))
        tracker.observe(self._event(result=SimpleNamespace(id="n", response={})))
        tracker.observe(self._event(result=SimpleNamespace(id="w", response={})))
        timing = tracker.timing()
        self.assertEqual(timing["tool_calls"], 2)
        self.assertEqual(timing["shown_steps"], 1)
        self.assertLessEqual(timing["tool_ms"], timing["total_ms"])


if __name__ == "__main__":
    unittest.main()


class LeaseReleaseRetryTests(unittest.TestCase):
    def _release_with(self, outcomes):
        import httpx
        from unittest.mock import MagicMock, patch
        from app import supabase_client

        calls = []

        def execute():
            calls.append(1)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return MagicMock(data=outcome)

        client = MagicMock()
        client.rpc.return_value.execute.side_effect = execute
        with patch.object(supabase_client, "supabase", client), patch.object(
            supabase_client, "get_household_profile_id", return_value="profile-1",
        ):
            result = supabase_client.release_provider_checkout_operation("op", "swiggy_instamart", "prod")
        return result, len(calls), httpx

    def test_a_dropped_connection_is_retried_once(self):
        import httpx
        result, calls, _ = self._release_with([httpx.RemoteProtocolError("Server disconnected"), True])
        self.assertTrue(result)
        self.assertEqual(calls, 2)

    def test_a_second_drop_still_fails(self):
        import httpx
        from app.persistence import PersistenceError
        with self.assertRaises(PersistenceError):
            self._release_with([httpx.RemoteProtocolError("x"), httpx.RemoteProtocolError("y")])
