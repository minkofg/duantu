"""Saved places are personal bookmarks; planning imports are per trip."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.conf import settings
from pathlib import Path
import json
import os
import subprocess
from unittest.mock import patch
from django.urls import reverse

from catalog.models import Place
from . import test_assistant as support
from .assistant_turn import normalize_decision
from .models import CandidateEntry, Trip
from .test_realdata_business import ORIGIN, TEST_PASSWORD, V8ImportedCatalogMixin


class SavedPlacesTests(V8ImportedCatalogMixin, TestCase):
    send_model = support.DeepSeekAssistantTests.send_model

    def test_replace_keeps_booked_nonrequired_candidate(self):
        from .assistant_draft import DraftState, Reservation
        from .assistant_tools import catalog_for, draft_state, project_draft
        from .saved_places import use_saved_places
        self.save("CS-REAL-32")
        for day in (None, "2026-11-28"):
            with self.subTest(day=day):
                state = {}
                booking = Reservation("CS-REAL-04", day)
                project_draft(state, DraftState(departure_date="2026-11-28" if day else "",
                    candidate_codes=("CS-REAL-01", "CS-REAL-04"), reservations=(booking,)))
                notes = use_saved_places(owner=self.user, state=state, catalog=catalog_for(None), mode="replace")
                draft = draft_state(state)
                self.assertEqual(set(draft.candidate_codes), {"CS-REAL-04", "CS-REAL-32"})
                self.assertEqual(draft.reservations, (booking,))
                self.assertFalse(draft.must_visit_codes)
                self.assertIn("已预约", "".join(notes))
                self.assertIn("湖南省博物馆", "".join(notes))

    def save(self, code="CS-REAL-32", *, must=False, owner=None):
        return CandidateEntry.objects.create(owner=owner or self.user, place=Place.objects.get(code=code), is_must_visit=must)

    def test_import_reads_only_own_saves_and_ignores_legacy_global_must(self):
        entry = self.save(must=True)
        other = get_user_model().objects.create_user("other-saved-owner")
        self.save("CS-REAL-10", owner=other)
        page = self.client.get(reverse("planning:assistant"))
        self.assertFalse(page.context["values"].get("candidate_codes"))
        page = self.send_model(page, "按我收藏的景点安排。", [("use_saved_places", {})])
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-32"])
        self.assertFalse(page.context["values"].get("must_visit_codes"))
        self.assertContains(page, "湖南烈士公园")
        entry.refresh_from_db()
        self.assertTrue(entry.is_must_visit)
        self.assertEqual(CandidateEntry.objects.count(), 2)

    def test_model_reply_without_tool_does_not_execute_an_import(self):
        self.save()
        page = self.send_model(self.client.get(reverse("planning:assistant")), "用我的收藏规划行程。", [
            ("chat", {"reply":"我来按收藏安排"})])
        self.assertFalse(page.context["values"].get("candidate_codes"))

    def test_import_keeps_current_conditions_and_required_request(self):
        self.save("CS-REAL-26")
        self.save("CS-REAL-32", must=True)
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "11月21日从五一广场出发，上午9点走，晚上6点返回，单人门票预算100元，按收藏安排，美术馆必须去。", [
                ("update_plan", {"trip_date":"2026-11-21","origin_code":ORIGIN,"depart":"09:00","deadline":"18:00",
                 "budget_yuan":"100",'add_must_visit':["CS-REAL-26"]}),
                ("use_saved_places", {})])
        values = page.context["values"]
        self.assertEqual(set(values["candidate_codes"]), {"CS-REAL-26","CS-REAL-32"})
        self.assertEqual(values["must_visit_codes"], ["CS-REAL-26"])
        self.assertEqual(values["budget_yuan"], "100")
        self.assertEqual(values["depart"], "09:00:00")

    def test_replace_saves_keeps_required_and_never_restores_excluded_bookmarks(self):
        self.save("CS-REAL-26")
        self.save("CS-REAL-32")
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "28号去湖南省博物馆和长沙世界之窗，博物馆必去，不去湖南美术馆", [
                ("update_plan", {"trip_date": "2026-11-28", 'add_candidates': ["CS-REAL-04", "CS-REAL-01"],
                    'add_must_visit': ["CS-REAL-04"], 'exclude_places': ["CS-REAL-26"]})])
        page = self.send_model(page, "改用我的收藏替换其他候选", [("use_saved_places", {"mode": "replace"})])
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-04", "CS-REAL-32"])
        self.assertEqual(page.context["values"]["must_visit_codes"], ["CS-REAL-04"])
        self.assertEqual(page.context["values"]["excluded_codes"], ["CS-REAL-26"])
        page = self.send_model(page, "预算100元，其他不变", [("update_plan", {"budget_yuan": "100"})])
        frame = json.loads(self.last_transport.calls[0]["payload"]["messages"][0]["content"].split(
            "当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["conditions"]["candidate_codes"], ["CS-REAL-04", "CS-REAL-32"])
        self.assertEqual(frame["conditions"]["excluded_codes"], ["CS-REAL-26"])
        self.assertEqual(CandidateEntry.objects.filter(owner=self.user).count(), 2)

    def test_disabled_saves_and_current_exclusions_do_not_return(self):
        self.save()
        self.save("CS-REAL-26")
        disabled = Place.objects.get(code="CS-REAL-10")
        disabled.is_enabled = False
        disabled.save()
        self.save(disabled.code)
        page = self.client.get(reverse("planning:assistant"))
        session = self.client.session
        state = {"values": {}, "revision": None, "show_conditions": False}
        # Exercise a saved-place import starting from the old session format.
        state["values"]["excluded_codes"] = ["CS-REAL-26"]
        session["itinerary_assistant_new"] = state
        session.save()
        page = self.send_model(page, "按我的收藏规划。", [("use_saved_places", {})])
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-32"])
        self.assertEqual(CandidateEntry.objects.filter(owner=self.user).count(), 3)

    def test_empty_collection_explains_without_fabricating_candidates(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "按我收藏的景点安排。", [("use_saved_places", {})])
        self.assertContains(page, "还没有收藏")
        self.assertFalse(page.context["values"].get("candidate_codes"))

    def test_saved_page_has_direct_planning_action_and_no_global_must_control(self):
        self.save(must=True)
        page = self.client.get(reverse("planning:candidates"))
        self.assertContains(page, "我的收藏")
        self.assertNotContains(page, "设为必去")
        self.assertNotContains(page, "取消必去")
        self.assertContains(page, 'value="use_saved"')
        response = self.client.post(reverse("planning:assistant"), {
            "action":"use_saved", "request_key":page.context["assistant_form_key"], "draft_version": page.context["assistant_draft_version"]}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["values"]["candidate_codes"], ["CS-REAL-32"])

    def test_catalog_bookmark_keeps_return_page_and_does_not_allow_external_redirect(self):
        place = Place.objects.get(code="CS-REAL-32")
        url = reverse("catalog:place_detail", args=[place.code])
        self.assertContains(self.client.get(url), "收藏")
        response = self.client.post(reverse("planning:candidates"), {"action":"add","place_code":place.code,"next":url})
        self.assertRedirects(response, url)
        self.assertContains(self.client.get(url), "已收藏")
        featured = self.client.get(reverse("home")).context["featured"]
        self.assertTrue(next(row["saved"] for row in featured if row["place"].code == place.code))
        response = self.client.post(reverse("planning:candidates"), {"action":"add","place_code":place.code,"next":"https://outside.example/"})
        self.assertRedirects(response, reverse("planning:candidates"))

    def test_request_injection_does_not_duplicate_an_existing_saved_tool(self):
        original = {"tool":"use_saved_places", "arguments":{}}
        result = normalize_decision(original, message="按我的收藏安排。", context={"today":"2026-11-14"})
        calls = result["arguments"]["calls"] if result["tool"] == "batch" else [result]
        self.assertEqual(sum(call["tool"] == "use_saved_places" for call in calls), 1)

    def test_only_current_explicit_all_required_request_marks_all_saves(self):
        self.save("CS-REAL-26")
        self.save("CS-REAL-32")
        page = self.send_model(self.client.get(reverse("planning:assistant")), "按收藏安排。", [("use_saved_places", {"require_all":"yes"})])
        self.assertFalse(page.context["values"].get("must_visit_codes"))
        page = self.send_model(page, "我收藏的景点都必须去，按收藏安排。", [("use_saved_places", {"require_all": "yes"})])
        self.assertEqual(set(page.context["values"]["must_visit_codes"]), {"CS-REAL-26","CS-REAL-32"})

    def test_negative_all_required_phrase_does_not_force_bookmarks(self):
        self.save(must=True)
        page=self.send_model(self.client.get(reverse("planning:assistant")),"按我的收藏安排，收藏的都不必去。",[("use_saved_places",{"require_all":"yes"})])
        self.assertFalse(page.context["values"].get("must_visit_codes"))

    def test_workbench_has_per_trip_must_and_keeps_candidates_after_unsaving(self):
        entry=self.save(must=True)
        trip=self._trip("本次必去选择", "2026-11-21")
        data=self._condition_payload(trip,[entry.place.code],interest="自然",reservation_codes=[])
        data.update(must_visit_form="1",candidate_codes=[entry.place.code],must_visit_codes=[])
        review=self.client.post(reverse("planning:review_conditions",args=[trip.pk]),data)
        self.assertEqual(review.status_code,200)
        self.assertEqual(review.context["pending_payload"]["must_visit_codes"],[])
        confirmed=self.client.post(reverse("planning:confirm_conditions",args=[trip.pk]),data)
        self.assertEqual(confirmed.status_code,302)
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.must_visit_codes,[])
        entry.refresh_from_db()
        self.assertTrue(entry.is_must_visit)
        self.client.post(reverse("planning:candidates"),{"action":"remove","place_code":entry.place.code})
        response=self.client.get(reverse("planning:trip_detail",args=[trip.pk]))
        self.assertIn(entry.place.code,response.context["selected_candidate_codes"])
        self.assertEqual([p.code for p in response.context["candidate_places"]],[entry.place.code])
        self.assertEqual(response.context["other_dataset_candidate_count"],0)

    def test_collection_drives_generation_and_removing_save_keeps_adopted_trip(self):
        entry = self.save(must=True)
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "11月21日从五一广场出发，上午9点走，晚上6点返回，单人门票预算100元，按收藏安排。", [
                ("update_plan", {"trip_date":"2026-11-21","origin_code":ORIGIN,"depart":"09:00","deadline":"18:00","budget_yuan":"100"}),
                ("use_saved_places", {})])
        generated = self.client.post(reverse("planning:assistant"), {"action":"generate","request_key":page.context["form_key"], "draft_version": page.context["draft_version"]})
        self.assertEqual(generated.status_code, 302)
        result = self.client.get(generated.url)
        trip = result.context["trip"]
        self.assertEqual(trip.current_condition.candidate_codes, [entry.place.code])
        self.assertEqual(trip.current_condition.must_visit_codes, [])
        adopted = self.client.post(reverse("planning:guided_adopt", args=[trip.pk]), {
            "preview_id":result.context["latest_preview"].pk,"expected_revision":trip.revision,"request_key":"saved-trip-adopt"})
        self.assertEqual(adopted.status_code, 302)
        trip.refresh_from_db()
        self.assertIn(entry.place.code, trip.adopted_plan.order)
        self.client.post(reverse("planning:candidates"), {"action":"remove","place_code":entry.place.code})
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.candidate_codes, [entry.place.code])
        self.assertIn(entry.place.code, trip.adopted_plan.order)


class SavedPlacesBrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    def test_bookmark_to_chat_generation_adoption_and_removal(self):
        from aiadapter import DeepSeekClient, MockResponse, MockTransport
        from .test_ai_adapter import chat_body, config

        turns = [
            ("update_plan", {"trip_date":"2026-11-21","origin_code":ORIGIN,"depart":"09:00","deadline":"18:00","budget_yuan":"100"}),
            ("use_saved_places", {}),
            ("update_plan", {'add_must_visit':["CS-REAL-32"]}),
        ]
        responses=[]
        for name,arguments in turns:
            body=chat_body(None,finish_reason="tool_calls")
            body["choices"][0]["message"]["tool_calls"]=[{"id":"saved-tool","type":"function",
                "function":{"name":name,"arguments":json.dumps(arguments)}}]
            responses.append(MockResponse(body=body))
        cfg=config()
        transport=MockTransport(responses)
        output=Path(os.environ.get("TRAVEL_TEST_ARTIFACTS",str(settings.BASE_DIR/'.local-run')))/'saved-places'
        with (patch("planning.ai_services.build_client",return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config",return_value=cfg)):
            run=subprocess.run(["node",str(Path(__file__).with_name("saved_places_browser.cjs")),self.live_server_url,
                self.user.username,TEST_PASSWORD,str(output),reverse("catalog:place_detail",args=["CS-REAL-32"])],capture_output=True,encoding="utf-8",timeout=150)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        self.assertEqual(len(transport.calls),3)
        self.assertFalse(CandidateEntry.objects.filter(owner=self.user).exists())
        trip=Trip.objects.get(owner=self.user)
        self.assertIsNotNone(trip.adopted_plan_id)
        self.assertEqual(trip.current_condition.must_visit_codes,["CS-REAL-32"])
