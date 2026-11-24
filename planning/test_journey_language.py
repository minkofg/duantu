"""Replays of the exact failed utterances reported by independent live QA."""
from django.test import SimpleTestCase

from .assistant_turn import normalize_decision
from .dates import planning_date
from .errors import InvalidInput
from django.test import TestCase
from django.urls import reverse
from .test_realdata_business import V8ImportedCatalogMixin, ORIGIN
from . import test_assistant as assistant_support


class JourneyLanguageReplayTests(SimpleTestCase):
    def context(self):
        return {"today": "2026-11-14", "conditions": {
            "trip_date": "2026-11-21", "depart": "07:00:00", "deadline": "21:00:00", "budget_yuan": "200",
            "candidate_codes": ["CS-REAL-26", "CS-REAL-32"], "must_visit_codes": ["CS-REAL-26"],
            "reservation_codes": [],
        }, "multiday": {"departure_date": "2026-11-21", "return_date": "2026-11-23",
            "reservation_lines": ["2026-11-22 CS-REAL-26"]},
            "places": [{"code": "CS-REAL-26", "name": "湖南美术馆"}, {"code": "CS-REAL-32", "name": "湖南烈士公园"}]}

    def normalize(self, message, arguments):
        return normalize_decision({"tool": "update_plan", "arguments": arguments},
                                  message=message, context=self.context())["arguments"]

    def test_group_budget_is_not_saved_as_per_person_300(self):
        patch = self.normalize("预算两个人一共300。", {"uncertain_fields": ["budget_yuan"], "budget_yuan": "300", "reply": "两人合计300元"})
        self.assertNotIn("budget_yuan", patch)
        self.assertIn("budget_yuan", patch["uncertain_fields"])
        patch = self.normalize("两个人出游，单人预算150元。", {"budget_yuan": "150", "reply": "单人门票150元"})
        self.assertEqual(patch["budget_yuan"], "150")

    def test_departure_correction_accepts_the_model_proposal(self):
        patch = self.normalize("不是七点，是八点，其他照旧。", {"reply": "第一天出发时间改成8点", "depart": "08:00:00"})
        self.assertEqual(patch.get("depart"), "08:00:00")

    def test_evening_context_is_preserved_when_changing_last_return_time(self):
        decision = {"tool": "batch", "arguments": {"calls": [
            {"tool": "update_plan", "arguments": {"deadline": "20:30:00", "reply": "返回改成20:30"}},
            {"tool": "find_places", "arguments": {"query": "长沙生态动物园"}},
        ]}}
        actual = normalize_decision(decision, message="顺便查下动物园门票，再把最后返回改成八点半。", context=self.context())
        self.assertEqual(actual["arguments"]["calls"][0]["arguments"]["deadline"], "20:30:00")
        self.assertEqual(actual["arguments"]["calls"][1]["tool"], "find_places")

    def test_cancelling_and_replacing_a_venue_clears_its_required_and_booking_state(self):
        patch = self.normalize("没约上美术馆，换一家吧。", {"add_candidates": ["CS-REAL-32"],
            "remove_must_visit": ["CS-REAL-26"], "exclude_places": ["CS-REAL-26"],
            "cancel_reservations": ["CS-REAL-26"], "reply": "美术馆取消预约了"})
        self.assertEqual(patch.get("remove_must_visit"), ["CS-REAL-26"])
        self.assertEqual(patch.get("cancel_reservations"), ["CS-REAL-26"])
        self.assertNotIn("CS-REAL-26", patch.get("add_candidates", ["CS-REAL-26"]))

    def test_relative_return_day_proposal_keeps_departure(self):
        patch = self.normalize("下周六出发，下周一回来，长沙自驾，从五一广场出发住在附近，早上七点走，最后一天晚上九点前回来，单人门票预算200元，景点你推荐。",
            {"departure_date": "2026-11-21", "return_date": "2026-11-23", "reply": "11月23日晚上9点前回来"})
        self.assertEqual(patch.get("return_date"), "2026-11-23")

    def test_out_of_range_year_is_reported_instead_of_silently_erased(self):
        for raw in ("2200-01-01", "2200-01-03"):
            with self.assertRaisesMessage(InvalidInput, "2000 至 2100"):
                planning_date(raw)

    def test_total_trip_cost_is_not_silently_used_as_ticket_budget(self):
        patch = self.normalize("预算两个人一共300，包括酒店和油费。", {"uncertain_fields": ["budget_yuan"]})
        self.assertNotIn("budget_yuan", patch)
        self.assertIn("budget_yuan", patch["uncertain_fields"])

    def test_explicit_per_person_tickets_do_not_trigger_a_total_trip_question(self):
        patch = self.normalize("酒店和油费不用管，单人门票预算150元。", {"budget_yuan": "150"})
        self.assertEqual(patch["budget_yuan"], "150")
        self.assertNotIn("budget_yuan", patch["uncertain_fields"])

    def test_cancellation_and_replacement_keeps_unrelated_bookings(self):
        context = self.context()
        context["multiday"]["reservation_lines"].append("2026-11-21 CS-REAL-32")
        context["conditions"]["must_visit_codes"].append("CS-REAL-32")
        patch = normalize_decision({"tool": "update_plan", "arguments": {
            'confirm_reservations': ["2026-11-21 CS-REAL-32"], 'add_must_visit': ["CS-REAL-32"],
            'add_candidates': ["CS-REAL-32"], 'exclude_places': ["CS-REAL-26"]}},
            message="没约上美术馆，换一家吧。", context=context)["arguments"]
        self.assertEqual(patch['confirm_reservations'], ["2026-11-21 CS-REAL-32"])
        self.assertEqual(patch['add_must_visit'], ["CS-REAL-32"])


class JourneyLanguageHttpTests(V8ImportedCatalogMixin, TestCase):
    send_model = assistant_support.DeepSeekAssistantTests.send_model

    def draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "11月21日到23日在长沙自驾，从五一广场出发，住在五一广场附近。第一天早上七点走，最后一天晚上九点前回来，单人门票预算200元，景点你推荐。",
            [("update_plan", {"departure_date": "2026-11-21", "return_date": "2026-11-23",
                "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "07:00", "deadline": "21:00",
                "budget_yuan": "200", "recommendation_action": "recommend", "reply": "景点我来推荐"})])

    def test_requested_recommendations_are_saved_from_the_proposal(self):
        page = self.draft()
        self.assertTrue(page.context["values"].get("recommended_codes"))
        self.assertNotContains(page, "还需要想去的景点")

    def test_real_adapter_turns_save_actual_budget_and_time_changes(self):
        page = self.draft()
        page = self.send_model(page, "预算两个人一共300。", [("update_plan", {"uncertain_fields": ["budget_yuan"]})])
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        page = self.send_model(page, "单人门票预算150元。", [("update_plan", {"budget_yuan": "150"})])
        self.assertEqual(page.context["values"]["budget_yuan"], "150")
        self.assertContains(page, "150")
        page = self.send_model(page, "不是七点，是八点，其他照旧。", [("update_plan", {"reply": "改成8点", "depart": "08:00"})])
        self.assertEqual(page.context["values"]["depart"], "08:00:00")

    def test_invalid_year_preserves_the_previous_draft_and_explains_rejection(self):
        page = self.draft()
        # send_model intentionally asserts success, so submit this rejected turn directly.
        from unittest.mock import patch
        from aiadapter import DeepSeekClient, MockTransport, MockResponse
        from .test_ai_adapter import chat_body, config
        import json
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "invalid-year", "type": "function", "function": {
            "name": "update_plan", "arguments": json.dumps({"departure_date": "2200-01-01", "return_date": "2200-01-03", "budget_yuan": "500"})}}]
        cfg = config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, MockTransport([MockResponse(body=body)]))),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.client.post(reverse("planning:assistant"), {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
                "message": "2200年1月1日到1月3日去玩，预算500"}, follow=True)
        self.assertContains(page, "2000 至 2100")
        state = self.client.session["itinerary_assistant_new"]
        self.assertEqual(state["multiday"]["departure_date"], "2026-11-21")
        self.assertEqual(state["values"]["budget_yuan"], "200")

    def test_cancellation_preserves_other_required_venues_and_bookings(self):
        page = self.draft()
        page = self.send_model(page, "只去湖南美术馆和湖南烈士公园，这两处必去，美术馆已经预约了22号。", [
            ("update_plan", {'add_candidates': ["CS-REAL-26", "CS-REAL-32"],
              'add_must_visit': ["CS-REAL-26", "CS-REAL-32"], 'confirm_reservations': ["2026-11-22 CS-REAL-26"]})])
        page = self.send_model(page, "没约上美术馆，换一家吧。", [("update_plan", {
            "add_candidates": ["CS-REAL-32"], "add_must_visit": ["CS-REAL-32"],
            "exclude_places": ["CS-REAL-26"], "cancel_reservations": ["CS-REAL-26"], "reply": "取消预约了"})])
        self.assertEqual(page.context["values"]["must_visit_codes"], ["CS-REAL-32"])
        self.assertEqual(page.context["multiday"].get("reservation_lines", []), [])
        self.assertNotIn("CS-REAL-26", page.context["values"].get("recommended_codes", []))
        self.assertNotIn("CS-REAL-26", page.context["values"].get("candidate_codes", []))
        self.assertContains(page, "湖南美术馆")
        page = self.send_model(page, "再推荐几处景点吧。", [("update_plan", {
            'add_candidates': ["CS-REAL-26", "CS-REAL-32"], "recommendation_action": "recommend"})])
        self.assertNotIn("CS-REAL-26", page.context["values"].get("recommended_codes", []))

    def test_out_of_scope_origin_has_a_visible_explanation(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "从张家界市区出发，住在武陵源附近", [
            ("update_plan", {"uncertain_fields": ["origin_code", "lodging_code"], "reply": "仅支持长沙"})])
        self.assertContains(page, "出发地点")
        self.assertIn("origin_code", self.client.session["itinerary_assistant_new"]["uncertain_fields"])

    def test_relaxed_pace_reduces_candidates_and_keeps_required_stops(self):
        page = self.draft()
        state = self.client.session["itinerary_assistant_new"]
        codes = ["CS-REAL-26", "CS-REAL-32", "CS-REAL-10", "CS-REAL-04"]
        state["values"].update(candidate_codes=codes, recommended_codes=[], must_visit_codes=["CS-REAL-32"])
        state.pop("draft", None)  # Exercise migration of this legacy four-candidate fixture.
        session = self.client.session
        session["itinerary_assistant_new"] = state
        session.save()
        page = self.client.get(reverse("planning:assistant"))
        page = self.send_model(page, "就按刚才那个，但别太赶。", [("update_plan", {
            "reply": "已经放松节奏", "recommendation_action": "relax"})])
        self.assertEqual(len(page.context["values"]["candidate_codes"]), 3)
        self.assertIn("CS-REAL-32", page.context["values"]["candidate_codes"])
        self.assertContains(page, "从 4 处减少到 3 处")
