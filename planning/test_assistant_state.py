from unittest.mock import Mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .assistant_state import merge_constraints
from .errors import InvalidInput
from .models import AssistantDraft
from .multiday_views import MultiDayForm
from .test_realdata_business_v8 import ORIGIN, ROUTE_TODAY, V8ImportedCatalogMixin


BOOKED, OPEN = ROUTE_TODAY
MUSEUM = "CS-REAL-04"
GEOLOGY = "CS-REAL-22"


class AssistantConstraintTests(SimpleTestCase):
    def test_unused_single_day_field_cannot_clear_dated_bookings(self):
        values = {"trip_date": "2026-11-28", "candidate_codes": [BOOKED, OPEN]}
        dates = {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                 "reservation_lines": [f"2026-11-29 {BOOKED}", f"2026-11-29 {OPEN}"]}
        before = {"values": values, "multiday": dates}
        after = {"values": dict(values), "multiday": dict(dates)}
        merge_constraints(before, after, {}, {
            "reservation_codes": [], "reservation_lines": [f"2026-11-30 {BOOKED}"],
        })
        self.assertEqual(after["multiday"]["reservation_lines"], [f"2026-11-30 {BOOKED}", f"2026-11-29 {OPEN}"])

    def test_date_change_ignores_an_old_reservation_row_echoed_by_the_provider(self):
        values = {"trip_date": "2026-11-28", "candidate_codes": [BOOKED, OPEN]}
        previous_row = f"2026-11-30 {BOOKED}"
        before = {"values": values, "multiday": {"departure_date": "2026-11-28",
                  "return_date": "2026-11-30", "reservation_lines": [previous_row]}}
        after = {"values": dict(values), "multiday": {"departure_date": "2026-11-28", "return_date": "2026-11-29"}}
        notes = merge_constraints(before, after, {}, {"reservation_lines": [previous_row]})
        self.assertEqual(after["multiday"]["reservation_lines"], [])
        self.assertIn("超出", notes[0])

    def test_candidate_removal_takes_precedence_over_an_echoed_booking(self):
        before = {"values": {"trip_date": "2026-11-28", "candidate_codes": [BOOKED, OPEN],
                             "reservation_codes": [BOOKED]}}
        after = {"values": {**before["values"], "candidate_codes": [OPEN]}}
        notes = merge_constraints(before, after, {}, {"reservation_codes": [BOOKED]})
        self.assertEqual(after["values"]["reservation_codes"], [])
        self.assertIn("预约", notes[0])

    def test_possibly_stale_single_day_booking_cannot_override_multiday_rows(self):
        before = {
            "values": {"trip_date": "2026-11-28", "candidate_codes": [BOOKED, OPEN],
                       "reservation_codes": [OPEN]},
            "multiday": {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                         "reservation_lines": [f"2026-11-28 {BOOKED}"]},
        }
        after = {"values": dict(before["values"])}
        merge_constraints(before, after, {}, {})
        self.assertEqual(after["values"]["reservation_codes"], [BOOKED])

    def test_unparseable_reservation_requires_a_correction(self):
        before = {"values": {"trip_date": "2026-11-28", "candidate_codes": [BOOKED, OPEN],
                             "reservation_codes": [BOOKED]}}
        after = {"values": dict(before["values"])}
        with self.assertRaisesMessage(InvalidInput, "预约日期"):
            merge_constraints(before, after, {}, {"reservation_lines": [f"{OPEN} 28号上午"]})
        self.assertEqual(before["values"]["reservation_codes"], [BOOKED])


class AssistantStateTests(V8ImportedCatalogMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        self.page = self.client.get(self.url)

    def post(self, action, **fields):
        self.page = self.client.post(self.url, {
            "action": action, "request_key": self.page.context["request_keys"][action],
            "draft_version": self.page.context["draft_version"], **fields,
        })
        return self.page

    def turn(self, message, tool="plan_trip", **arguments):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": tool, "arguments": arguments})):
            return self.post("message", message=message)

    def start(self, **fields):
        self.turn("设置这次出游条件", **{
            "trip_date": "2026-11-28", "origin_code": ORIGIN, "depart": "09:00",
            "deadline": "22:00", "budget_yuan": "200", "candidate_codes": [BOOKED, OPEN],
            **fields,
        })

    def extend(self, end="2026-11-30", **fields):
        return self.turn("改为跨日，住在起点附近", "explain_multiday_request",
                         return_date=end, lodging_code=ORIGIN, **fields)

    def rows(self):
        return {row["place"].code: row for row in self.page.context["plan_card"]["places"]}

    def test_removing_candidate_releases_must_visit_reservation_and_rest_location(self):
        self.start(must_visit_codes=[BOOKED], reservation_codes=[BOOKED])
        draft = AssistantDraft.objects.get(owner=self.user)
        draft.state["values"].update(rest_intervals=[[43200, 45000, "午休"]], rest_node_codes=[BOOKED])
        draft.save(update_fields=["state"])
        page = self.turn("删掉第一个景点", candidate_codes=[OPEN])
        for label in ("必去", "预约", "固定休息地点"):
            self.assertIn(label, page.context["chat_turns"][-1]["reply"])
        self.assertFalse(page.context["values"]["must_visit_codes"])
        self.assertFalse(page.context["values"]["rest_node_codes"])
        self.assertTrue(page.context["can_generate"])
        self.turn("再加回第一个景点", candidate_codes=[BOOKED, OPEN])
        self.assertFalse(self.rows()[BOOKED]["reserved"])
        self.assertFalse(self.rows()[BOOKED]["must"])
        self.turn("仍然只留另一个景点", candidate_codes=[OPEN])
        self.assertEqual(self.post("generate").status_code, 302)

    def test_range_changes_and_mode_switches_preserve_only_applicable_confirmations(self):
        self.start(candidate_codes=[BOOKED, OPEN, MUSEUM, GEOLOGY], reservation_codes=[BOOKED])
        self.extend(reservation_lines=[f"2026-11-30 {MUSEUM}"], undated_reservation_codes=[GEOLOGY])
        self.assertEqual(self.rows()[BOOKED]["booked_dates"], ["2026-11-28"])
        self.extend("2026-12-01")
        self.assertTrue(self.rows()[GEOLOGY]["booking_date_pending"])
        self.assertEqual(self.rows()[MUSEUM]["booked_dates"], ["2026-11-30"])
        page = self.extend("2026-11-29")
        self.assertIn("超出", page.context["chat_turns"][-1]["reply"])
        self.assertFalse(self.rows()[MUSEUM]["reserved"])
        self.turn("改回单日", trip_mode="single")
        self.assertTrue(self.rows()[BOOKED]["reserved"])
        self.extend()
        self.assertFalse(self.rows()[MUSEUM]["reserved"])

    def test_single_day_mismatch_does_not_confirm_or_move_the_trip(self):
        self.start(candidate_codes=[MUSEUM, OPEN])
        page = self.turn("湖南省博物馆约到29号", trip_date="2026-11-29", reservation_codes=[MUSEUM])
        self.assertIn("预约日期", page.context["error"] or "")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-28")
        self.assertFalse(self.rows()[MUSEUM]["reserved"])

    def test_named_cancellation_clears_dated_and_pending_without_touching_others(self):
        self.start(candidate_codes=[MUSEUM, GEOLOGY, BOOKED, OPEN], reservation_codes=[BOOKED])
        self.extend(reservation_lines=[f"2026-11-29 {MUSEUM}"], undated_reservation_codes=[GEOLOGY])
        self.turn("湖南省地质博物馆还没预约", "chat", reply="收到。")
        self.assertFalse(self.rows()[GEOLOGY]["booking_date_pending"])
        self.turn("取消湖南省博物馆预约", "chat", reply="收到。")
        self.assertFalse(self.rows()[MUSEUM]["reserved"])
        self.assertTrue(self.rows()[BOOKED]["reserved"])
        self.assertTrue(self.page.context["can_generate"])

    def test_dated_patch_updates_only_mentioned_venue_and_accepts_times(self):
        self.start(candidate_codes=[MUSEUM, GEOLOGY, OPEN])
        self.extend(reservation_lines=[f"2026-11-28 {MUSEUM}", f"2026-11-29 {GEOLOGY}"])
        page = self.extend(reservation_lines=[f"{MUSEUM}|2026-11-30 10:00"])
        self.assertEqual(self.rows()[MUSEUM]["booked_dates"], ["2026-11-30"])
        self.assertEqual(self.rows()[GEOLOGY]["booked_dates"], ["2026-11-29"])
        self.assertIn("时段未参与核算", page.context["chat_turns"][-1]["reply"])
        page = self.extend(reservation_lines=[f"{MUSEUM} 不确定哪天"])
        self.assertIn("预约日期", page.context["error"] or "")
        self.assertEqual(self.rows()[MUSEUM]["booked_dates"], ["2026-11-30"])

    def test_replacement_selects_from_outside_existing_candidates_and_exclusions(self):
        existing = {BOOKED, OPEN, MUSEUM, GEOLOGY, "CS-REAL-10"}
        self.start(candidate_codes=sorted(existing))
        self.turn("换个景点", recommendation_action="replace", excluded_codes=[BOOKED])
        self.assertTrue(set(self.rows()) - existing)
        self.assertNotIn(BOOKED, self.rows())
        self.assertContains(self.page, "已根据现有资料补上推荐候选")
        candidates = list(self.rows())
        excluded = [place.code for place in self.page.context["places"] if place.code not in candidates]
        self.turn("再换个景点", recommendation_action="replace", excluded_codes=excluded)
        self.assertNotIn("已根据现有资料补上推荐候选", self.page.context["chat_turns"][-1]["reply"])
        self.assertIn("没有", self.page.context["chat_turns"][-1]["reply"])
        self.assertEqual(list(self.rows()), candidates)

    def test_range_limit_matches_form_and_optional_uncertainty_does_not_block(self):
        self.start(trip_date="2026-12-31", candidate_codes=[OPEN])
        self.extend("2027-01-13", uncertain_fields=["seed_order", "recommended_codes", "interest_tags"])
        self.assertTrue(self.page.context["can_generate"])
        self.assertContains(self.page, "2026-12-31 至 2027-01-13")
        form = self.page.context["multiday_form"]
        data = {**form.initial, "end_date": "2027-01-14"}
        catalog = {"origins": self.page.context["origins"], "attractions": self.page.context["places"]}
        self.assertTrue(MultiDayForm(form.initial, catalog=catalog).is_valid())
        self.assertIn("14", MultiDayForm(data, catalog=catalog).errors["end_date"][0])
        page = self.extend("2027-01-14")
        self.assertContains(page, "14 天")
        self.assertEqual(page.context["multiday"]["return_date"], "2027-01-13")
        self.assertEqual(self.post("generate").status_code, 302)

    def test_invalid_lodging_does_not_resolve_pending_confirmation(self):
        self.start(candidate_codes=[OPEN])
        self.extend(uncertain_fields=["lodging_code"])
        page = self.extend()
        self.assertTrue(page.context["can_generate"])
        self.turn("住宿地点待确认", "explain_multiday_request", uncertain_fields=["lodging_code"])
        page = self.turn("住在目录外地点", "explain_multiday_request", lodging_code="UNKNOWN")
        self.assertFalse(page.context["can_generate"])
        self.assertIn("住宿附近的地点", page.context["missing"])
