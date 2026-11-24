import json
from dataclasses import replace
from unittest import TestCase

from . import assistant_draft
from .assistant_draft import DraftState, PendingQuestion, Reservation, validate_invariants


class T18DeferredBookingTests(TestCase):
    def test_uat3_exclusions_are_optional_and_commands_resolve_old_questions(self):
        from .assistant_tools import blocking_fields, project_draft
        ready = DraftState(departure_date="2026-11-28", origin_code="O", depart="09:00",
            deadline="18:00", budget_yuan="100", candidate_codes=("A",),
            uncertain_fields=("excluded_codes",), pending_question=PendingQuestion("excluded_codes"))
        self.assertTrue(assistant_draft.check_readiness(ready,
            reservation_requirements={"A": "not_required"}).ready)
        session = {}
        project_draft(session, ready)
        self.assertEqual(blocking_fields(session), [])
        cases = (
            ("excluded_codes", {"exclude_places": ["A"]}),
            ("excluded_codes", {"restore_places": ["X"]}),
            ("candidate_codes", {"add_candidates": ["B"]}),
            ("candidate_codes", {"remove_candidates": ["A"]}),
            ("candidate_codes", {"restore": ["X"]}),
            ("must_visit_codes", {"add_must_visit": ["A"]}),
            ("must_visit_codes", {"remove_must_visit": ["A"]}),
            ("must_visit_codes", {"toggle_must_visit": ["A"]}),
        )
        for slot, command in cases:
            with self.subTest(slot=slot, command=command):
                before = DraftState(candidate_codes=("A",), excluded_codes=("X",),
                    uncertain_fields=(slot,), pending_question=PendingQuestion(slot))
                after = assistant_draft.transition_draft(before, **command).state
                self.assertNotIn(slot, after.uncertain_fields)
                self.assertIsNone(after.pending_question)
        before = DraftState(candidate_codes=("A",), uncertain_fields=("candidate_codes", "excluded_codes"))
        self.assertEqual(assistant_draft.transition_draft(before, replace_candidates=["B"]).state.uncertain_fields, ())
        for command in ({"add_candidates": []}, {"add_candidates": ["X"]},
                        {"restore": ["X"], "exclude": ["X"]}):
            before = DraftState(excluded_codes=("X",), uncertain_fields=("candidate_codes",))
            self.assertIn("candidate_codes", assistant_draft.transition_draft(before, **command).state.uncertain_fields)
        before = DraftState(excluded_codes=("X",), uncertain_fields=("must_visit_codes",))
        self.assertIn("must_visit_codes", assistant_draft.transition_draft(before, add_must_visit=["X"]).state.uncertain_fields)

    def test_uat_summary_uses_public_origin_and_chinese_reservation_preference(self):
        from types import SimpleNamespace
        from .assistant_tools import change_summary
        catalog = {"origins": [SimpleNamespace(code="CS-START-PRESET-01",
            name="研究预设市区出发点（五一广场一带·公开地名参考）")]}
        self.assertEqual(change_summary(DraftState(), DraftState(origin_code="CS-START-PRESET-01"), catalog),
                         "已更新，出发地点改为五一广场附近。")
        for value, label in (("not_required", "仅选免预约"), ("any", "不限预约"), ("", "无")):
            before = DraftState(reservation_preference="any" if not value else "")
            after = DraftState(reservation_preference=value)
            with self.subTest(value=value):
                self.assertIn("预约偏好改为" + label, change_summary(before, after))

    def test_t22_summary_formats_times_money_additions_and_clears(self):
        from .assistant_tools import change_summary
        for field, label in (("depart", "出发时间"), ("deadline", "最晚返回"),
                             ("daily_depart", "每天出发时间"), ("daily_deadline", "每天回住宿时间")):
            with self.subTest(field=field):
                added = replace(DraftState(), **{field: "09:00:00"})
                self.assertEqual(change_summary(DraftState(), added), f"已更新，{label}改为09:00。")
                precise = replace(added, **{field: "09:00:30"})
                self.assertEqual(change_summary(added, precise), f"已更新，{label}改为09:00:30（原为09:00）。")
                self.assertEqual(change_summary(added, DraftState()), f"已更新，{label}改为无（原为09:00）。")
        added = DraftState(budget_yuan="300")
        self.assertEqual(change_summary(DraftState(), added), "已更新，单人门票预算改为300 元。")
        self.assertEqual(change_summary(added, DraftState(budget_yuan="0")),
                         "已更新，单人门票预算改为0 元（原为300 元）。")
        self.assertEqual(change_summary(added, DraftState()), "已更新，单人门票预算改为无（原为300 元）。")

    def test_t22_summary_keeps_every_business_field_and_collection_clears(self):
        from .assistant_tools import change_summary
        examples = (
            ("trip_mode", "multiday", "行程类型改为跨日"),
            ("departure_date", "2026-11-28", "出游日期改为2026-11-28"),
            ("return_date", "2026-11-29", "返程日期改为2026-11-29"),
            ("origin_code", "O", "出发地点改为O"), ("lodging_code", "H", "住宿附近的地点改为H"),
            ("reservation_preference", "any", "预约偏好改为不限预约"),
            ("interest_tags", ("历史",), "兴趣偏好改为历史"),
            ("candidate_codes", ("A", "B"), "想去的景点改为A、B"),
            ("recommended_codes", ("A",), "推荐景点改为A"),
            ("must_visit_codes", ("A",), "必去景点改为A"),
            ("excluded_codes", ("X",), "排除景点改为X"),
            ("seed_order", ("B", "A"), "景点顺序改为B、A"),
            ("rest_intervals", ((36000, 39600, "午休"),), "休息时段改为36000、39600、午休"),
            ("rest_node_codes", ("O",), "休息地点改为O"),
            ("reservations", (Reservation("A"), Reservation("B", "2026-11-28")),
             "预约情况改为A（日期待确认）、B（2026-11-28）"),
        )
        for field, value, expected in examples:
            with self.subTest(field=field):
                after = replace(DraftState(), **{field: value})
                self.assertEqual(change_summary(DraftState(), after), "已更新，" + expected + "。")
                if field != "trip_mode":
                    cleared = change_summary(after, DraftState())
                    self.assertIn("改为无（原为", cleared)
        self.assertEqual(change_summary(DraftState(trip_mode="multiday"), DraftState()), "已更新，行程类型改为单日。")
        self.assertEqual(change_summary(DraftState(), DraftState(version=1,
            pending_question=PendingQuestion("budget_yuan"), uncertain_fields=("budget_yuan",))), "")

    def test_t22_single_undated_booking_reply_requests_travel_date(self):
        from types import SimpleNamespace
        from .assistant_tools import planning_reply, draft_readiness, project_draft
        place = SimpleNamespace(code="M", name="博物馆", version=SimpleNamespace(
            requires_reservation_status="known", requires_reservation=True))
        catalog = {"attractions": [place]}
        draft = DraftState(candidate_codes=("M",), reservations=(Reservation("M"),))
        session = {}
        project_draft(session, draft)
        reply = planning_reply(session, catalog, draft, draft_readiness(draft, catalog))
        self.assertIn("已记录博物馆已预约，请补充出游日期", reply)
        self.assertNotIn("需预约，目前尚未确认", reply)

    def test_recommendation_budget_ignores_optional_old_candidates(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from .assistant_tools import apply_recommendations, project_draft, draft_state
        places = [SimpleNamespace(code=code, version=SimpleNamespace(ticket_cents=ticket,
            ticket_status="known", requires_reservation=False, requires_reservation_status="known"),
            tags=Mock(all=lambda: [])) for code, ticket in (("OLD", 50000), ("NEW", 3000))]
        for action in ("recommend", "replace"):
            with self.subTest(action=action):
                session = {}
                project_draft(session, DraftState(candidate_codes=("OLD",), budget_yuan="50"))
                apply_recommendations(session, {"attractions": places}, action)
                self.assertIn("NEW", draft_state(session).candidate_codes)

    def test_summary_covers_state_changes_including_clears(self):
        from .assistant_tools import change_summary
        before = DraftState(origin_code="A", candidate_codes=("X",))
        after = DraftState(origin_code="B", trip_mode="multiday", lodging_code="H",
            daily_depart="08:00:00", daily_deadline="19:00:00", must_visit_codes=("Y",),
            candidate_codes=("Y",), excluded_codes=("X",))
        summary = change_summary(before, after)
        for value in ("B", "H", "08:00", "19:00", "Y", "X", "跨日"):
            self.assertIn(value, summary)

    def test_single_day_booking_settles_when_date_is_supplied(self):
        first = assistant_draft.transition_draft(DraftState(), {"budget_yuan": "100"},
            add_candidates=["A"], confirm_reservations=["A"]).state
        self.assertEqual(first.reservations, (Reservation("A"),))
        first = replace(first, pending_question=PendingQuestion("reservations", ("A",)))
        settled = assistant_draft.transition_draft(first, {"departure_date": "2026-11-28"}).state
        self.assertEqual(settled.reservations, (Reservation("A", "2026-11-28"),))
        self.assertEqual(settled.budget_yuan, "100")
        self.assertIsNone(settled.pending_question)


class DraftSessionTests(TestCase):
    def test_relax_keeps_one_place_and_all_committed_places(self):
        from .assistant_tools import apply_recommendations, draft_state, project_draft
        cases = [
            (DraftState(candidate_codes=("A",)), ("A",)),
            (DraftState(candidate_codes=("A", "B"), must_visit_codes=("A",),
                        reservations=(Reservation("B"),)), ("A", "B")),
            (DraftState(candidate_codes=("A", "B", "C", "D"),
                        reservations=(Reservation("D"),)), ("D", "A", "B")),
        ]
        for draft, expected in cases:
            with self.subTest(draft=draft):
                state = {}
                project_draft(state, draft)
                notes = apply_recommendations(state, {}, "relax")
                self.assertEqual(draft_state(state).candidate_codes, expected)
                self.assertEqual(draft_state(state).reservations, draft.reservations)
                self.assertIn("已预约", "".join(notes))
                if expected == draft.candidate_codes:
                    self.assertEqual(draft_state(state), draft)
                    self.assertIn("尚未减少", "".join(notes))

    def test_compatibility_projections_cannot_overwrite_canonical_draft(self):
        from .assistant_tools import draft_state, project_draft

        draft = DraftState.from_session_dict({"trip_mode": "multiday", "departure_date": "2026-11-28",
            "return_date": "2026-11-30", "candidate_codes": ["A"], "excluded_codes": ["X"],
            "reservations": [{"code": "A"}], "uncertain_fields": ["budget_yuan"]})
        session = {}
        project_draft(session, draft)
        session["values"].update(candidate_codes=["X"], excluded_codes=[])
        session["multiday"]["undated_reservation_codes"] = []
        session["uncertain_fields"] = []
        self.assertEqual(draft_state(session), draft)
        project_draft(session, draft_state(session))
        self.assertEqual(session["values"]["candidate_codes"], ["A"])
        self.assertEqual(session["values"]["excluded_codes"], ["X"])
        self.assertEqual(session["multiday"]["undated_reservation_codes"], ["A"])
        self.assertEqual(session["uncertain_fields"], ["budget_yuan"])

    def test_legacy_multiday_session_migrates_and_round_trips(self):
        session = {
            "revision": 31,
            "values": {
                "trip_date": "2026-11-28", "candidate_codes": ["A", "B", "X"],
                "recommended_codes": ["C", "X"], "must_visit_codes": ["A", "D", "X"],
                "excluded_codes": ["X"], "reservation_codes": ["D"],
                "origin_code": "START", "depart": "07:00", "deadline": "20:00",
                "budget_yuan": "0", "interest_tags": ["历史"], "seed_order": ["X", "B"],
                "rest_intervals": [[36000, 39600, "午休"]], "rest_node_codes": ["START"],
            },
            "multiday": {
                "departure_date": "2026-11-29", "return_date": "2026-12-02",
                "lodging_code": "HOTEL", "daily_depart": "08:30", "daily_deadline": "18:30",
                "reservation_lines": [
                    "2026-11-29 A", "A|2026-11-29", "B:2026-11-30", "2026-12-01，A",
                    "2026-12-02/C", "2026-11-31 A", "2026-11-30 X", "2026-12-03 D",
                    "2026-11-30 2026-12-01", "A 2026-11-30 08:00", None, 17, "A",
                ],
                "undated_reservation_codes": ["A", "D", "X", "OUT"],
            },
            "uncertain_fields": ["lodging_code", "not_a_slot", 42],
        }
        draft = DraftState.from_session_dict(session)
        self.assertEqual(draft.version, 0)
        self.assertEqual(draft.trip_mode, "multiday")
        self.assertEqual(draft.departure_date, "2026-11-29")
        self.assertEqual(draft.return_date, "2026-12-02")
        self.assertEqual(draft.lodging_code, "HOTEL")
        self.assertEqual(draft.daily_depart, "08:30:00")
        self.assertEqual(draft.daily_deadline, "18:30:00")
        self.assertEqual(draft.budget_yuan, "0")
        self.assertEqual(draft.interest_tags, ("历史",))
        self.assertEqual(draft.rest_intervals, ((36000, 39600, "午休"),))
        self.assertEqual(draft.rest_node_codes, ("START",))
        self.assertEqual(draft.candidate_codes, ("A", "B", "C", "D"))
        self.assertEqual(draft.recommended_codes, ("C",))
        self.assertEqual(draft.must_visit_codes, ("A", "D"))
        self.assertEqual(draft.seed_order, ("B",))
        self.assertEqual(draft.reservations, (
            Reservation("A", "2026-11-29"), Reservation("B", "2026-11-30"),
            Reservation("A", "2026-12-01"), Reservation("C", "2026-12-02"),
            Reservation("D"),
        ))
        self.assertEqual(draft.pending_question, PendingQuestion("lodging_code"))
        self.assertTrue(validate_invariants(draft))
        encoded = json.loads(json.dumps(draft.to_session_dict(), allow_nan=False))
        self.assertEqual(DraftState.from_session_dict(encoded), draft)

    def test_legacy_single_day_and_malformed_session(self):
        draft = DraftState.from_session_dict({
            "version": 9,
            "values": {
                "trip_date": "2026-11-28", "candidate_codes": ["A", "X", {}, "A"],
                "reservation_codes": ["A", "X", "OUT"], "excluded_codes": ["X"],
            },
            "multiday": [],
        })
        self.assertEqual(draft.version, 9)
        self.assertEqual(draft.trip_mode, "single")
        self.assertEqual(draft.candidate_codes, ("A",))
        self.assertEqual(draft.reservations, (Reservation("A", "2026-11-28"),))
        self.assertTrue(validate_invariants(draft))
        for session in (None, [], {"values": 17, "multiday": None, "version": True}):
            with self.subTest(session=session):
                self.assertEqual(DraftState.from_session_dict(session), DraftState())


class DraftTransitionTests(TestCase):
    def setUp(self):
        self.draft = DraftState.from_session_dict({
            "trip_mode": "multiday", "departure_date": "2026-11-28",
            "return_date": "2026-12-02", "lodging_code": "HOTEL", "daily_depart": "09:00",
            "daily_deadline": "18:00", "candidate_codes": ["A", "B", "C"],
            "recommended_codes": ["A", "B"], "must_visit_codes": ["A", "B"],
            "seed_order": ["B", "A", "C"], "version": 4,
            "reservations": ["A|2026-11-28", "2026-12-02 B", {"code": "C", "day": None}],
        })

    def transition(self, state, patch=None, **actions):
        result = assistant_draft.transition_draft(state, patch, **actions)
        self.assertTrue(validate_invariants(result.state))
        return result

    def test_exclusion_wins_over_echoes_and_only_explicit_restore_reopens(self):
        old = self.draft
        echoed = {
            "candidate_codes": ["A", "B", "C"], "recommended_codes": ["A", "B", "C"],
            "must_visit_codes": ["A", "B", "C"], "excluded_codes": ["A", "C"],
        }
        result = self.transition(
            old, echoed, confirm_reservations=["2026-11-29 A", Reservation("C")], restore=["A"],
        )
        self.assertEqual(result.state.candidate_codes, ("B",))
        self.assertEqual(result.state.recommended_codes, ("B",))
        self.assertEqual(result.state.must_visit_codes, ("B",))
        self.assertEqual(result.state.seed_order, ("B",))
        self.assertEqual(result.state.reservations, (Reservation("B", "2026-12-02"),))
        self.assertEqual(result.state.excluded_codes, ("A", "C"))
        self.assertEqual([(item.code, item.day, item.reason) for item in result.removals], [
            ("A", "2026-11-28", "excluded_place"), ("C", None, "excluded_place"),
        ])
        self.assertTrue(any(item.code == "A" and item.reason == "excluded_place" for item in result.rejected))
        self.assertEqual(old.candidate_codes, ("A", "B", "C"))
        self.assertEqual(result.state.version, 5)
        self.assertIn("reservations", {change.field for change in result.changes})

        echo_later = {**echoed, "excluded_codes": []}
        replay = self.transition(result.state, echo_later, add_candidates=["A"])
        self.assertEqual(replay.state, result.state)
        self.assertEqual(replay.changes, ())
        restored = self.transition(replay.state, restore=["A"]).state
        self.assertEqual(restored.candidate_codes, ("B", "A"))
        self.assertEqual(restored.excluded_codes, ("C",))
        self.assertEqual(restored.must_visit_codes, ("B",))
        self.assertEqual(restored.reservations, (Reservation("B", "2026-12-02"),))

    def test_candidate_replacement_toggle_and_explicit_cancellation(self):
        result = self.transition(self.draft, {"candidate_codes": ["C"]}, add_candidates=["D"])
        self.assertEqual(result.state.candidate_codes, ("C", "D"))
        self.assertEqual(result.state.recommended_codes, ())
        self.assertEqual(result.state.must_visit_codes, ())
        self.assertEqual(result.state.reservations, (Reservation("C"),))
        self.assertEqual({item.reason for item in result.removals}, {"not_a_candidate"})
        result = self.transition(result.state, {"must_visit_codes": ["E"]}, toggle_must_visit=["C"])
        self.assertEqual(result.state.must_visit_codes, ("E", "C"))
        self.assertEqual(result.state.candidate_codes, ("C", "D", "E"))
        result = self.transition(result.state, toggle_must_visit=["C", "OUT"],
                                 confirm_reservations=["C,2026-11-29", "D:2026-11-30", "bad", "OUT|2026-11-29"])
        self.assertEqual(result.state.must_visit_codes, ("E",))
        self.assertEqual(result.state.reservations, (Reservation("C", "2026-11-29"), Reservation("D", "2026-11-30")))
        self.assertEqual({item.reason for item in result.rejected}, {"not_a_candidate", "invalid_reservation"})
        result = self.transition(result.state, confirm_reservations=["C|2026-11-29"],
                                 cancel_reservations=["2026-11-29 C", "D"])
        self.assertEqual(result.state.reservations, ())
        self.assertEqual({item.reason for item in result.removals}, {"cancelled"})

    def test_recommendation_commands_keep_required_and_never_restore_exclusions(self):
        draft = self.transition(self.draft, exclude=["C"]).state
        draft = self.transition(draft, {"excluded_codes": ["X"]}).state
        added = self.transition(draft, recommendation_action="recommend", recommendations=["C", "D"],
                                restore=["C"]).state
        self.assertEqual(added.candidate_codes, ("A", "B", "D"))
        self.assertEqual(added.excluded_codes, ("C", "X"))
        replaced = self.transition(added, recommendation_action="replace", recommendations=["C", "E"]).state
        self.assertEqual(replaced.candidate_codes, ("A", "B", "E"))
        self.assertEqual(replaced.must_visit_codes, ("A", "B"))
        self.assertEqual(replaced.excluded_codes, ("C", "X"))
        self.assertEqual(replaced.reservations, (Reservation("A", "2026-11-28"), Reservation("B", "2026-12-02")))

    def test_cancel_booking_code_clears_undated_or_all_dated_records_and_question(self):
        undated = self.transition(self.draft, pending_question=PendingQuestion("reservations", ("C",))).state
        cancelled = self.transition(undated, cancel_reservations=["C"]).state
        self.assertNotIn("C", {booking.code for booking in cancelled.reservations})
        self.assertIsNone(cancelled.pending_question)
        dated = self.transition(cancelled, confirm_reservations=["2026-11-29 C", "2026-11-30 C"]).state
        cancelled = self.transition(dated, cancel_reservations=["C"]).state
        self.assertEqual(cancelled.reservations, (Reservation("A", "2026-11-28"), Reservation("B", "2026-12-02")))

    def test_date_and_mode_changes_keep_only_applicable_bookings(self):
        old = self.draft
        extended = self.transition(old, {"departure_date": "2026-11-27", "return_date": "2026-12-04"})
        self.assertEqual(extended.state.reservations, old.reservations)
        self.assertEqual(extended.removals, ())
        shortened = self.transition(extended.state, {"departure_date": "2026-11-29", "return_date": "2026-12-03"})
        self.assertEqual(shortened.state.reservations, (Reservation("B", "2026-12-02"), Reservation("C")))
        self.assertEqual((shortened.removals[0].code, shortened.removals[0].day), ("A", "2026-11-28"))
        self.assertIn("2026-11-28", shortened.removals[0].message)
        self.assertIn("A", shortened.removals[0].message)
        trimmed = self.transition(shortened.state, {"return_date": "2026-12-01"})
        self.assertEqual(trimmed.state.reservations, (Reservation("C"),))
        self.assertEqual((trimmed.removals[0].code, trimmed.removals[0].day), ("B", "2026-12-02"))

        single = self.transition(extended.state, {"trip_mode": "single", "trip_date": "2026-12-02"})
        self.assertEqual(single.state.reservations, (Reservation("B", "2026-12-02"), Reservation("C", "2026-12-02")))
        self.assertEqual(single.state.return_date, "")
        self.assertEqual(single.state.lodging_code, "")
        self.assertEqual(single.state.daily_depart, "")
        self.assertEqual(single.state.daily_deadline, "")
        self.assertEqual(single.removals[0].reason, "outside_trip_dates")
        back = self.transition(single.state, {
            "trip_mode": "multiday", "departure_date": "2026-11-27", "return_date": "2026-12-04",
        })
        self.assertEqual(back.state.reservations, single.state.reservations)
        moved = self.transition(single.state, {"departure_date": "2026-12-03"})
        self.assertEqual(moved.state.reservations, ())
        self.assertEqual(moved.removals[0].day, "2026-12-02")

    def test_uncertain_updates_preserve_old_values_and_query_facts_are_independent(self):
        facts = [{"date": "2026-11-30", "prices": [80]}]
        unchanged = self.transition(self.draft, query_facts=facts)
        self.assertEqual(unchanged.state, self.draft)
        self.assertEqual(unchanged.changes, ())
        facts[0]["prices"].append(90)
        self.assertEqual(unchanged.query_facts, ({"date": "2026-11-30", "prices": [80]},))
        result = self.transition(self.draft, {"trip_date": "2026-11-30", "budget_yuan": "NaN"},
                                 uncertain_fields=["trip_date"])
        self.assertEqual(result.state.departure_date, "2026-11-28")
        self.assertEqual(result.state.budget_yuan, "")
        self.assertEqual(result.state.pending_question, PendingQuestion("departure_date"))
        self.assertIn(PendingQuestion("departure_date"), result.pending_confirmations)
        self.assertIn(PendingQuestion("reservations", ("C",)), result.pending_confirmations)
        self.assertEqual(result.rejected[0].field, "budget_yuan")
        resolved = self.transition(result.state, {"departure_date": "2026-11-28"})
        self.assertIsNone(resolved.state.pending_question)
        self.assertEqual(resolved.state.uncertain_fields, ())

    def test_validator_rejects_cross_collection_and_booking_corruption(self):
        for state in (
            replace(self.draft, must_visit_codes=("OUT",)),
            replace(self.draft, excluded_codes=("A",)),
            replace(self.draft, recommended_codes=("OUT",), excluded_codes=("OUT",)),
            replace(self.draft, reservations=(Reservation("OUT"),)),
            replace(self.draft, reservations=(Reservation("A", "2026-11-31"),)),
            replace(self.draft, reservations=(Reservation("A", "2026-12-03"),)),
        ):
            with self.subTest(state=state), self.assertRaises(ValueError):
                validate_invariants(state)

    def test_reservation_question_tracks_only_its_unresolved_candidates(self):
        result = self.transition(
            self.draft, pending_question=PendingQuestion("reservations", ("C", "B")),
            uncertain_fields=["reservation_lines"],
        )
        self.assertIn(PendingQuestion("reservations", ("C", "B")), result.pending_confirmations)
        other_booking = self.transition(result.state, confirm_reservations=["A|2026-11-29"])
        self.assertEqual(other_booking.state.pending_question, result.state.pending_question)
        confirmed = self.transition(other_booking.state, confirm_reservations=["C|2026-11-30", "bad"])
        self.assertEqual(confirmed.state.pending_question, PendingQuestion("reservations", ("B",)))
        excluded = self.transition(confirmed.state, exclude=["B"])
        self.assertIsNone(excluded.state.pending_question)
        self.assertEqual(excluded.state.uncertain_fields, ())
        self.assertEqual(excluded.pending_confirmations, ())


class DraftReadinessTests(TestCase):
    def setUp(self):
        self.state = DraftState.from_session_dict({
            "departure_date": "2026-11-28", "origin_code": "START", "budget_yuan": 0,
            "depart": "09:00", "deadline": "18:00", "candidate_codes": ["A", "B"],
        })

    def readiness(self, update=None, requirements=None, **actions):
        state = assistant_draft.transition_draft(self.state, update, **actions).state
        return assistant_draft.check_readiness(
            state, reservation_requirements={} if requirements is None else requirements,
        )

    def test_required_fields_order_and_optional_uncertainty(self):
        empty = assistant_draft.check_readiness(DraftState(), reservation_requirements={})
        self.assertEqual(set(empty.missing_fields),
                         {"departure_date", "origin_code", "depart", "deadline", "budget_yuan", "candidate_codes"})
        self.assertFalse(empty.ready)
        self.assertTrue(self.readiness({"deadline": "09:00"}, uncertain_fields=["interest_tags"]).ready)
        self.assertTrue(self.readiness(uncertain_fields=["reservation_preference"]).ready)
        self.assertTrue(self.readiness(pending_question=PendingQuestion("reservation_preference")).ready)
        self.assertFalse(self.readiness({"deadline": "08:00"}).ready)
        self.assertFalse(self.readiness(uncertain_fields=["budget_yuan"]).ready)
        self.assertFalse(self.readiness(pending_question=PendingQuestion("budget_yuan")).ready)

    def test_multiday_limits_and_effective_daily_windows(self):
        multi = {"trip_mode": "multiday", "return_date": "2026-12-11", "lodging_code": "HOTEL"}
        valid = self.readiness(multi)
        self.assertTrue(valid.ready)
        self.assertEqual((valid.effective_daily_depart, valid.effective_daily_deadline), ("09:00:00", "18:00:00"))
        self.assertEqual(self.readiness({**multi, "return_date": ""}).missing_fields, ("return_date",))
        self.assertEqual(self.readiness({**multi, "lodging_code": ""}).missing_fields, ("lodging_code",))
        for edit, reason in (
            ({"return_date": "2026-12-12"}, "trip_length"),
            ({"return_date": "2026-11-28"}, "trip_length"),
            ({"return_date": "2026-11-27"}, "trip_length"),
            ({"depart": "19:00"}, "first_day_time_order"),
            ({"deadline": "08:00"}, "last_day_time_order"),
            ({"daily_depart": "12:00", "daily_deadline": "10:00"}, "daily_time_order"),
        ):
            with self.subTest(edit=edit):
                result = self.readiness({**multi, **edit})
                self.assertFalse(result.ready)
                self.assertIn(reason, {issue.reason for issue in result.issues})
        malformed = replace(self.state, trip_mode="multiday", return_date="2026-11-29",
                            lodging_code="HOTEL", daily_depart="24:00")
        result = assistant_draft.check_readiness(malformed, reservation_requirements={})
        self.assertIn(("daily_depart", "invalid_value"), {(issue.field, issue.reason) for issue in result.issues})

    def test_required_candidate_needs_a_dated_booking_even_with_optional_alternative(self):
        requirements = {"A": "required", "B": "not_required"}
        self.assertFalse(self.readiness(requirements=requirements).ready)
        pending = self.readiness(requirements=requirements, confirm_reservations=[Reservation("A")])
        self.assertFalse(pending.ready)
        self.assertEqual(pending.issues[0].message, "A需要确认预约日期。")
        self.assertFalse(self.readiness(requirements=requirements, confirm_reservations=["A|2026-11-29"]).ready)
        self.assertTrue(self.readiness(requirements=requirements, confirm_reservations=["A|2026-11-28"]).ready)
        result = self.readiness({"return_date": "2026-11-29", "lodging_code": "HOTEL"},
                                requirements, confirm_reservations=["A|2026-11-29"])
        self.assertTrue(result.ready)
