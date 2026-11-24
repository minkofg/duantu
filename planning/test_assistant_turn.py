from django.test import SimpleTestCase

from .assistant_turn import CHILD_DATE_NOTICE, normalize_decision, uncertain_fields


class SingleArbiterTests(SimpleTestCase):
    def test_uat3_unknown_places_are_held_with_visible_reason(self):
        for field in ("add_candidates", "add_must_visit", "exclude_places", "restore_places", "excluded_codes"):
            with self.subTest(field=field):
                result = self.normalize("橘子洲", {field: ["UNKNOWN"], "reply": "已加入橘子洲"})
                self.assertNotIn(field, result)
                self.assertIn("暂未收录", "".join(result.get("_notices", [])))
                self.assertNotIn("reply", result)

    def test_uat4_mixed_out_of_range_and_valid_reservations_keep_valid_booking(self):
        context = self.context()
        context.pop("pending_question")
        result = self.normalize(
            "博物馆是12月5日的预约，动物园是11月29日的预约",
            {"confirm_reservations": ["2026-12-05 M", "2026-11-29 Z"], "reply": "两个都已确认"},
            context,
        )
        self.assertEqual(result.get("confirm_reservations"), ["2026-11-29 Z"])
        self.assertNotIn("reservation_lines", result.get("uncertain_fields", []))
        self.assertIn("行程日期范围内", "".join(result.get("_notices", [])))
        self.assertNotIn("reply", result)

    def test_t22_child_lock_strips_all_locked_fields_and_suppresses_conflicting_reply(self):
        context = {"multiday_child": True, "conditions": {"trip_date": "2026-11-28"}}
        for field, value in (("trip_date", "2026-11-29"), ("departure_date", "2026-11-29"),
                ("return_date", "2026-11-30"), ("trip_mode", "multiday"), ("lodging_code", "START"),
                ("daily_depart", "08:00"), ("daily_deadline", "19:00")):
            for uncertain in (False, True):
                with self.subTest(field=field, uncertain=uncertain):
                    arguments = {"budget_yuan": "200", "reply": "已经改期"}
                    arguments.update({"uncertain_fields": [field]} if uncertain else {field: value})
                    result = self.normalize("修改条件", arguments, context)
                    self.assertNotIn(field, result)
                    self.assertEqual(result["budget_yuan"], "200")
                    self.assertEqual(result["uncertain_fields"], [])
                    self.assertEqual(result["_notices"], [CHILD_DATE_NOTICE])
                    self.assertNotIn("reply", result)
        allowed = self.normalize("预算200", {"trip_date": "2026-11-28", "budget_yuan": "200",
            "reply": "可以准备出发"}, context)
        self.assertEqual(allowed["trip_date"], "2026-11-28")
        self.assertEqual(allowed["reply"], "可以准备出发")
        self.assertNotIn("_notices", allowed)

    def context(self):
        return {
            "today": "2026-11-26",
            "conditions": {"trip_date": "2026-11-28", "budget_yuan": "100",
                           "deadline": "22:00:00", "candidate_codes": ["M", "Z"],
                           "reservation_codes": ["M"]},
            "multiday": {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                         "undated_reservation_codes": ["M"]},
            "places": [{"code": "M", "name": "博物馆"}, {"code": "Z", "name": "动物园"}],
            "origins": [{"code": "START", "name": "五一广场", "aliases": ["五一广场附近"]}],
            "interest_tags": ["历史文化", "自然风光"],
            "pending_question": {"slot": "reservations", "place_codes": ["M"]},
        }

    def normalize(self, message, arguments, context=None):
        return normalize_decision({"tool": "update_plan", "arguments": arguments},
                                  message=message, context=context or self.context())["arguments"]

    def test_t19_optional_confirmation_and_booking_normalization_keep_reply(self):
        context = self.context()
        context.pop("pending_question")
        for proposal in (
            {"interest_tags": ["历史文化"], "uncertain_fields": ["interest_tags"]},
            {"reservation_preference": "any", "uncertain_fields": ["reservation_preference"]},
            {"confirm_reservations": ["M|2026-11-28"]},
        ):
            with self.subTest(proposal=proposal):
                result = self.normalize("更新并回答问题", {**proposal, "reply": "建议提前准备证件。"}, context)
                self.assertEqual(result.get("reply"), "建议提前准备证件。")
        for proposal in (
            {"budget_yuan": "100", "uncertain_fields": ["budget_yuan"]},
            {"origin_code": "UNKNOWN"},
            {"depart": "09:00", "budget_yuan": "100"},
            {"trip_date": "2026-11-29"},
        ):
            with self.subTest(blocked=proposal):
                guarded = {**context, "pending_question": {"slot": "budget_yuan"}}
                if "trip_date" in proposal:
                    guarded.update(multiday_child=True)
                result = self.normalize("100", {**proposal, "reply": "不应出现"}, guarded)
                self.assertNotIn("reply", result)

    def test_t17_spoken_expressions_and_relative_dates_are_not_blocked_or_overridden(self):
        context = {
            "today": "2026-11-26",
            "conditions": {"trip_date": "2026-11-28", "budget_yuan": "100",
                           "deadline": "22:00:00", "candidate_codes": ["M", "Z"],
                           "reservation_codes": ["M"]},
            "places": [{"code": "M", "name": "湖南省博物馆"}, {"code": "Z", "name": "动物园"}],
            "origins": [{"code": "START", "name": "五一广场", "aliases": ["五一广场附近"]}],
        }
        cases = (
            ("预算不超过 200", {"budget_yuan": "200"}, {"budget_yuan": "200"}),
            ("预算 200，一共去 3 个景点", {"budget_yuan": "200"}, {"budget_yuan": "200"}),
            ("不是 1000 是 1w", {"budget_yuan": "10000"}, {"budget_yuan": "10000"}),
            ("预算不是 1000 是 1w", {"budget_yuan": "10000"}, {"budget_yuan": "10000"}),
            ("11月28日出发，不是27日", {"departure_date": "2026-11-28"}, {"departure_date": "2026-11-28"}),
            ("明天出发，后天回来", {"departure_date": "2026-11-27", "return_date": "2026-11-28"},
             {"departure_date": "2026-11-27", "return_date": "2026-11-28"}),
            ("省博退票了", {"cancel_reservations": ["M"]}, {"cancel_reservations": ["M"]}),
            ("08:30出发改到9点", {"depart": "09:00"}, {"depart": "09:00"}),
            ("预算200，省博退票了，顺便加上动物园", {
                "budget_yuan": "200", "cancel_reservations": ["M"], "add_candidates": ["Z"],
            }, {"budget_yuan": "200", "cancel_reservations": ["M"], "add_candidates": ["Z"]}),
        )
        for message, proposal, expected in cases:
            with self.subTest(message=message):
                result = self.normalize(message, proposal, context)
                for key, value in expected.items():
                    self.assertEqual(result.get(key), value)
                self.assertEqual(result.get("uncertain_fields"), [])
                self.assertNotIn("_notices", result)

        # No backend regex fallback for omitted budget or relative return date.
        omitted_budget = self.normalize("门票预算1w", {}, context)
        self.assertNotIn("budget_yuan", omitted_budget)
        omitted_return = self.normalize("明天出发，后天回来", {"departure_date": "2026-11-27"}, context)
        self.assertEqual(omitted_return.get("departure_date"), "2026-11-27")
        self.assertNotIn("return_date", omitted_return)

    def test_t17_deterministic_structural_and_invariant_validation(self):
        context = self.context()
        context.pop("pending_question")
        # Protocol types & enums
        for field, bad_value in (
            ("trip_mode", "weekly"),
            ("reservation_preference", "sometimes"),
            ("recommendation_action", "shuffle"),
            ("budget_yuan", "-50"),
            ("budget_yuan", "0.001"),
            ("budget_yuan", "100000000"),
            ("budget_yuan", "abc"),
            ("depart", "25:00"),
            ("deadline", "08:99"),
            ("trip_date", "2026-02-30"),
            ("return_date", "not-a-date"),
            ("origin_code", "UNKNOWN"),
            ("lodging_code", "UNKNOWN"),
            ("add_candidates", ["UNKNOWN"]),
            ("interest_tags", ["不存在的标签"]),
        ):
            with self.subTest(field=field, bad_value=bad_value):
                patch = self.normalize("更新条件", {field: bad_value}, context)
                self.assertNotIn(field, patch)
                if field != "recommendation_action":
                    expected_uncertain = "candidate_codes" if field == "add_candidates" else field
                    self.assertIn(expected_uncertain, patch["uncertain_fields"])

        # Calendar range & invalid reservation format
        for bad_booking in (["2026-12-05 M"], ["2026-02-30 M"], ["2026-11-29 UNKNOWN"]):
            with self.subTest(bad_booking=bad_booking):
                patch = self.normalize("确认预约", {"confirm_reservations": bad_booking}, context)
                self.assertNotIn("confirm_reservations", patch)
                self.assertIn("reservation_lines", patch["uncertain_fields"])

        # Unknown place in cancel_reservations
        bad_cancel = self.normalize("取消预约", {"cancel_reservations": ["UNKNOWN"]}, context)
        self.assertNotIn("cancel_reservations", bad_cancel)
        self.assertTrue(bad_cancel.get("_notices"))

        # Pipe-delimited reservation format remains accepted inside trip range
        piped = self.normalize("确认预约", {"confirm_reservations": ["M|2026-11-28"]}, context)
        self.assertEqual(piped.get("confirm_reservations"), ["2026-11-28 M"])

    def test_t17_multiday_child_trip_locks_date_and_mode_but_keeps_other_edits(self):
        context = {
            "today": "2026-11-26",
            "multiday_child": True,
            "conditions": {"trip_date": "2026-11-28", "budget_yuan": "100"},
            "places": [{"code": "M", "name": "博物馆"}],
            "origins": [{"code": "START", "name": "五一广场"}],
        }
        patch = self.normalize(
            "改成29号出发，预算改成200",
            {"trip_date": "2026-11-29", "return_date": "2026-11-30", "trip_mode": "multiday", "budget_yuan": "200"},
            context,
        )
        self.assertNotIn("trip_date", patch)
        self.assertNotIn("return_date", patch)
        self.assertNotIn("trip_mode", patch)
        self.assertEqual(patch.get("budget_yuan"), "200")
        self.assertIn(CHILD_DATE_NOTICE, patch.get("_notices", []))

    def test_t15_authoritative_arbitration_discards_only_planning_reply(self):
        for message, proposal in (
            ("酒店预算400元", {"budget_yuan": "400", "uncertain_fields": ["budget_yuan"]}),
            ("2月30号出发", {"departure_date": "2026-02-30"}),
            ("从未知地点出发", {"origin_code": "UNKNOWN"}),
            ("12月5号预约了博物馆", {"confirm_reservations": ["2026-12-05 M"]}),
        ):
            with self.subTest(message=message):
                result = normalize_decision({"tool": "batch", "arguments": {"calls": [
                    {"tool": "update_plan", "arguments": {**proposal, "reply": "错误成功声称"}},
                    {"tool": "chat", "arguments": {"reply": "独立回答"}},
                ]}}, message=message, context=self.context())
                calls = result["arguments"]["calls"]
                self.assertNotIn("reply", calls[0]["arguments"])
                self.assertEqual(calls[1]["arguments"]["reply"], "独立回答")
        self.assertEqual(self.normalize("预算200元", {"budget_yuan": "200", "reply": "独立回答"})["reply"], "独立回答")

    def test_t15_unpunctuated_clocks_accept_valid_model_proposals(self):
        for message, proposal in (
            ("08:30出发晚上8点回来", {"depart": "08:30", "deadline": "20:00"}),
            ("早上8点出发20:30回来", {"depart": "08:00", "deadline": "20:30"}),
            ("出发08:30晚上8点回来", {"depart": "08:30", "deadline": "20:00"}),
            ("08:30出发20:30回来", {"depart": "08:30", "deadline": "20:30"}),
        ):
            with self.subTest(message=message, proposal=proposal):
                result = self.normalize(message, proposal)
                self.assertEqual(result.get("depart"), proposal["depart"])
                self.assertEqual(result.get("deadline"), proposal["deadline"])

    def test_t15_remaining_venue_preferences_preserve_named_booking(self):
        for pronoun in ("剩下的", "剩下", "另外", "其他", "其余", "别的"):
            with self.subTest(pronoun=pronoun):
                result = self.normalize(f"博物馆28号已经预约好了，{pronoun}帮我安排不用预约的景点", {
                    "confirm_reservations": ["2026-11-28 M"], "reservation_preference": "not_required"})
                self.assertEqual(result.get("confirm_reservations"), ["2026-11-28 M"])
                self.assertEqual(result.get("reservation_preference"), "not_required")

    def test_t12_mixed_clauses_keep_independent_time_and_return_fields(self):
        cases = (
            ("08:30出发，晚上8点前回来", {"depart": "08:30", "deadline": "20:00"}),
            ("预约了10:30的博物馆，早上8点出发", {"depart": "08:00"}),
            ("早上7点出发，后天晚上10点前回来，湖南博物馆已预约", {
                "depart": "07:00", "deadline": "22:00", "return_date": "2026-11-30",
                "confirm_reservations": ["M"],
            }),
            ("不去动物园，后天回来", {"exclude_places": ["Z"], "return_date": "2026-11-30"}),
        )
        for message, proposal in cases:
            with self.subTest(message=message):
                result = self.normalize(message, proposal)
                for field, value in proposal.items():
                    self.assertEqual(result.get(field), value)

    def test_t12_short_answers_scope_to_pending_question_slot(self):
        for slot, message, proposal, expected in (
            ("lodging_code", "住五一广场", {"lodging_code": "START", "budget_yuan": "900"}, {"lodging_code": "START"}),
            ("budget_yuan", "1w", {"budget_yuan": "10000", "add_candidates": ["Z"]}, {"budget_yuan": "10000"}),
            ("budget_yuan", "免费", {"budget_yuan": "0", "add_candidates": ["Z"]}, {"budget_yuan": "0"}),
        ):
            with self.subTest(message=message):
                context = self.context()
                context["pending_question"] = {"slot": slot}
                result = self.normalize(message, proposal, context)
                self.assertEqual({k: v for k, v in result.items() if k != "uncertain_fields"}, expected)

    def test_model_marked_uncertain_budget_strips_proposed_amount(self):
        for message, amount in (("酒店预算400元", "400"), ("含住宿预算1000", "1000"),
                                ("两人一共300预算", "300"), ("预算200以下可以吗", "200")):
            with self.subTest(message=message):
                patch = self.normalize(message, {"budget_yuan": amount, "uncertain_fields": ["budget_yuan"]})
                self.assertNotIn("budget_yuan", patch)
                self.assertIn("budget_yuan", patch["uncertain_fields"])

    def test_valid_sparse_proposals_need_no_vocabulary_whitelist(self):
        for message in ("把动物园拿掉，补进博物馆", "动物园就算了，博物馆走起", "删掉动物园，加上博物馆"):
            with self.subTest(message=message):
                patch = self.normalize(message, {"add_candidates": ["M"], "exclude_places": ["Z"],
                                                 "return_date": "2026-11-30"})
                self.assertEqual(patch["add_candidates"], ["M"])
                self.assertEqual(patch["exclude_places"], ["Z"])
                self.assertEqual(patch["return_date"], "2026-11-30")

    def test_corrected_and_grouped_budget_is_model_proposal_not_local_override(self):
        for message, amount in (("预算不是50元，是80元", "80"), ("单人门票预算1,200元", "1200")):
            with self.subTest(message=message):
                self.assertEqual(self.normalize(message, {"budget_yuan": amount})["budget_yuan"], amount)

    def test_saved_places_denial_rejects_a_mistaken_model_tool(self):
        result = normalize_decision({"tool": "use_saved_places", "arguments": {"mode": "replace"}},
                                    message="不用按我的收藏来安排", context=self.context())
        self.assertEqual(result["tool"], "chat")

    def test_unrelated_reservation_denial_does_not_reject_a_saved_places_proposal(self):
        proposal = {"tool": "use_saved_places", "arguments": {"mode": "append"}}
        self.assertEqual(normalize_decision(proposal, message="不用预约，按我的收藏安排", context=self.context()), proposal)

    def test_short_answer_uses_structured_slot_and_never_reply_wording(self):
        context = self.context()
        context["pending_question"] = {"slot": "lodging_code", "place_codes": []}
        context["conversation"] = [{"role": "assistant", "content": "还需要最晚返回？"}]
        patch = self.normalize("五一广场附近", {"lodging_code": "START", "deadline": "08:00"}, context)
        self.assertEqual(patch["lodging_code"], "START")
        self.assertNotIn("deadline", patch)

    def test_disagreeing_proposals_preserve_old_value_and_ask(self):
        result = normalize_decision({"tool": "batch", "arguments": {"calls": [
            {"tool": "update_plan", "arguments": {"budget_yuan": "80"}},
            {"tool": "update_plan", "arguments": {"budget_yuan": "90"}},
        ]}}, message="预算改一下", context=self.context())
        self.assertNotIn("budget_yuan", result["arguments"])
        self.assertIn("budget_yuan", result["arguments"]["uncertain_fields"])


class AssistantTurnTests(SimpleTestCase):
    def context(self):
        return {
            "today": "2026-11-12",
            "conditions": {"trip_date": "2026-11-13", "depart": "07:00:00", "deadline": "22:00:00",
                           "budget_yuan": "10000", "origin_code": "CS-START-PRESET-01"},
            "multiday": {"departure_date": "2026-11-13", "return_date": "2026-11-22"},
            "conversation": [{"role": "assistant", "content": "还需要住宿附近的地点。"}],
            "pending_question": {"slot": "lodging_code", "place_codes": []},
        }

    def test_unknown_uncertainty_is_metadata_not_an_invalid_trip(self):
        self.assertEqual(uncertain_fields(["return_date", "trip_mode", "departure_date", "unknown"]),
                         ["return_date", "trip_mode", "departure_date"])

    def test_lodging_answer_cannot_overwrite_departure_time(self):
        decision = {"tool": "update_plan", "arguments": {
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
        proposal = {"tool": "update_plan", "arguments": {"deadline": "21:00:00"}}
        result = normalize_decision({"tool": "batch", "arguments": {"calls": [proposal, *queries]}},
                                    message="顺便查一下湖南省博物馆和长沙生态动物园的门票，另外把最晚返回改成21点",
                                    context=self.context())
        calls = result["arguments"]["calls"]
        self.assertEqual(calls[0]["arguments"]["deadline"], "21:00:00")
        self.assertEqual(calls[1:], queries)
        self.assertNotIn("depart", calls[0]["arguments"])

    def test_explicit_single_day_and_budget_accept_sparse_proposal(self):
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {
                "trip_date": "2026-12-03", "trip_mode": "single", "budget_yuan": "200",
            }},
            message="改成12月3号出发，只玩一天，预算两百元", context=self.context(),
        )
        self.assertEqual(result["arguments"]["trip_date"], "2026-12-03")
        self.assertEqual(result["arguments"]["budget_yuan"], "200")
        self.assertEqual(result["arguments"]["trip_mode"], "single")
        self.assertEqual(result["tool"], "update_plan")

    def test_uncertain_proposal_keeps_old_date_without_local_override(self):
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {
                "uncertain_fields": ["return_date", "trip_mode", "unknown"],
                "return_date": "2026-11-22", "depart": "07:00:00", "deadline": "22:00:00",
            }},
            message="预算10000，早上七点出发，22号晚上十点前回来", context=self.context(),
        )
        patch = result["arguments"]
        self.assertNotIn("return_date", patch)
        self.assertEqual(patch["depart"], "07:00:00")
        self.assertEqual(patch["deadline"], "22:00:00")
        self.assertNotIn("departure_date", patch)
        self.assertEqual(patch["uncertain_fields"], ["return_date", "trip_mode"])

    def test_lookup_date_does_not_change_the_itinerary(self):
        result = {"tool": "find_places", "arguments": {"query": "湖南省博物馆", "trip_date": "2026-12-03"}}
        self.assertEqual(normalize_decision(result, message="湖南省博物馆12月3号开放吗", context=self.context()), result)

    def test_date_range_without_return_verb_keeps_both_dates(self):
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {
                "departure_date": "2026-11-14", "return_date": "2026-11-16",
            }},
            message="11月14日到16日在长沙玩，从五一广场出发", context=self.context(),
        )
        self.assertEqual(result["arguments"]["departure_date"], "2026-11-14")
        self.assertEqual(result["arguments"]["return_date"], "2026-11-16")

    def test_month_crossing_range_accepts_both_proposed_dates(self):
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {"trip_date": "2026-11-29", "return_date": "2026-12-02"}},
            message="11月29日到12月2日去玩", context=self.context(),
        )
        self.assertEqual(result["arguments"]["trip_date"], "2026-11-29")
        self.assertEqual(result["arguments"]["return_date"], "2026-12-02")

    def test_last_day_deadline_is_not_the_lodging_deadline(self):
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {"deadline": "22:00:00"}},
            message="最后一天晚上十点前返回", context=self.context(),
        )
        self.assertEqual(result["arguments"]["deadline"], "22:00:00")
        self.assertNotIn("daily_deadline", result["arguments"])

    def test_outside_trip_booking_date_is_rejected_deterministically(self):
        context = self.context()
        context["places"] = [{"name": "湖南省博物馆", "code": "CS-REAL-04"}]
        context["multiday"]["undated_reservation_codes"] = ["CS-REAL-04"]
        context["multiday"]["reservation_lines"] = ["2026-11-15 CS-REAL-26"]
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {"confirm_reservations": ["2026-11-12 CS-REAL-04"]}},
            message="湖南省博物馆是11月12号。", context=context,
        )
        self.assertNotIn("confirm_reservations", result["arguments"])
        self.assertIn("reservation_lines", result["arguments"]["uncertain_fields"])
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
        decision = {"tool": "update_plan", "arguments": {
            "origin_code": "CS-START-PRESET-01", "depart": "07:00:00", "deadline": "20:00:00",
            "return_date": "2026-11-30", "trip_mode": "multiday",
            "budget_yuan": "10000", "recommendation_action": "recommend",
        }}
        result = normalize_decision(
            decision,
            message="早上7点出发，后天晚上八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(result["tool"], "update_plan")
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
            {"tool": "update_plan", "arguments": {"origin_code": "CS-START-PRESET-01",
                "departure_date": "2026-11-25", "return_date": "2026-11-26"}},
            message="明天早上7点出发，后天晚上八点前回到，从五一广场出发，预算500",
            context=context,
        )
        self.assertEqual(cross_day["tool"], "update_plan")
        self.assertEqual(cross_day["arguments"]["departure_date"], "2026-11-25")
        self.assertEqual(cross_day["arguments"]["return_date"], "2026-11-26")

        next_day = normalize_decision(
            {"tool": "update_plan", "arguments": {"return_date": "2026-11-29"}},
            message="第二天晚上八点前回到",
            context={"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []},
        )
        self.assertEqual(next_day["tool"], "update_plan")
        self.assertEqual(next_day["arguments"]["return_date"], "2026-11-29")

        single_day = normalize_decision(
            {"tool": "update_plan", "arguments": {"origin_code": "CS-START-PRESET-01"}},
            message="早上7点出发，晚上八点前回到，从五一广场出发，预算500",
            context={"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []},
        )
        self.assertEqual(single_day["tool"], "update_plan")
        self.assertNotIn("return_date", single_day["arguments"])

    def test_delete_and_add_verbs_keep_candidate_must_and_excluded_updates(self):
        context = self.context()
        context["conditions"]["candidate_codes"] = ["CS-REAL-32", "CS-REAL-10", "CS-REAL-01", "CS-REAL-04"]
        context["conditions"]["must_visit_codes"] = ["CS-REAL-04", "CS-REAL-01"]
        context["conditions"]["excluded_codes"] = ["CS-REAL-23"]
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {
                "add_candidates": ["CS-REAL-32", "CS-REAL-10", "CS-REAL-04", "CS-REAL-21"],
                "add_must_visit": ["CS-REAL-04"],
                "exclude_places": ["CS-REAL-23", "CS-REAL-01"],
            }},
            message="长沙世界之窗删掉，加上长沙博物馆",
            context=context,
        )
        self.assertEqual(result["arguments"]["add_candidates"], ["CS-REAL-32", "CS-REAL-10", "CS-REAL-04", "CS-REAL-21"])
        self.assertEqual(result["arguments"]["add_must_visit"], ["CS-REAL-04"])
        self.assertEqual(result["arguments"]["exclude_places"], ["CS-REAL-23", "CS-REAL-01"])

    def test_booking_date_answer_supports_short_names_and_trailing_clock_times(self):
        context = {
            "today": "2026-11-24",
            "conditions": {"trip_date": "2026-11-28"},
            "multiday": {
                "departure_date": "2026-11-28", "return_date": "2026-11-30",
                "undated_reservation_codes": ["CS-REAL-04", "CS-REAL-21"],
            },
            "pending_question": {"slot": "reservations", "place_codes": ["CS-REAL-04", "CS-REAL-21"]},
            "places": [
                {"name": "湖南省博物馆", "code": "CS-REAL-04"},
                {"name": "长沙博物馆", "code": "CS-REAL-21"},
            ],
            "conversation": [],
        }
        result = normalize_decision(
            {"tool": "update_plan", "arguments": {"confirm_reservations": [
                "2026-11-28 CS-REAL-04", "2026-11-29 CS-REAL-21"]}},
            message="湖南博物馆是28号早上10点，长沙博物馆是29号下午五点",
            context=context,
        )
        self.assertEqual(result["arguments"]["confirm_reservations"], ["2026-11-28 CS-REAL-04", "2026-11-29 CS-REAL-21"])

    def test_model_interpreted_clock_is_not_changed_by_local_defaults(self):
        context = {"today": "2026-11-24", "conditions": {"trip_date": "2026-11-28"}, "conversation": []}
        evening = normalize_decision(
            {"tool": "update_plan", "arguments": {"origin_code": "CS-START-PRESET-01", "deadline": "20:00:00"}},
            message="早上7点出发，后天八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(evening["arguments"]["deadline"], "20:00:00")

        morning = normalize_decision(
            {"tool": "update_plan", "arguments": {"origin_code": "CS-START-PRESET-01", "deadline": "08:00:00"}},
            message="早上7点出发，后天早上八点前回到，从五一广场出发，预算10000",
            context=context,
        )
        self.assertEqual(morning["arguments"]["deadline"], "08:00:00")
