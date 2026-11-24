from django.test import SimpleTestCase

from .assistant_turn import check_single_booking_date, normalize_decision, uncertain_fields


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

    def test_replace_request_gets_a_recommendation_even_if_the_model_only_replies(self):
        result = normalize_decision({"tool": "chat", "arguments": {"reply": "我来看看。"}},
                                    message="换个景点", context=self.context())
        self.assertEqual(result["arguments"]["calls"][0]["arguments"]["recommendation_action"], "replace")

    def test_returning_in_january_follows_a_december_departure_into_the_next_year(self):
        context = self.context()
        context["conditions"]["trip_date"] = context["multiday"]["departure_date"] = "2026-12-31"
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {"return_date": "2027-01-02"}},
            message="改成1月2日回来", context=context,
        )
        self.assertEqual(result["arguments"]["return_date"], "2027-01-02")

    def test_single_day_booking_date_check_leaves_availability_queries_alone(self):
        check_single_booking_date("查一下29号预约规则", {"values": {"trip_date": "2026-11-28"}})

    def test_querying_cancellation_does_not_remove_a_reservation(self):
        context = self.context()
        context["conditions"]["candidate_codes"] = ["CS-REAL-04"]
        context["places"] = [{"name": "湖南省博物馆", "code": "CS-REAL-04"}]
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {}},
            message="查一下湖南省博物馆预约是否取消", context=context,
        )
        self.assertNotIn("_cancel_reservation_codes", result["arguments"])

    def test_negative_date_answer_cannot_confirm_a_pending_reservation(self):
        context = self.context()
        context["multiday"]["undated_reservation_codes"] = ["CS-REAL-04"]
        context["places"] = [{"name": "湖南省博物馆", "code": "CS-REAL-04"}]
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {"reservation_lines": ["2026-11-15 CS-REAL-04"]}},
            message="15号还没预约", context=context,
        )
        self.assertNotIn("reservation_lines", result["arguments"])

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

    def test_outside_trip_booking_date_is_not_replaced_with_a_model_guessed_date(self):
        context = self.context()
        context["places"] = [{"name": "湖南省博物馆", "code": "CS-REAL-04"}]
        context["multiday"]["undated_reservation_codes"] = ["CS-REAL-04"]
        context["multiday"]["reservation_lines"] = ["2026-11-15 CS-REAL-26"]
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {"reservation_lines": ["2026-11-16 CS-REAL-04"]}},
            message="湖南省博物馆是11月12号。", context=context,
        )
        self.assertEqual(result["arguments"]["reservation_lines"], ["2026-11-15 CS-REAL-26"])
        self.assertNotIn("departure_date", result["arguments"])

    def test_relative_return_with_huidao_upgrades_single_day_to_multiday(self):
        context = {
            "today": "2026-11-24",
            "conditions": {"trip_date": "2026-11-28", "recommended_codes": ["CS-REAL-10", "CS-REAL-22"]},
            "conversation": [
                {"role": "user", "content": "周六想带孩子在长沙玩，帮我推荐景点。"},
                {"role": "assistant", "content": "还需要出发地点、出发时间、最晚返回、单人门票预算。"},
            ],
        }
        decision = {"tool": "plan_trip", "arguments": {
            "origin_code": "CS-START-PRESET-01", "depart": "07:00", "deadline": "20:00",
            "budget_yuan": "10000", "recommendation_action": "recommend",
        }}
        result = normalize_decision(
            decision,
            message="早上7点出发，后天晚上八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(result["tool"], "explain_multiday_request")
        self.assertEqual(result["arguments"]["trip_mode"], "multiday")
        self.assertEqual(result["arguments"]["return_date"], "2026-11-30")
        self.assertEqual(result["arguments"]["depart"], "07:00:00")
        self.assertEqual(result["arguments"]["deadline"], "20:00:00")
        self.assertEqual(result["arguments"]["budget_yuan"], "10000")

    def test_relative_return_tomorrow_to_day_after_uses_calendar_offset_and_single_day_stays_single(self):
        context = {
            "today": "2026-11-24",
            "conditions": {},
            "conversation": [],
        }
        cross_day = normalize_decision(
            {"tool": "plan_trip", "arguments": {"origin_code": "CS-START-PRESET-01"}},
            message="明天早上7点出发，后天晚上八点前回到，从五一广场出发，预算500",
            context=context,
        )
        self.assertEqual(cross_day["tool"], "explain_multiday_request")
        self.assertEqual(cross_day["arguments"]["departure_date"], "2026-11-25")
        self.assertEqual(cross_day["arguments"]["return_date"], "2026-11-26")

        next_day = normalize_decision(
            {"tool": "plan_trip", "arguments": {}},
            message="第二天晚上八点前回到",
            context={"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []},
        )
        self.assertEqual(next_day["tool"], "explain_multiday_request")
        self.assertEqual(next_day["arguments"]["return_date"], "2026-11-29")

        single_day = normalize_decision(
            {"tool": "plan_trip", "arguments": {"origin_code": "CS-START-PRESET-01"}},
            message="早上7点出发，晚上八点前回到，从五一广场出发，预算500",
            context={"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []},
        )
        self.assertEqual(single_day["tool"], "plan_trip")
        self.assertNotIn("return_date", single_day["arguments"])

    def test_delete_and_add_verbs_keep_candidate_must_and_excluded_updates(self):
        context = self.context()
        context["conditions"]["candidate_codes"] = ["CS-REAL-32", "CS-REAL-10", "CS-REAL-01", "CS-REAL-04"]
        context["conditions"]["must_visit_codes"] = ["CS-REAL-04", "CS-REAL-01"]
        context["conditions"]["excluded_codes"] = ["CS-REAL-23"]
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {
                "candidate_codes": ["CS-REAL-32", "CS-REAL-10", "CS-REAL-04", "CS-REAL-21"],
                "must_visit_codes": ["CS-REAL-04"],
                "excluded_codes": ["CS-REAL-23", "CS-REAL-01"],
            }},
            message="长沙世界之窗删掉，加上长沙博物馆",
            context=context,
        )
        self.assertEqual(result["arguments"]["candidate_codes"], ["CS-REAL-32", "CS-REAL-10", "CS-REAL-04", "CS-REAL-21"])
        self.assertEqual(result["arguments"]["must_visit_codes"], ["CS-REAL-04"])
        self.assertEqual(result["arguments"]["excluded_codes"], ["CS-REAL-23", "CS-REAL-01"])

    def test_booking_date_answer_supports_short_names_and_trailing_clock_times(self):
        context = {
            "today": "2026-11-24",
            "conditions": {"trip_date": "2026-11-28"},
            "multiday": {
                "departure_date": "2026-11-28", "return_date": "2026-11-30",
                "undated_reservation_codes": ["CS-REAL-04", "CS-REAL-21"],
            },
            "places": [
                {"name": "湖南省博物馆", "code": "CS-REAL-04"},
                {"name": "长沙博物馆", "code": "CS-REAL-21"},
            ],
            "conversation": [],
        }
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {}},
            message="湖南博物馆是28号早上10点，长沙博物馆是29号下午五点",
            context=context,
        )
        self.assertEqual(result["arguments"]["reservation_lines"], ["2026-11-28 CS-REAL-04", "2026-11-29 CS-REAL-21"])

    def test_ambiguous_return_clock_defaults_to_evening_unless_morning_specified(self):
        context = {"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []}
        evening = normalize_decision(
            {"tool": "plan_trip", "arguments": {"origin_code": "CS-START-PRESET-01"}},
            message="早上7点出发，后天八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(evening["arguments"]["deadline"], "20:00:00")

        morning = normalize_decision(
            {"tool": "plan_trip", "arguments": {"origin_code": "CS-START-PRESET-01"}},
            message="早上7点出发，后天早上八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(morning["arguments"]["deadline"], "08:00:00")
