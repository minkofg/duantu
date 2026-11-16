from django.test import SimpleTestCase

from .assistant_turn import normalize_decision, uncertain_fields


class AssistantTurnTests(SimpleTestCase):
    def context(self):
        return {
            "today": "2026-11-12",
            "conditions": {"trip_date": "2026-11-13", "depart": "07:00:00", "deadline": "22:00:00",
                           "budget_yuan": "10000", "origin_code": "CS-START-PRESET-01"},
            "multiday": {"departure_date": "2026-11-13", "return_date": "2026-11-22"},
            "conversation": [{"role": "assistant", "content": "还需要住宿附近的地点。"}],
        }

    def test_unknown_uncertainty_is_metadata_not_an_invalid_trip(self):
        self.assertEqual(uncertain_fields(["return_date", "trip_mode", "departure_date", "unknown"]),
                         ["return_date", "trip_mode", "departure_date"])

    def test_lodging_answer_cannot_overwrite_departure_time(self):
        decision = {"tool": "explain_multiday_request", "arguments": {
            "departure_date": "2026-11-13", "return_date": "2026-11-22",
            "depart": "22:00", "deadline": "22:00", "lodging_code": "CS-START-PRESET-01",
        }}
        result = normalize_decision(decision, message="从五一广场出发，住在五一广场附近，先安排不用预约的景点",
                                    context=self.context())
        self.assertNotIn("depart", result["arguments"])
        self.assertNotIn("deadline", result["arguments"])
        self.assertEqual(result["arguments"]["lodging_code"], "CS-START-PRESET-01")

    def test_short_lodging_answer_still_corresponds_to_the_question(self):
        result = normalize_decision(
            {"tool": "chat", "arguments": {"lodging_code": "CS-START-PRESET-01", "reply": "好的"}},
            message="在五一广场附近", context=self.context(),
        )
        self.assertEqual(result["arguments"]["lodging_code"], "CS-START-PRESET-01")

    def test_two_queries_do_not_swallow_an_explicit_deadline_edit(self):
        queries = [{"tool": "find_places", "arguments": {"query": code}} for code in ("CS-REAL-04", "CS-REAL-10")]
        result = normalize_decision({"tool": "batch", "arguments": {"calls": queries}},
                                    message="顺便查一下湖南省博物馆和长沙生态动物园的门票，另外把最晚返回改成21点",
                                    context=self.context())
        calls = result["arguments"]["calls"]
        self.assertEqual(calls[0]["arguments"]["deadline"], "21:00:00")
        self.assertEqual(calls[1:], queries)
        self.assertNotIn("depart", calls[0]["arguments"])

    def test_explicit_single_day_and_budget_replace_an_echoed_snapshot(self):
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {
                "departure_date": "2026-11-13", "return_date": "2026-11-22", "budget_yuan": "10000",
            }},
            message="改成12月3号出发，只玩一天，预算两百元", context=self.context(),
        )
        self.assertEqual(result["arguments"]["trip_date"], "2026-12-03")
        self.assertEqual(result["arguments"]["budget_yuan"], "200")
        self.assertEqual(result["arguments"]["trip_mode"], "single")
        self.assertEqual(result["tool"], "plan_trip")

    def test_return_date_uncertainty_does_not_erase_precise_current_inputs(self):
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {
                "uncertain_fields": ["return_date", "trip_mode", "unknown"],
                "departure_date": "2026-11-22", "return_date": "2026-11-22",
            }},
            message="预算10000，早上七点出发，22号晚上十点前回来", context=self.context(),
        )
        patch = result["arguments"]
        self.assertEqual(patch["return_date"], "2026-11-22")
        self.assertEqual(patch["depart"], "07:00:00")
        self.assertEqual(patch["deadline"], "22:00:00")
        self.assertNotIn("departure_date", patch)
        self.assertFalse(patch["uncertain_fields"])

    def test_lookup_date_does_not_change_the_itinerary(self):
        result = {"tool": "find_places", "arguments": {"query": "湖南省博物馆", "trip_date": "2026-12-03"}}
        self.assertEqual(normalize_decision(result, message="湖南省博物馆12月3号开放吗", context=self.context()), result)

    def test_date_range_without_return_verb_keeps_both_dates(self):
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {
                "departure_date": "2026-11-14", "return_date": "2026-11-16",
            }},
            message="11月14日到16日在长沙玩，从五一广场出发", context=self.context(),
        )
        self.assertEqual(result["arguments"]["departure_date"], "2026-11-14")
        self.assertEqual(result["arguments"]["return_date"], "2026-11-16")

    def test_month_crossing_range_recovers_omitted_return_date(self):
        result = normalize_decision(
            {"tool": "plan_trip", "arguments": {"trip_date": "2026-11-29"}},
            message="11月29日到12月2日去玩", context=self.context(),
        )
        self.assertEqual(result["arguments"]["departure_date"], "2026-11-29")
        self.assertEqual(result["arguments"]["return_date"], "2026-12-02")

    def test_last_day_deadline_is_not_the_lodging_deadline(self):
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {"daily_deadline": "22:00"}},
            message="最后一天晚上十点前返回", context=self.context(),
        )
        self.assertEqual(result["arguments"]["deadline"], "22:00:00")
        self.assertNotIn("daily_deadline", result["arguments"])
