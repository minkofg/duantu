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

    def test_read_only_clauses_cannot_write_dates_or_pending_bookings(self):
        context = self.context()
        context["multiday"]["undated_reservation_codes"] = ["M"]
        context["places"] = [{"name": "某馆", "code": "M"}]
        for message in ("某馆15号还能约吗？", "某馆15号还没预约", "某馆15号没预约成功"):
            with self.subTest(message=message):
                result = normalize_decision(
                    {"tool": "explain_multiday_request", "arguments": {
                        "reservation_lines": ["2026-11-15 M"], "departure_date": "2026-11-15",
                    }}, message=message, context=context,
                )
                self.assertNotIn("reservation_lines", result["arguments"])
                self.assertNotIn("departure_date", result["arguments"])
        context.pop("multiday")
        query = {"tool": "find_places", "arguments": {"query": "某馆", "trip_date": "2026-11-29"}}
        result = normalize_decision(
            {"tool": "batch", "arguments": {"calls": [query, {"tool": "plan_trip", "arguments": {
                "trip_date": "2026-11-29", "budget_yuan": 300, "reservation_codes": [],
            }}]}}, message="查某馆 29 号开不开，预算改成300", context=context,
        )
        self.assertEqual(result["arguments"]["calls"][1], query)
        patch = result["arguments"]["calls"][0]["arguments"]
        self.assertEqual(patch["budget_yuan"], "300")
        self.assertNotIn("trip_date", patch)
        self.assertNotIn("reservation_codes", patch)

    def test_keeps_morning_clock_and_separates_daily_times(self):
        for message, expected in (
            ("最晚 08:30 返回", {"deadline": "08:30:00"}),
            ("每天早上8点出发，晚上9点回住宿", {"daily_depart": "08:00:00", "daily_deadline": "21:00:00"}),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "plan_trip", "arguments": {}},
                                            message=message, context=self.context())
                self.assertEqual({k: v for k, v in result["arguments"].items() if k != "uncertain_fields"}, expected)

    def test_uses_structured_candidates_and_keeps_a_correct_model_value(self):
        context = self.context()
        context["conditions"].update(candidate_codes=["A", "B", "C"], must_visit_codes=["A", "B"])
        for message, patch in (
            ("只留甲馆和乙馆", {"candidate_codes": ["A", "B"]}),
            ("甲馆随缘", {"must_visit_codes": ["B"]}),
            ("后天回", {"return_date": "2026-11-14"}),
            ("最晚八点返回", {"deadline": "08:00:00"}),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "explain_multiday_request", "arguments": patch},
                                            message=message, context=context)
                for field, value in patch.items():
                    self.assertEqual(result["arguments"].get(field), value)

    def test_fills_omitted_colloquial_values(self):
        for message, expected in (
            ("预算一千二", {"budget_yuan": "1200"}),
            ("预算一千五", {"budget_yuan": "1500"}),
            ("3 号出发预算先不设", {"departure_date": "2026-11-03", "budget_yuan": ""}),
            ("最晚返回延后一小时", {"deadline": "23:00:00"}),
            ("就玩两天", {"return_date": "2026-11-14"}),
            ("从周六改到周日", {"departure_date": "2026-11-15"}),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "explain_multiday_request", "arguments": {}},
                                            message=message, context=self.context())
                for field, value in expected.items():
                    self.assertEqual(result["arguments"].get(field), value)

    def test_fills_unambiguous_named_candidate_and_must_visit_edits(self):
        context = self.context()
        context["places"] = [{"name": name, "code": code} for name, code in
                             (("甲馆", "A"), ("乙馆", "B"), ("丙馆", "C"))]
        context["conditions"].update(candidate_codes=["A", "B", "C"], must_visit_codes=["A", "B"])
        for message, field, expected in (
            ("只留甲馆和乙馆", "candidate_codes", ["A", "B"]),
            ("甲馆随缘", "must_visit_codes", ["B"]),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "plan_trip", "arguments": {}},
                                            message=message, context=context)
                self.assertEqual(result["arguments"].get(field), expected)

    def test_cancelling_one_booking_keeps_the_named_replacement(self):
        context = self.context()
        context["conditions"]["candidate_codes"] = ["A", "B", "C"]
        context["places"] = [{"name": name, "code": code} for name, code in
                             (("甲馆", "A"), ("乙馆", "B"), ("丙馆", "C"))]
        result = normalize_decision({"tool": "explain_multiday_request", "arguments": {
            "candidate_codes": ["C", "B"], "reservation_lines": ["2026-11-15 B"],
        }}, message="取消甲馆预约换成乙馆", context=context)
        self.assertEqual(result["arguments"]["candidate_codes"], ["C", "B"])
        self.assertEqual(result["arguments"]["_cancel_reservation_codes"], ["A"])
        self.assertEqual(result["arguments"]["reservation_lines"], ["2026-11-15 B"])

    def test_short_location_answers_and_capability_boundaries(self):
        context = self.context()
        context["origins"] = [{"name": "五一广场附近", "code": "P", "aliases": ["五一"]}]
        for message, fields in (
            ("五一", {"lodging_code": "P"}),
            ("住在外地酒店", {"uncertain_fields": ["lodging_code"]}),
            ("从外地酒店出发", {"uncertain_fields": ["origin_code"]}),
            ("我们两个人门票一共300元", {"budget_yuan": "150"}),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "plan_trip", "arguments": {}},
                                            message=message, context=context)
                for field, value in fields.items():
                    self.assertEqual(result["arguments"].get(field), value)
        for message, text in (("两个人预算一共300元", "单人标准成人门票"), ("带小孩算儿童票，改坐地铁", "自驾")):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "plan_trip", "arguments": {"budget_yuan": "150"}},
                                            message=message, context=context)
                self.assertNotIn("budget_yuan", result["arguments"])
                self.assertIn(text, result["arguments"].get("reply") or "".join(result["arguments"]["_notices"]))
        result = normalize_decision(
            {"tool": "plan_trip", "arguments": {}}, message="五一",
            context={**context, "conversation": [{"role": "assistant", "content": "还需要出发地点。"}]},
        )
        self.assertEqual(result["arguments"]["origin_code"], "P")
        self.assertNotIn("lodging_code", result["arguments"])
        result = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {}}, message="住在外地酒店",
            context={"origins": context["origins"]},
        )
        self.assertEqual(result["tool"], "explain_multiday_request")
        self.assertEqual(result["arguments"]["uncertain_fields"], ["lodging_code"])
        result = normalize_decision(
            {"tool": "adjust_remaining", "arguments": {"skip_codes": ["A"]}},
            message="把甲馆挪到最后重排", context={**context, "trip_status": "in_progress"},
        )
        self.assertEqual(result["tool"], "chat")
        self.assertIn("重排", result["arguments"]["reply"])

    def test_mixed_explanation_with_date_or_clock_is_not_readonly(self):
        from .assistant_turn import read_only_draft_explanation

        for msg in ("为什么没选甲馆，29号去", "为什么没选甲馆，早上9点出发", "为什么先去甲馆，29号回来"):
            with self.subTest(msg=msg):
                self.assertFalse(read_only_draft_explanation(msg))
        result = normalize_decision(
            {"tool": "plan_trip", "arguments": {"trip_date": "2026-11-29"}},
            message="为什么没选甲馆，29号去",
            context={"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []},
        )
        self.assertEqual(result["tool"], "plan_trip")
        self.assertEqual(result["arguments"]["trip_date"], "2026-11-29")

    def test_discarded_tools_batch_still_attaches_capability_notices(self):
        decision = {
            "tool": "batch",
            "arguments": {
                "calls": [{"tool": "find_places", "arguments": {"query": "某馆"}}],
                "_notices": ["部分工具参数无法核验，本轮以下修改未保存：单人门票预算。"],
            },
            "discarded_tools": {"reason": "invalid"},
        }
        result = normalize_decision(decision, message="查某馆，顺便改坐地铁", context=self.context())
        notices = result["arguments"]["_notices"]
        self.assertTrue(any("单人门票预算" in item for item in notices))
        self.assertTrue(any("暂不支持地铁" in item for item in notices))

    def test_multiple_suiyuan_clauses_accumulate_must_visit_removals(self):
        context = self.context()
        context["places"] = [{"name": name, "code": code} for name, code in
                             (("甲馆", "A"), ("乙馆", "B"), ("丙馆", "C"))]
        context["conditions"].update(candidate_codes=["A", "B", "C"], must_visit_codes=["A", "B", "C"])
        result = normalize_decision(
            {"tool": "plan_trip", "arguments": {}},
            message="甲馆随缘，乙馆随缘",
            context=context,
        )
        self.assertEqual(result["arguments"]["must_visit_codes"], ["C"])

    def test_cancelled_venue_replacement_respects_clause_boundary_and_recovers_omitted_replacement(self):
        context = self.context()
        context["places"] = [{"name": name, "code": code} for name, code in
                             (("甲馆", "A"), ("乙馆", "B"), ("丙馆", "C"))]
        context["conditions"]["candidate_codes"] = ["A", "C"]
        # Case 1: trailing unrelated clause must not be eaten into replacement place name
        bounded = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {}},
            message="取消甲馆预约换成乙馆，预算改成300",
            context=context,
        )
        self.assertEqual(bounded["arguments"]["candidate_codes"], ["C", "B"])
        self.assertEqual(bounded["arguments"]["budget_yuan"], "300")
        self.assertEqual(bounded["arguments"]["_cancel_reservation_codes"], ["A"])

        # Case 2: model removed A but forgot to add B in candidate_codes
        incomplete = normalize_decision(
            {"tool": "explain_multiday_request", "arguments": {"candidate_codes": ["C"]}},
            message="取消甲馆预约换成乙馆",
            context=context,
        )
        self.assertEqual(incomplete["arguments"]["candidate_codes"], ["C", "B"])
        self.assertEqual(incomplete["arguments"]["_cancel_reservation_codes"], ["A"])

    def test_budget_yuan_normalization_and_public_question_text_helper(self):
        from . import assistant_request, assistant_turn
        from .assistant_deepseek import normalize_tool_arguments, valid_tool_arguments

        for raw, expected in ((250.0, "250"), (250.5, "250.5"), (300, "300")):
            res = normalize_decision(
                {"tool": "plan_trip", "arguments": {"budget_yuan": raw}},
                message="预算调整", context=self.context(),
            )
            self.assertEqual(res["arguments"]["budget_yuan"], expected)
            self.assertEqual(normalize_tool_arguments("plan_trip", {"budget_yuan": raw})["budget_yuan"], expected)
        for bad in (True, False, float("nan"), float("inf")):
            norm = normalize_tool_arguments("plan_trip", {"budget_yuan": bad})
            self.assertFalse(valid_tool_arguments(norm, "plan_trip"))
            res = normalize_decision(
                {"tool": "plan_trip", "arguments": {"budget_yuan": bad}},
                message="预算调整", context=self.context(),
            )
            self.assertNotIn("budget_yuan", res["arguments"])
        self.assertTrue(hasattr(assistant_turn, "question_text"))
        self.assertNotIn("_question", vars(assistant_request))

    def test_add_attraction_typo_not_misread_as_out_of_catalog_lodging(self):
        context = self.context()
        context["pending_fields"] = ["lodging_code"]
        context["multiday"] = {"departure_date": "2026-11-28", "return_date": "2026-11-30"}
        context["places"] = [
            {"code": "CS-REAL-04", "name": "湖南省博物馆"},
            {"code": "CS-REAL-21", "name": "长沙博物馆"},
        ]
        context["origins"] = [{"code": "CS-O1", "name": "五一广场"}]
        context["conditions"]["candidate_codes"] = ["CS-REAL-04"]
        context["recent_messages"] = [{"role": "assistant", "content": "还需要住宿附近的地点。"}]
        decision = normalize_decision(
            {"tool": "find_places", "arguments": {"query": "长沙博物馆", "trip_date": "2026-11-28"}},
            message="在加一个长沙博物馆",
            context=context,
        )
        calls = decision["arguments"]["calls"] if decision["tool"] == "batch" else [decision]
        plan_call = next((c for c in calls if c["tool"] == "explain_multiday_request"), None)
        self.assertIsNotNone(plan_call)
        self.assertEqual(plan_call["arguments"].get("candidate_codes"), ["CS-REAL-04", "CS-REAL-21"])
        self.assertNotIn("不在当前可规划的住宿地点资料范围内", " ".join(plan_call["arguments"].get("_notices", [])))

    def test_booking_dates_in_followup_clauses_do_not_overwrite_departure_date(self):
        context = self.context()
        context["multiday"] = {"departure_date": "2026-11-28", "return_date": "2026-11-30"}
        context["places"] = [
            {"code": "CS-REAL-04", "name": "湖南省博物馆"},
            {"code": "CS-REAL-21", "name": "长沙博物馆"},
        ]
        context["conditions"]["trip_date"] = "2026-11-28"
        context["conditions"]["candidate_codes"] = ["CS-REAL-04", "CS-REAL-21"]
        decision = normalize_decision(
            {
                "tool": "explain_multiday_request",
                "arguments": {
                    "trip_mode": "multiday",
                    "reservation_lines": ["CS-REAL-04|2026-11-28|10:00", "CS-REAL-21|2026-11-29|16:00"],
                    "uncertain_fields": [],
                    "reply": "好的，已记录。",
                },
            },
            message="全部都已经预约，湖南博物馆是28号10点，长沙博物馆是29号下午4点",
            context=context,
        )
        self.assertNotIn("departure_date", decision["arguments"])
        self.assertNotIn("trip_date", decision["arguments"])
        self.assertEqual(
            decision["arguments"].get("reservation_lines"),
            ["CS-REAL-04|2026-11-28|10:00", "CS-REAL-21|2026-11-29|16:00"],
        )

    def test_budget_updates_support_w_and_k_shorthand(self):
        for text, expected in (("预算1w", "10000"), ("预算1.5W", "15000"), ("预算2k", "2000"), ("预算0.5K", "500")):
            decision = normalize_decision(
                {"tool": "plan_trip", "arguments": {"budget_yuan": expected}},
                message=text,
                context=self.context(),
            )
            self.assertEqual(decision["arguments"].get("budget_yuan"), expected)

    def test_replace_attraction_from_recommended_list_keeps_other_recommendations(self):
        context = self.context()
        context["conditions"]["trip_date"] = "2026-11-28"
        context["conditions"]["candidate_codes"] = []
        context["conditions"]["recommended_codes"] = [
            "CS-REAL-10", "CS-REAL-22", "CS-REAL-23", "CS-REAL-04", "CS-REAL-01",
        ]
        context["places"] = [
            {"code": "CS-REAL-10", "name": "长沙生态动物园"},
            {"code": "CS-REAL-22", "name": "湖南省地质博物馆"},
            {"code": "CS-REAL-23", "name": "隆平水稻博物馆"},
            {"code": "CS-REAL-04", "name": "湖南省博物馆"},
            {"code": "CS-REAL-01", "name": "长沙世界之窗"},
            {"code": "CS-REAL-21", "name": "长沙博物馆"},
        ]
        context["origins"] = [{"code": "CS-START-PRESET-01", "name": "五一广场附近"}]
        decision = normalize_decision(
            {
                "tool": "explain_multiday_request",
                "arguments": {
                    "origin_code": "CS-START-PRESET-01",
                    "depart": "07:00:00",
                    "deadline": "22:00:00",
                    "budget_yuan": "10000",
                    "excluded_codes": ["CS-REAL-01"],
                    "must_visit_codes": ["CS-REAL-21"],
                    "candidate_codes": ["CS-REAL-21"],
                    "return_date": "2026-11-30",
                    "trip_mode": "multiday",
                    "uncertain_fields": [],
                },
            },
            message="从五一广场附近出发，早上七点出发，后天十点前回到，预算1w，把世界之窗替换为长沙博物馆",
            context=context,
        )
        self.assertEqual(decision["arguments"].get("budget_yuan"), "10000")
        self.assertEqual(
            decision["arguments"].get("candidate_codes"),
            ["CS-REAL-10", "CS-REAL-22", "CS-REAL-23", "CS-REAL-04", "CS-REAL-21"],
        )
        self.assertIn("CS-REAL-01", decision["arguments"].get("excluded_codes", []))
