from unittest import TestCase
from .assistant_draft import DraftState, Reservation, transition_draft
from .assistant_deepseek import ALLOWED_TOOLS
from .assistant_turn import normalize_decision


class IncrementalProtocolTests(TestCase):
    def test_incremental_commands_preserve_old_facts_and_reset_is_explicit(self):
        draft = DraftState(candidate_codes=('A', 'B'), must_visit_codes=('A',),
                           excluded_codes=('X',), reservations=(Reservation('B'),))
        added = transition_draft(draft, add_candidates=['C'], add_must_visit=['C']).state
        self.assertEqual(added.candidate_codes, ('A', 'B', 'C'))
        self.assertEqual(added.must_visit_codes, ('A', 'C'))
        self.assertEqual(added.reservations, (Reservation('B'),))
        removed = transition_draft(added, remove_candidates=['C'], remove_must_visit=['A']).state
        self.assertEqual(removed.candidate_codes, ('A', 'B'))
        self.assertEqual(removed.must_visit_codes, ())
        reset = transition_draft(added, replace_candidates=['C']).state
        self.assertEqual(reset.candidate_codes, ('C',))
        self.assertEqual(reset.must_visit_codes, ('C',))
        self.assertEqual(reset.reservations, ())
        self.assertEqual(reset.excluded_codes, ('X',))

    def test_only_one_planning_tool_and_no_snapshot_fields(self):
        self.assertEqual(set(ALLOWED_TOOLS), {'update_plan', 'chat', 'find_places', 'find_trips',
            'use_saved_places', 'adjust_remaining', 'open_publish_preview'})
        fields = ALLOWED_TOOLS['update_plan']
        for field in ('add_candidates', 'remove_candidates', 'replace_candidates', 'add_must_visit',
                      'remove_must_visit', 'exclude_places', 'restore_places',
                      'confirm_reservations', 'cancel_reservations'):
            self.assertIn(field, fields)
        self.assertNotIn('candidate_codes', fields)
        result = normalize_decision({'tool': 'update_plan', 'arguments': {'add_candidates': ['A']}},
                                    message='去A', context={})
        self.assertEqual(result['tool'], 'update_plan')
        self.assertEqual(result['arguments']['add_candidates'], ['A'])

    def test_reservation_code_and_date_commands_preserve_unmentioned_pending_bookings(self):
        draft = DraftState(trip_mode="multiday", departure_date="2026-11-28", return_date="2026-11-30",
                           candidate_codes=("A", "B"), reservations=(Reservation("A"),))
        result = transition_draft(draft, confirm_reservations=["2026-11-29 B"]).state
        self.assertEqual(result.reservations, (Reservation("A"), Reservation("B", "2026-11-29")))
        result = transition_draft(result, confirm_reservations=["B"], cancel_reservations=["A"]).state
        self.assertEqual(result.reservations, (Reservation("B", "2026-11-29"),))
        result = transition_draft(result, cancel_reservations=["2026-11-29 B"]).state
        self.assertEqual(result.reservations, ())
        single = transition_draft(DraftState(departure_date="2026-11-28", candidate_codes=("A",)),
                                  confirm_reservations=["A"]).state
        self.assertEqual(single.reservations, (Reservation("A", "2026-11-28"),))

    def test_state_machine_alone_selects_mode_and_explicit_single_wins(self):
        for patch in ({"return_date": "2026-11-30"}, {"lodging_code": "START"},
                      {"daily_depart": "09:00"}, {"daily_deadline": "18:00"}):
            with self.subTest(patch=patch):
                multi = transition_draft(DraftState(), patch).state
                self.assertEqual(multi.trip_mode, "multiday")
                kept = transition_draft(multi, {"budget_yuan": "200"}).state
                self.assertEqual(kept.trip_mode, "multiday")
                single = transition_draft(kept, {"trip_mode": "single", **patch}).state
                self.assertEqual(single.trip_mode, "single")
                self.assertEqual(single.return_date, "")
                self.assertEqual(single.lodging_code, "")

    def test_exclusion_wins_restoration_and_addition_and_empty_reset_clears_dependents(self):
        draft = DraftState(candidate_codes=("A",), must_visit_codes=("A",),
                           reservations=(Reservation("A"),), excluded_codes=("X",))
        result = transition_draft(draft, restore_places=["X"], exclude_places=["X"],
                                  add_candidates=["X"]).state
        self.assertEqual(result.candidate_codes, ("A",))
        self.assertEqual(result.excluded_codes, ("X",))
        result = transition_draft(result, restore_places=["X"]).state
        self.assertEqual(result.candidate_codes, ("A", "X"))
        self.assertEqual(result.excluded_codes, ())
        result = transition_draft(result, replace_candidates=[]).state
        self.assertEqual(result.candidate_codes, ())
        self.assertEqual(result.must_visit_codes, ())
        self.assertEqual(result.reservations, ())


from django.test import TestCase as DatabaseTestCase
from django.urls import reverse
from .test_realdata_business import V8ImportedCatalogMixin, ORIGIN
from .test_assistant import DeepSeekAssistantTests


class IncrementalHttpTests(V8ImportedCatalogMixin, DatabaseTestCase):
    send_model = DeepSeekAssistantTests.send_model

    def test_same_draft_add_remove_reset_and_booking_commands_reach_next_request(self):
        a, b, c = "CS-REAL-04", "CS-REAL-22", "CS-REAL-32"
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "28号到30号去湖南省博物馆和地质博物馆，省博必去，两个都预约了", [("update_plan", {
                "departure_date": "2026-11-28", "return_date": "2026-11-30", "lodging_code": ORIGIN,
                "add_candidates": [a, b], "add_must_visit": [a], "confirm_reservations": [a, b]})])
        page = self.send_model(page, "再加烈士公园，地质博物馆必去，省博28号约好了", [("update_plan", {
            "add_candidates": [c], "add_must_visit": [b], "confirm_reservations": [f"2026-11-28 {a}"]})])
        draft = self.client.session["itinerary_assistant_new"]["draft"]
        self.assertEqual(draft["candidate_codes"], [a, b, c])
        self.assertEqual(draft["must_visit_codes"], [a, b])
        self.assertEqual(draft["reservations"], [{"code": b, "day": None}, {"code": a, "day": "2026-11-28"}])
        page = self.send_model(page, "省博不必去，地质博物馆取消预约，移除烈士公园", [("update_plan", {
            "remove_must_visit": [a], "remove_candidates": [c], "cancel_reservations": [b]})])
        self.assertEqual(page.context["values"]["candidate_codes"], [a, b])
        self.assertEqual(page.context["values"]["must_visit_codes"], [b])
        page = self.send_model(page, "只去烈士公园，其他不要", [("update_plan", {"replace_candidates": [c]})])
        draft = self.client.session["itinerary_assistant_new"]["draft"]
        self.assertEqual(draft["candidate_codes"], [c])
        self.assertEqual(draft["must_visit_codes"], [])
        self.assertEqual(draft["reservations"], [])
        page = self.send_model(page, "改成单日28号，预算100元", [("update_plan", {
            "trip_mode": "single", "trip_date": "2026-11-28", "budget_yuan": "100"})])
        self.assertIsNone(page.context["multiday"])
        page = self.send_model(page, "继续聊聊", [("chat", {"reply": "可以聊聊参观偏好。"})])
        import json
        frame = json.loads(self.last_transport.calls[0]["payload"]["messages"][0]["content"].split("当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["conditions"]["candidate_codes"], [c])
        self.assertNotIn("must_visit_codes", frame["conditions"])
        self.assertNotIn("multiday", frame)
