"""HTTP regressions for read-only rendering and versioned assistant submissions."""
import json
import re
from threading import Event, Thread
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.sessions.models import Session
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from .test_realdata_business import V8ImportedCatalogMixin
from .test_ai_adapter import chat_body, config
from .models import AiBudget, AiLedger, CandidateEntry, Trip
from aiadapter import DeepSeekClient, MockResponse, MockTransport
from catalog.models import Place


class AssistantPRGTests(V8ImportedCatalogMixin, TestCase):
    def test_stale_trip_revision_post_is_rejected_without_session_write(self):
        from .assistant_draft import DraftState
        from .assistant_tools import project_draft
        from .test_realdata_business import ORIGIN
        for asynchronous in (False, True):
            trip = Trip.objects.create(owner=self.user, name="旧页冲突", trip_date="2026-11-28")
            url = reverse("planning:assistant_trip", args=[trip.pk])
            key = f"itinerary_assistant_{trip.pk}"
            state = {"revision": trip.revision}
            project_draft(state, DraftState(version=4, origin_code=ORIGIN, budget_yuan="200"))
            session = self.client.session
            session[key] = state
            session.save()
            page = self.client.get(url)
            Trip.objects.filter(pk=trip.pk).update(revision=trip.revision + 1)
            before = Session.objects.get(pk=session.session_key).session_data
            with patch("planning.assistant_tools.interpret", return_value=("chat", {"reply": "旧提交"})) as interpret:
                response = self.client.post(url, self.data(page),
                    **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
            interpret.assert_not_called()
            self.assertEqual(response.status_code, 200 if asynchronous else 302)
            self.assertEqual(Session.objects.get(pk=session.session_key).session_data, before)
            if asynchronous:
                self.assertFalse(response.json()["ok"])
                self.assertIn("行程已更新", response.json()["error"])
            fresh = self.client.get(url)
            if not asynchronous:
                self.assertContains(fresh, "行程已更新")
            self.assertNotEqual(fresh.context["values"].get("budget_yuan"), "200")
            with patch("planning.assistant_tools.interpret", return_value=("chat", {"reply": "新页提交"})):
                accepted = self.client.post(url, self.data(fresh), HTTP_ACCEPT="application/json")
            self.assertTrue(accepted.json()["ok"], accepted.json()["error"])

    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")

    def data(self, page, **changes):
        return {"action": "message", "request_key": page.context["form_key"],
                "draft_version": page.context["draft_version"], "message": "你好", **changes}

    def test_t22_accepted_short_selection_restores_exclusion_without_regex_in_both_paths(self):
        from .assistant_draft import DraftState
        from .assistant_tools import apply_planning_instruction, catalog_for, draft_state, project_draft

        code = "CS-REAL-04"
        catalog = catalog_for(None)
        for command in ("add_candidates", "replace_candidates", "add_must_visit"):
            for message in ("省博加回来", "不要动物园省博加回来"):
                with self.subTest(command=command, message=message):
                    state = {}
                    project_draft(state, DraftState(excluded_codes=(code,)))
                    apply_planning_instruction(state, {command: [code]}, catalog, message=message)
                    self.assertIn(code, draft_state(state).candidate_codes)
                    self.assertNotIn(code, draft_state(state).excluded_codes)
                    if command == "add_must_visit":
                        self.assertIn(code, draft_state(state).must_visit_codes)
        for asynchronous in (False, True):
            session = self.client.session
            state = {"revision": None}
            project_draft(state, DraftState(excluded_codes=(code,)))
            session["itinerary_assistant_new"] = state
            session.save()
            page = self.client.get(self.url)
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {
                    "tool": "update_plan", "arguments": {"add_must_visit": [code]}}):
                response = self.client.post(self.url, self.data(page, message="不要动物园省博加回来且必去"),
                    **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
            self.assertEqual(response.status_code, 200 if asynchronous else 302)
            fresh = self.client.get(self.url)
            self.assertEqual(fresh.context["values"]["must_visit_codes"], [code])
            self.assertFalse(fresh.context["values"].get("excluded_codes"))

    def test_t22_recommendations_keep_excluded_places_excluded(self):
        from .assistant_draft import DraftState
        from .assistant_tools import apply_planning_instruction, apply_recommendations, catalog_for, draft_state, project_draft

        code, available = "CS-REAL-04", "CS-REAL-32"
        catalog = catalog_for(None)
        for place in catalog["attractions"]:
            place.version = place.latest_version()
        for action in ("recommend", "replace"):
            with self.subTest(action=action):
                state = {}
                project_draft(state, DraftState(excluded_codes=(code,)))
                apply_planning_instruction(state, {"recommendation_action": action,
                    "add_candidates": [code, available], "add_must_visit": [code],
                    "restore_places": [code]}, catalog, message="湖南省博物馆不要，推荐其他景点")
                self.assertIn(available, draft_state(state).candidate_codes)
                self.assertIn(code, draft_state(state).excluded_codes)
                self.assertNotIn(code, draft_state(state).candidate_codes)
                apply_recommendations(state, catalog, action)
                self.assertIn(code, draft_state(state).excluded_codes)
                self.assertNotIn(code, draft_state(state).candidate_codes)

    def test_t22_summary_is_readable_and_persisted_in_json_and_prg(self):
        for asynchronous in (False, True):
            session = self.client.session
            session.pop("itinerary_assistant_new", None)
            session.save()
            page = self.client.get(self.url)
            for arguments, expected in (
                ({"depart": "09:00", "budget_yuan": "300"}, ("出发时间改为09:00", "单人门票预算改为300 元")),
                ({"depart": "10:00", "budget_yuan": "200"}, ("出发时间改为10:00（原为09:00）", "单人门票预算改为200 元（原为300 元）")),
                ({"depart": "", "budget_yuan": ""}, ("出发时间改为无（原为10:00）", "单人门票预算改为无（原为200 元）")),
            ):
                with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {
                        "tool": "update_plan", "arguments": arguments}):
                    response = self.client.post(self.url, self.data(page, message="更新条件"),
                        **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
                self.assertEqual(response.status_code, 200 if asynchronous else 302)
                page = self.client.get(self.url)
                reply = page.context["chat_turns"][-1]["reply"]
                for fragment in expected:
                    self.assertIn(fragment, reply)
                    if asynchronous:
                        self.assertIn(fragment, response.json()["transcript_html"])
                self.assertNotIn("（原为无）", reply)
                self.assertNotIn(":00:00", reply)

    def test_gets_are_read_only_including_legacy_and_saved_places(self):
        for stored in (None, {"values": {"budget_yuan": "100", "rest_slots": [["12:00", "13:00"]]},
                              "revision": None, "show_conditions": True, "manual_open": True}):
            session = self.client.session
            if stored is not None:
                session["itinerary_assistant_new"] = stored
                session.save()
            before = Session.objects.get(pk=session.session_key).session_data
            keys = []
            for url in (self.url, self.url + "?local=1", reverse("planning:candidates")):
                response = self.client.get(url)
                self.assertNotIn("manual_open", response.context)
                self.assertNotIn("multiday_form", response.context)
                self.assertFalse(response.wsgi_request.session.modified)
                self.assertEqual(Session.objects.get(pk=session.session_key).session_data, before)
                keys.append(response.context.get("form_key", response.context.get("assistant_form_key")))
            self.assertEqual(len(set(keys)), 3)

    def test_chat_prg_refresh_and_same_key_replay(self):
        page = self.client.get(self.url)
        data = self.data(page)
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "你好呀"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            response = self.client.post(self.url, data)
            self.assertRedirects(response, self.url)
            replay = self.client.post(self.url, data)
            self.assertRedirects(replay, self.url)
            self.assertRedirects(self.client.post(self.url, {**data, "draft_version": 1}), self.url)
        self.assertEqual(provider.call_count, 1)

        for _ in range(2):
            page = self.client.get(self.url)
            self.assertEqual(len(page.context["chat_turns"]), 1)
            self.assertContains(page, "你好呀")
            self.assertEqual(page.context["draft_version"], 1)
            self.assertFalse(page.wsgi_request.session.modified)
        stored = self.client.session["itinerary_assistant_new"]
        self.assertEqual(stored["version"], stored["draft"]["version"])

    def test_t21_async_query_lifecycle_and_unavailable_are_read_only_on_error(self):
        Trip.objects.create(owner=self.user, name="查询行程", trip_date="2026-11-28")
        for tool, arguments, places, trips in (
            ("find_places", {"query": "CS-REAL-32"}, True, False),
            ("find_trips", {}, False, True),
            ("chat", {"reply": "继续对话"}, False, False),
        ):
            page = self.client.get(self.url)
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": tool, "arguments": arguments}):
                response = self.client.post(self.url, self.data(page), HTTP_ACCEPT="application/json")
            data = response.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["has_place_results"], places)
            self.assertEqual(data["has_trip_results"], trips)
            self.assertFalse(data["has_plan_card"])
            self.assertEqual(data["plan_card_html"].strip(), "")
            self.assertEqual(data["message_text"], "")
        from .assistant_tools import AssistantUnavailable
        before = Session.objects.get(pk=self.client.session.session_key).session_data
        with patch("planning.assistant_tools.interpret", side_effect=AssistantUnavailable):
            response = self.client.post(self.url, self.data(self.client.get(self.url), message="保留输入"),
                                        HTTP_ACCEPT="application/json")
        self.assertFalse(response.json()["ok"])
        self.assertTrue(response.json()["show_fallback_links"])
        self.assertEqual(response.json()["message_text"], "保留输入")
        self.assertNotIn("assistant_error", response.cookies)
        self.assertFalse(response.wsgi_request.session.modified)
        self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)

    def test_t21_async_chat_replay_and_conflict_return_latest_snapshot(self):
        original = self.data(self.client.get(self.url))
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "异步收到"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            response = self.client.post(self.url, original, HTTP_ACCEPT="application/json")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["draft_version"], 1)
            self.assertEqual(data["message_text"], "")
            self.assertIn("异步收到", data["transcript_html"])
            self.assertEqual(response["Cache-Control"], "no-store")
            before = Session.objects.get(pk=self.client.session.session_key).session_data
            for fields, error in (({}, None), ({"message": "不同输入"}, "不同内容"),
                                  ({"request_key": uuid4().hex}, "版本冲突")):
                result = self.client.post(self.url, {**original, **fields},
                                          HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(result.status_code, 200)
                snapshot = result.json()
                self.assertEqual(snapshot["ok"], error is None)
                self.assertEqual(snapshot["draft_version"], 1)
                self.assertIn("异步收到", snapshot["transcript_html"])
                self.assertNotEqual(snapshot["request_key"], original["request_key"])
                if error:
                    self.assertIn(error, snapshot["error"])
                    self.assertEqual(snapshot["message_text"], fields.get("message", original["message"]))
                self.assertEqual(result["Cache-Control"], "no-store")
                self.assertNotIn("assistant_error", result.cookies)
                self.assertFalse(result.wsgi_request.session.modified)
                self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
            provider.return_value = {"tool": "chat", "arguments": {"reply": "这是更新的一轮"}}
            self.client.post(self.url, {"action": "message", "request_key": data["request_key"],
                             "draft_version": data["draft_version"], "message": "继续"}, HTTP_ACCEPT="application/json")
            before = Session.objects.get(pk=self.client.session.session_key).session_data
            replay = self.client.post(self.url, original, HTTP_ACCEPT="application/json")
            self.assertEqual(replay.json()["draft_version"], 2)
            self.assertIn("这是更新的一轮", replay.json()["transcript_html"])
            self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
        self.assertEqual(provider.call_count, 2)

    def test_old_version_and_same_key_changed_payload_are_refused_before_model(self):
        page = self.client.get(self.url)
        original = self.data(page)
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "已收到"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            self.assertEqual(self.client.post(self.url, original).status_code, 302)
            before = self.client.session["itinerary_assistant_new"]
            for data, error in (({**original, "request_key": uuid4().hex}, "版本冲突"),
                                ({**original, "message": "其他内容"}, "不同内容")):
                result = self.client.post(self.url, data)
                self.assertEqual(result.status_code, 302)
                self.assertFalse(result.wsgi_request.session.modified)
                result = self.client.get(result.url)
                self.assertIn(error, result.context["error"])
                self.assertEqual(result.context["message_text"], data["message"])
                self.assertEqual(result.context["draft_version"], 1)
                self.assertNotEqual(result.context["form_key"], original["request_key"])
                self.assertFalse(result.wsgi_request.session.modified)
                self.assertEqual(self.client.session["itinerary_assistant_new"], before)
        self.assertEqual(provider.call_count, 1)

    def test_invalid_metadata_and_failed_turn_do_not_write_session(self):
        page = self.client.get(self.url)
        original = self.data(page)
        before = Session.objects.get(pk=self.client.session.session_key).session_data
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": ""}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            for fields in ({"request_key": ""}, {"request_key": "bad"},
                           {"draft_version": ""}, {"draft_version": "-1"}, {"draft_version": "1.5"}, {}):
                result = self.client.post(self.url, {**original, **fields})
                self.assertEqual(result.status_code, 302)
                self.assertFalse(result.wsgi_request.session.modified)
                result = self.client.get(result.url)
                self.assertTrue(result.context["error"])
                self.assertEqual(result.context["message_text"], "你好")
                self.assertFalse(result.wsgi_request.session.modified)
                self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
        self.assertEqual(provider.call_count, 1)

    def test_all_write_actions_reject_stale_versions(self):
        page = self.client.get(self.url)
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "好"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            self.assertEqual(self.client.post(self.url, self.data(page)).status_code, 302)
            before = self.client.session["itinerary_assistant_new"]
            for action in ("use_saved", "generate", "reset"):
                result = self.client.post(self.url, self.data(page, action=action, request_key=uuid4().hex))
                self.assertEqual(result.status_code, 302)
                self.assertFalse(result.wsgi_request.session.modified)
                result = self.client.get(result.url)
                self.assertIn("版本冲突", result.context["error"])
                self.assertEqual(self.client.session["itinerary_assistant_new"], before)
        self.assertEqual(provider.call_count, 1)
        self.assertFalse(Trip.objects.filter(owner=self.user).exists())

    def test_retired_submissions_are_rejected_without_session_or_trip_changes(self):
        page = self.client.get(self.url)
        before = Session.objects.get(pk=self.client.session.session_key).session_data
        for fields in ({"action": "recommend"}, {"action": "condition_form", "condition_form": "1"},
                       {"action": "generate", "condition_form": "1"},
                       {"action": "generate", "multiday_form": "1"},
                       {"action": "message", "condition_form": "1"},
                       {"action": "reset", "multiday_form": "1"}):
            with self.subTest(fields=fields):
                result = self.client.post(self.url, self.data(page, **fields))
                self.assertEqual(result.status_code, 302)
                self.assertFalse(result.wsgi_request.session.modified)
                result = self.client.get(result.url)
                self.assertIn("此提交入口已停用", result.context["error"])
                self.assertFalse(result.wsgi_request.session.modified)
                self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
                self.assertFalse(Trip.objects.filter(owner=self.user).exists())

    def test_mock_transport_chat_replay_charges_once_and_keeps_one_bubble(self):
        page = self.client.get(self.url)
        data = self.data(page)
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "prg-chat", "type": "function",
            "function": {"name": "chat", "arguments": json.dumps({"reply": "你好呀"})}}]
        transport, cfg = MockTransport([MockResponse(body=body)]), config()
        spent = AiBudget.current().spent_micros
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            self.assertRedirects(self.client.post(self.url, {**data, "action": ["message", "message"]}), self.url)
            self.assertRedirects(self.client.post(self.url, data), self.url)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), 1)
        self.assertEqual(AiBudget.current().spent_micros - spent, 300)
        self.assertEqual(len(self.client.get(self.url).context["chat_turns"]), 1)

    def test_saved_import_replay_and_reset_keep_versions_monotonic(self):
        CandidateEntry.objects.create(owner=self.user, place=Place.objects.get(code="CS-REAL-32"))
        page = self.client.get(reverse("planning:candidates"))
        data = {"action": "use_saved", "request_key": page.context["assistant_form_key"],
                "draft_version": page.context["assistant_draft_version"]}
        for _ in range(2):
            self.assertRedirects(self.client.post(self.url, data), self.url)
        page = self.client.get(self.url)
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-32"])
        self.assertEqual(len(page.context["chat_turns"]), 1)
        reset = self.data(page, action="reset", message="")
        self.assertRedirects(self.client.post(self.url, reset), self.url)
        self.assertRedirects(self.client.post(self.url, reset), self.url)
        page = self.client.get(self.url)
        self.assertEqual(page.context["draft_version"], 2)
        self.assertEqual(page.context["chat_turns"], [])
        self.assertFalse(page.context["values"])
        self.assertIn("版本冲突", self.client.post(self.url, {**data, "request_key": uuid4().hex}, follow=True).context["error"])

    def test_t21_saved_import_json_clears_input_and_replays_without_ai(self):
        CandidateEntry.objects.create(owner=self.user, place=Place.objects.get(code="CS-REAL-32"))
        page = self.client.get(self.url)
        payload = self.data(page, action="use_saved")
        with patch("planning.assistant_tools.interpret") as interpret:
            for _ in range(2):
                response = self.client.post(self.url, payload, HTTP_ACCEPT="application/json")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(data["ok"])
                self.assertEqual(data["message_text"], "")
                self.assertEqual(data["draft_version"], 1)
                self.assertIn("CS-REAL-32", data["plan_card_html"])
                self.assertEqual(response["Cache-Control"], "no-store")
            interpret.assert_not_called()
        self.assertEqual(len(self.client.get(self.url).context["chat_turns"]), 1)

    def test_generate_replay_returns_original_result_after_other_turns(self):
        page = self.client.get(self.url)
        body = chat_body(None, finish_reason="tool_calls")
        arguments = {"trip_date": "2026-11-28", "origin_code": "CS-START-PRESET-01",
                     "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                     'add_candidates': ["CS-REAL-32"]}
        body["choices"][0]["message"]["tool_calls"] = [{"id": "prg-generate", "type": "function",
            "function": {"name": "update_plan", "arguments": json.dumps(arguments)}}]
        transport, cfg = MockTransport([MockResponse(body=body)]), config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            self.assertRedirects(self.client.post(self.url, self.data(page)), self.url)
            page = self.client.get(self.url)
            self.assertEqual(len(page.context["chat_turns"]), 1)
            generate = self.data(page, action="generate", message="")
            response = self.client.post(self.url, generate)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(Trip.objects.filter(owner=self.user).count(), 1)
            fresh = self.client.get(self.url)
            self.assertEqual(fresh.context["draft_version"], 2)
            # A later successful reset must not erase the original generation receipt.
            self.assertRedirects(self.client.post(self.url, self.data(fresh, action="reset")), self.url)
            replay = self.client.post(self.url, generate)
            self.assertEqual(replay.status_code, 302)
            self.assertEqual(replay.url, response.url)
            replay = self.client.post(self.url, generate, HTTP_ACCEPT="application/json")
            self.assertEqual(replay.json(), {"ok": True, "redirect_url": response.url})
            self.assertEqual(replay["Cache-Control"], "no-store")
        self.assertEqual(Trip.objects.filter(owner=self.user).count(), 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), 1)

    def test_recent_receipts_are_bounded_and_no_change_turns_increment_version(self):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "chat", "arguments": {"reply": "好"}}):
            for version in range(22):
                page = self.client.get(self.url)
                self.assertEqual(page.context["draft_version"], version)
                self.assertEqual(self.client.post(self.url, self.data(page)).status_code, 302)
        state = self.client.session["itinerary_assistant_new"]
        self.assertEqual(len(state["receipts"]), 20)
        self.assertEqual(state["version"], 22)
        self.assertEqual(state["draft"]["version"], 22)

    def test_query_and_trip_cards_and_link_survive_prg_then_clear_on_unrelated_turn(self):
        trip = Trip.objects.create(owner=self.user, name="我的测试行程", trip_date="2026-11-28")
        for tool, arguments, field in (("find_places", {"query": "CS-REAL-32"}, "place_results"),
                                       ("find_trips", {}, "trip_results")):
            page = self.client.get(self.url)
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kwargs: {"tool": tool, "arguments": arguments}):
                self.assertRedirects(self.client.post(self.url, self.data(page)), self.url)
            for _ in range(2):
                refreshed = self.client.get(self.url)
                self.assertTrue(refreshed.context[field])
        trip_url = reverse("planning:assistant_trip", args=[trip.pk])
        page = self.client.get(trip_url)
        # Existing trip has no adopted plan: publication guidance is still a persisted card.
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "open_publish_preview", "arguments": {}}):
            self.assertRedirects(self.client.post(trip_url, self.data(page)), trip_url)
        self.assertContains(self.client.get(trip_url), "请先生成并采用一条路线")
        page = self.client.get(self.url)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "chat", "arguments": {"reply": "好"}}):
            self.assertRedirects(self.client.post(self.url, self.data(page)), self.url)
        self.assertFalse(self.client.get(self.url).context.get("trip_results"))


class AssistantCardAdjustmentTests(V8ImportedCatalogMixin, TestCase):
    data = AssistantPRGTests.data

    def test_uat3_unknown_place_reason_survives_blocking_and_refresh(self):
        for asynchronous in (False, True):
            for field in ("add_candidates", "exclude_places", "excluded_codes"):
                with self.subTest(asynchronous=asynchronous, field=field):
                    page = self.seed(values={"candidate_codes": ["CS-REAL-32"]})
                    with self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {
                        "tool": "update_plan", "arguments": {field: ["UNKNOWN"],
                            "reply": "橘子洲暂未收录"}}):
                        response = self.client.post(self.url, self.data(page, message="橘子洲"),
                            **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
                    self.assertEqual(response.status_code, 200 if asynchronous else 302)
                    fresh = self.client.get(self.url)
                    self.assertIn("暂未收录", fresh.context["chat_turns"][-1]["reply"])
                    self.assertEqual(fresh.context["values"]["candidate_codes"], ["CS-REAL-32"])
                    if field != "add_candidates":
                        self.assertTrue(fresh.context["can_generate"])

    def test_uat3_remove_restore_is_versioned_persistent_and_free(self):
        for asynchronous in (False, True):
            with self.subTest(asynchronous=asynchronous):
                page = self.seed(values={"candidate_codes": ["CS-REAL-32"]})
                budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
                headers = {"HTTP_ACCEPT": "application/json"} if asynchronous else {}
                with patch("planning.assistant_tools.interpret") as interpret:
                    for action in ("card_remove_place", "card_restore_place"):
                        payload = self.data(page, action=action, place_code="CS-REAL-32", message="")
                        response = self.client.post(self.url, payload, **headers)
                        self.assertEqual(response.status_code, 200 if asynchronous else 302)
                        fresh = self.client.get(self.url)
                        self.assertEqual(fresh.context["draft_version"], page.context["draft_version"] + 1)
                        self.assertEqual(len(fresh.context["chat_turns"]), 1)
                        if action == "card_remove_place":
                            self.assertEqual([p.code for p in fresh.context["plan_card"]["excluded_places"]], ["CS-REAL-32"])
                            self.assertContains(fresh, "本次已排除")
                            self.assertContains(fresh, 'value="card_restore_place"')
                        else:
                            self.assertEqual(fresh.context["values"]["candidate_codes"], ["CS-REAL-32"])
                            self.assertFalse(fresh.context["values"].get("excluded_codes"))
                            self.assertIn("到候选清单", fresh.context["card_notice"])
                        if asynchronous:
                            self.assertTrue(response.json()["ok"])
                            self.assertEqual(response.json()["draft_version"], fresh.context["draft_version"])
                        stored = Session.objects.get(pk=self.client.session.session_key).session_data
                        self.client.post(self.url, payload, **headers)
                        self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, stored)
                        page = fresh
                    interpret.assert_not_called()
                self.assertEqual(list(AiBudget.objects.values()), budgets)
                self.assertEqual(list(AiLedger.objects.values()), ledgers)


    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        self.key = "itinerary_assistant_new"

    def seed(self, *, values=None, **extra):
        session = self.client.session
        session[self.key] = {
            "revision": None, "assisted": True,
            "values": {"trip_date": "2026-11-28", "origin_code": "CS-START-PRESET-01",
                       "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                       "candidate_codes": ["CS-REAL-04", "CS-REAL-32"], **(values or {})},
            "chat_turns": [{"user": "安排一下", "reply": "好的", "tool": "chat"}], **extra,
        }
        session.save()
        return self.client.get(self.url)

    def adjust(self, action, code="CS-REAL-04"):
        page = self.client.get(self.url)
        spent, ledgers = AiBudget.current().spent_micros, AiLedger.objects.count()
        with patch("planning.assistant_tools.interpret") as interpret:
            response = self.client.post(self.url, self.data(page, action=action, place_code=code, message=""))
            interpret.assert_not_called()
        self.assertEqual(AiBudget.current().spent_micros, spent)
        self.assertEqual(AiLedger.objects.count(), ledgers)
        self.assertEqual(response.status_code, 302)
        updated = self.client.get(self.url)
        self.assertEqual(updated.context["draft_version"], page.context["draft_version"] + 1)
        self.assertEqual(len(updated.context["chat_turns"]), len(page.context["chat_turns"]))
        self.assertTrue(updated.context["card_notice"])
        stored = self.client.session[self.key]
        self.assertEqual(stored["attachments"], {"card_notice": updated.context["card_notice"]})
        self.assertEqual(stored["receipts"][-1]["url"], self.url)
        self.assertEqual(stored["version"], updated.context["draft_version"])
        self.assertEqual(self.client.get(self.url).context["card_notice"], updated.context["card_notice"])
        return updated

    def test_uat_provider_origin_uses_public_name_and_preserves_aliases(self):
        from .assistant_tools import interpret, catalog_for
        catalog = catalog_for(None)
        catalog["attractions"] = list(catalog.get("attractions", []))
        for place in catalog["attractions"]:
            place.version = place.latest_version()
        origin = next(p for p in catalog["origins"] if p.code == "CS-START-PRESET-01")
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "请说明需求"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            interpret(user=self.user, trip=None, message="五一广场附近出发", values={},
                      catalog=catalog, request_key=uuid4().hex)
        context = provider.call_args.kwargs["context"]
        public = next(p for p in context["origins"] if p["code"] == origin.code)
        self.assertEqual(public["name"], "五一广场附近")
        self.assertEqual(public["aliases"], ["五一广场", "五一", origin.name])
        self.assertEqual(Place.objects.get(pk=origin.pk).name, origin.name)

    def test_uat_budget_clear_keeps_old_amount_visibly_unconfirmed(self):
        from .assistant_tools import draft_state
        for multiday in (False, True):
            for asynchronous in (False, True):
                for message in ("清空预算", "预算不限"):
                    with self.subTest(multiday=multiday, asynchronous=asynchronous, message=message):
                        page = self.seed(**({"multiday": {"departure_date": "2026-11-28",
                            "return_date": "2026-11-30", "lodging_code": "CS-START-PRESET-01"}}
                            if multiday else {}))
                        with patch("planning.assistant_tools.interpret", return_value=("update_plan",
                                   {"uncertain_fields": ["budget_yuan"]})):
                            response = self.client.post(self.url, self.data(page, message=message),
                                **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
                        self.assertEqual(response.status_code, 200 if asynchronous else 302)
                        fresh = self.client.get(self.url)
                        self.assertContains(fresh, "100 元（待确认）")
                        reply = fresh.context["chat_turns"][-1]["reply"]
                        for clause in ("暂保留原预算100 元", "不支持不限预算", "确认新的单人门票预算金额"):
                            self.assertIn(clause, reply)
                        self.assertFalse(fresh.context["can_generate"])
                        self.assertEqual(draft_state(self.client.session[self.key]).budget_yuan, "100")

    def test_t21_cards_and_close_adjust_support_json_and_prg(self):
        for asynchronous in (False, True):
            for multiday in (False, True):
                with self.subTest(asynchronous=asynchronous, multiday=multiday):
                    self.seed(**({"multiday": {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                                               "lodging_code": "CS-START-PRESET-01"}} if multiday else {}))
                    headers = {"HTTP_ACCEPT": "application/json"} if asynchronous else {}
                    with patch("planning.assistant_tools.interpret") as interpret:
                        for action in ("card_toggle_must", "card_confirm_reservation", "card_cancel_reservation",
                                       "card_remove_place", "close_adjust"):
                            if action == "close_adjust":
                                session = self.client.session
                                session[self.key] = {**session[self.key], "adjust": {}}
                                session.save()
                            page = self.client.get(self.url)
                            payload = self.data(page, action=action, place_code="CS-REAL-04", reservation_date="2026-11-29")
                            payload.pop("message")
                            response = self.client.post(self.url, payload, **headers)
                            self.assertEqual(response.status_code, 200 if asynchronous else 302)
                            fresh = self.client.get(self.url)
                            self.assertEqual(fresh.context["draft_version"], page.context["draft_version"] + 1)
                            values = fresh.context["values"]
                            if action == "card_toggle_must":
                                self.assertEqual(values["must_visit_codes"], ["CS-REAL-04"])
                            elif action == "card_confirm_reservation":
                                if multiday:
                                    self.assertEqual(fresh.context["multiday"]["reservation_lines"], ["2026-11-29 CS-REAL-04"])
                                else:
                                    self.assertEqual(values["reservation_codes"], ["CS-REAL-04"])
                            elif action == "card_cancel_reservation":
                                self.assertFalse(values.get("reservation_codes"))
                                if multiday:
                                    self.assertFalse(fresh.context["multiday"].get("reservation_lines"))
                            elif action == "card_remove_place":
                                self.assertEqual(values["candidate_codes"], ["CS-REAL-32"])
                                self.assertEqual(values["excluded_codes"], ["CS-REAL-04"])
                            else:
                                self.assertNotIn("adjust", self.client.session[self.key])
                            if asynchronous:
                                snapshot = response.json()
                                self.assertTrue(snapshot["ok"])
                                self.assertIsNone(snapshot["message_text"])
                                self.assertEqual(snapshot["draft_version"], fresh.context["draft_version"])
                                self.assertEqual(snapshot["has_adjustment"], False)
                                self.assertIn('name="draft_version"', snapshot["plan_card_html"])
                                self.assertEqual(response["Cache-Control"], "no-store")
                            else:
                                self.assertEqual(response.url, self.url)
                            before = Session.objects.get(pk=self.client.session.session_key).session_data
                            replay = self.client.post(self.url, payload, **headers)
                            self.assertEqual(replay.status_code, response.status_code)
                            if asynchronous:
                                self.assertTrue(replay.json()["ok"])
                            self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
                        interpret.assert_not_called()

    def test_t22_single_undated_booking_is_visible_and_cancellable_in_json_and_prg(self):
        from .assistant_draft import DraftState, PendingQuestion, Reservation
        from .assistant_tools import draft_state

        for asynchronous in (False, True):
            with self.subTest(asynchronous=asynchronous):
                draft = DraftState(candidate_codes=("CS-REAL-04",),
                    reservations=(Reservation("CS-REAL-04"),),
                    pending_question=PendingQuestion("reservations", ("CS-REAL-04",)),
                    uncertain_fields=("reservations",))
                page = self.seed(draft=draft.to_session_dict(), chat_turns=[])
                row = page.context["plan_card"]["places"][0]
                self.assertTrue(row["booking_date_pending"])
                self.assertTrue(row["can_cancel_reservation"])
                self.assertFalse(row["can_confirm_reservation"])
                self.assertContains(page, "已预约 · 日期待确认")
                self.assertContains(page, 'data-assistant-action="card_cancel_reservation"')
                reply = page.context["plan_reply"]
                self.assertIn("已记录湖南省博物馆已预约，请补充出游日期", reply)
                self.assertNotIn("需预约，目前尚未确认", reply)
                payload = self.data(page, action="card_cancel_reservation", place_code="CS-REAL-04")
                budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
                with patch("planning.assistant_tools.interpret") as interpret:
                    response = self.client.post(self.url, payload,
                        **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
                    interpret.assert_not_called()
                self.assertEqual(response.status_code, 200 if asynchronous else 302)
                fresh = self.client.get(self.url)
                updated = draft_state(self.client.session[self.key])
                self.assertEqual(updated.reservations, ())
                self.assertIsNone(updated.pending_question)
                self.assertNotIn("reservations", updated.uncertain_fields)
                self.assertEqual(fresh.context["draft_version"], page.context["draft_version"] + 1)
                self.assertFalse(fresh.context["plan_card"]["places"][0]["can_cancel_reservation"])
                self.assertEqual(len(fresh.context["chat_turns"]), len(page.context["chat_turns"]))
                if asynchronous:
                    self.assertTrue(response.json()["ok"])
                    self.assertNotIn("已预约 · 日期待确认", response.json()["plan_card_html"])
                else:
                    self.assertEqual(response.url, self.url)
                self.assertEqual(list(AiBudget.objects.values()), budgets)
                self.assertEqual(list(AiLedger.objects.values()), ledgers)

    def test_t21_async_card_errors_keep_draft_and_only_explicit_input(self):
        page = self.seed(multiday={"departure_date": "2026-11-28", "return_date": "2026-11-29",
                                   "lodging_code": "CS-START-PRESET-01"})
        before = Session.objects.get(pk=self.client.session.session_key).session_data
        for message in (None, "保留草稿"):
            payload = self.data(page, action="card_confirm_reservation", place_code="CS-REAL-04", reservation_date="2026-12-01")
            payload.pop("message")
            if message is not None:
                payload["message"] = message
            response = self.client.post(self.url, payload, HTTP_ACCEPT="application/json")
            self.assertFalse(response.json()["ok"])
            self.assertIn("范围内", response.json()["error"])
            self.assertEqual(response.json()["message_text"], message)
            self.assertNotIn("assistant_error", response.cookies)
            self.assertEqual(response["Cache-Control"], "no-store")
            self.assertFalse(response.wsgi_request.session.modified)
            self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)

    def test_t20_multiday_confirmation_is_direct_and_idempotent(self):
        for undated in ([], ["CS-REAL-04"]):
            page = self.seed(multiday={"departure_date": "2026-11-28", "return_date": "2026-11-30",
                "lodging_code": "CS-START-PRESET-01", "undated_reservation_codes": undated})
            row = page.context["plan_card"]["places"][0]
            self.assertEqual(row["reservation_date_choices"], ["2026-11-28", "2026-11-29", "2026-11-30"])
            html = page.content.decode()
            self.assertIn('<option value="" disabled selected>请选择预约日期</option>', html)
            self.assertRegex(html, r'<select\b[^>]*name="reservation_date"[^>]*\brequired\b')
            payload = self.data(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                                reservation_date="2026-11-30", message="")
            budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
            with patch("planning.assistant_tools.interpret") as interpret:
                self.assertRedirects(self.client.post(self.url, payload), self.url)
                stored = self.client.session[self.key]
                self.assertRedirects(self.client.post(self.url, payload), self.url)
                interpret.assert_not_called()
            self.assertEqual(self.client.session[self.key], stored)
            fresh = self.client.get(self.url)
            self.assertContains(fresh, "闭馆")
            self.assertIn("2026-11-30", fresh.context["card_notice"])
            self.assertEqual(len(fresh.context["chat_turns"]), 1)
            self.assertEqual(fresh.context["draft_version"], 1)
            self.assertEqual(list(AiBudget.objects.values()), budgets)
            self.assertEqual(list(AiLedger.objects.values()), ledgers)

    def test_t20_errors_redirect_once_without_session_writes(self):
        page = self.seed()
        for fields in ({"action": "message", "message": ""},
                       {"action": "card_confirm_reservation", "place_code": "INVALID", "message": "保留输入"}):
            before = Session.objects.get(pk=self.client.session.session_key).session_data
            response = self.client.post(self.url, self.data(page, **fields))
            self.assertEqual(response.status_code, 302)
            self.assertFalse(response.wsgi_request.session.modified)
            fresh = self.client.get(response.url)
            self.assertTrue(fresh.context["error"])
            self.assertEqual(fresh.context["message_text"], fields["message"])
            self.assertEqual(fresh.context["draft_version"], page.context["draft_version"])
            self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
            self.assertFalse(self.client.get(self.url).context.get("error"))

    def test_t20_multiday_invalid_dates_and_guards_are_read_only(self):
        dates = {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                 "lodging_code": "CS-START-PRESET-01"}
        for value in ("", "2026-02-30", "20261128", "1999-11-28", "2101-11-28", "2026-11-27", "2026-12-01"):
            with self.subTest(value=value):
                page = self.seed(multiday=dates)
                self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                    reservation_date=value, error="行程日期范围内" if value in ("2026-11-27", "2026-12-01") else "有效的预约日期")
        for change, uncertainty in (({"departure_date": ""}, []), ({"return_date": "2026-02-30"}, []),
                ({"return_date": "2026-11-27"}, []), ({"return_date": "2026-12-12"}, []),
                ({"departure_date": "1999-11-28"}, []), ({"return_date": "2101-11-30"}, []),
                ({}, ["departure_date"]), ({}, ["return_date"]), ({}, ["trip_date"])):
            with self.subTest(change=change, uncertainty=uncertainty):
                page = self.seed(multiday={**dates, **change}, uncertain_fields=uncertainty)
                row = page.context["plan_card"]["places"][0]
                self.assertFalse(row["can_confirm_reservation"])
                self.assertEqual(row["reservation_date_choices"], [])
                self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                                    reservation_date="2026-11-28", error="先告诉我跨日出游日期")
        page = self.seed(multiday=dates)
        self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-32",
                            reservation_date="2026-11-28", error="无需预约")
        payload = self.data(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                            reservation_date="2026-11-28", message="")
        self.assertRedirects(self.client.post(self.url, payload), self.url)
        self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                            reservation_date="2026-11-29", error="不同内容")
        self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04",
                            request_key=uuid4().hex, reservation_date="2026-11-29", error="版本冲突")
        self.assert_refused(self.client.get(self.url), action="card_confirm_reservation", place_code="CS-REAL-04",
                            reservation_date="2026-11-29", error="已经确认预约")

    def test_t20_forms_have_one_hidden_action_and_no_button_action(self):
        for dates in (None, {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                           "lodging_code": "CS-START-PRESET-01", "undated_reservation_codes": ["CS-REAL-04"]}):
            page = self.seed(**({"multiday": dates} if dates else {}))
            html = page.content.decode()
            self.assertNotRegex(html, r'<button\b[^>]*\bname=["\']action["\']')
            for form in re.findall(r'<form\b[^>]*method="post"[^>]*>(.*?)</form>', html, re.S):
                # The navigation logout form has its own endpoint.
                if 'name="request_key"' in form:
                    self.assertEqual(len(re.findall(r'<input type="hidden" name="action"', form)), 1)
            if dates:
                row = page.context["plan_card"]["places"][0]
                self.assertTrue(row["can_confirm_reservation"])
                self.assertTrue(row["can_cancel_reservation"])

    def test_t20_flash_scope_tampering_expiry_and_input_limit(self):
        from django.core import signing
        from . import assistant_tools
        page = self.seed()
        trip = Trip.objects.create(owner=self.user, name="隔离错误", trip_date="2026-11-28")
        payload = self.data(page, message="保留" * 600)
        response = self.client.post(self.url, payload)
        cookie = response.cookies["assistant_error"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["max-age"], 120)
        self.assertLess(len(cookie.OutputString()), 4000)
        fresh = self.client.get(self.url)
        self.assertEqual(len(fresh.context["message_text"]), 1000)
        self.client.cookies["assistant_error"] = cookie.value
        self.assertFalse(self.client.get(reverse("planning:assistant_trip", args=[trip.pk])).context.get("error"))
        self.client.cookies["assistant_error"] = cookie.value + "tampered"
        self.assertFalse(self.client.get(self.url).context.get("error"))

        self.client.cookies["assistant_error"] = cookie.value
        with patch("django.core.signing.time.time", return_value=signing.time.time() + 121):
            self.assertFalse(self.client.get(self.url).context.get("error"))
        before = Session.objects.get(pk=self.client.session.session_key).session_data
        with patch("planning.assistant_tools.interpret", side_effect=assistant_tools.AssistantUnavailable):
            response = self.client.post(self.url, self.data(page))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response.wsgi_request.session.modified)
        fresh = self.client.get(response.url)
        self.assertTrue(fresh.context["show_fallback_links"])
        self.assertEqual(fresh.context["message_text"], "你好")
        self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, before)
        self.assertFalse(self.client.get(self.url).context.get("error"))

    def test_t20_flash_unicode_input_fits_browser_cookie_limit(self):
        from random import Random
        rng = Random(20)
        message = "".join(chr(rng.randrange(0x10000, 0x10ffff)) for _ in range(1001))
        page = self.seed()
        response = self.client.post(self.url, self.data(page, message=message))
        self.assertEqual(response.status_code, 302)
        self.assertLess(len(response.cookies["assistant_error"].OutputString()), 3072)
        fresh = self.client.get(response.url)
        retained = fresh.context["message_text"]
        self.assertTrue(retained)
        self.assertTrue(message.startswith(retained))
        self.assertLessEqual(len(retained), 1000)
        self.assertTrue(fresh.context["error"])

    def test_single_day_adjustments_are_prg_without_ai_or_chat_bubbles(self):
        self.seed(values={"recommended_codes": ["CS-REAL-04"], "seed_order": ["CS-REAL-04", "CS-REAL-32"]})
        spent = AiBudget.current().spent_micros
        ledgers = AiLedger.objects.count()
        with patch("planning.assistant_tools.interpret") as interpret:
            page = self.adjust("card_toggle_must")
            self.assertEqual(page.context["values"]["must_visit_codes"], ["CS-REAL-04"])
            page = self.adjust("card_toggle_must")
            self.assertFalse(page.context["values"].get("must_visit_codes"))
            row = page.context["plan_card"]["places"][0]
            self.assertTrue(row["can_confirm_reservation"])
            self.assertFalse(row["can_cancel_reservation"])
            self.assertFalse(page.context["can_generate"])
            page = self.adjust("card_confirm_reservation")
            self.assertEqual(page.context["values"]["reservation_codes"], ["CS-REAL-04"])
            self.assertTrue(page.context["can_generate"])
            self.assertFalse(page.context["plan_card"]["places"][0]["can_confirm_reservation"])
            self.assertTrue(page.context["plan_card"]["places"][0]["can_cancel_reservation"])
            page = self.adjust("card_cancel_reservation")
            self.assertFalse(page.context["values"].get("reservation_codes"))
            self.assertFalse(page.context["can_generate"])
            self.adjust("card_confirm_reservation")
            self.adjust("card_toggle_must")
            page = self.adjust("card_remove_place")
            values = page.context["values"]
            self.assertEqual(values["candidate_codes"], ["CS-REAL-32"])
            self.assertEqual(values["excluded_codes"], ["CS-REAL-04"])
            for field in ("must_visit_codes", "recommended_codes", "reservation_codes"):
                self.assertFalse(values.get(field))
            self.assertEqual(values["seed_order"], ["CS-REAL-32"])
            interpret.assert_not_called()
        self.assertEqual(AiLedger.objects.count(), ledgers)
        self.assertEqual(AiBudget.current().spent_micros, spent)

    def assert_refused(self, page, *, error=None, **fields):
        session = self.client.session
        before = Session.objects.get(pk=session.session_key).session_data
        response = self.client.post(self.url, self.data(page, message="", **fields))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response.wsgi_request.session.modified)
        response = self.client.get(response.url)
        self.assertTrue(response.context["error"])
        if error:
            self.assertIn(error, response.context["error"])
        self.assertFalse(response.wsgi_request.session.modified)
        self.assertEqual(Session.objects.get(pk=session.session_key).session_data, before)
        return response

    def test_multiday_dated_and_undated_cancellation_and_duplicate_rejection(self):
        self.seed(multiday={"departure_date": "2026-11-28", "return_date": "2026-11-29",
                           "lodging_code": "CS-START-PRESET-01",
                           "reservation_lines": ["2026-11-28 CS-REAL-04"],
                           "undated_reservation_codes": ["CS-REAL-32"]})
        page = self.client.get(self.url)
        self.assertTrue(page.context["can_generate"])
        for row in page.context["plan_card"]["places"]:
            self.assertIs(row["can_confirm_reservation"], False)
            self.assertIs(row["can_cancel_reservation"], True)
        self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04", error="已经确认预约")
        page = self.adjust("card_cancel_reservation")
        self.assertFalse(page.context["can_generate"])
        self.assertNotIn("reservation_lines", page.context["multiday"])
        page = self.adjust("card_cancel_reservation", "CS-REAL-32")
        self.assertNotIn("undated_reservation_codes", page.context["multiday"])
        self.assertFalse(page.context["can_generate"])
        self.assertFalse(page.context["plan_card"]["places"][1]["can_cancel_reservation"])
        spent, ledgers = AiBudget.current().spent_micros, AiLedger.objects.count()
        with patch("planning.assistant_tools.interpret") as interpret:
            page = self.adjust("card_toggle_must")
            self.assertEqual(page.context["values"]["must_visit_codes"], ["CS-REAL-04"])
            page = self.adjust("card_remove_place")
            self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-32"])
            self.assertEqual(page.context["values"]["excluded_codes"], ["CS-REAL-04"])
            self.assertFalse(page.context["values"].get("must_visit_codes"))
            self.assertTrue(page.context["can_generate"])
            interpret.assert_not_called()
        self.assertEqual(AiBudget.current().spent_micros, spent)
        self.assertEqual(AiLedger.objects.count(), ledgers)

    def test_card_replay_and_all_actions_reject_stale_or_invalid_places(self):
        page = self.seed()
        payload = self.data(page, action="card_toggle_must", place_code="CS-REAL-04", message="")
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        before = self.client.session[self.key]
        self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(self.client.session[self.key], before)
        self.assert_refused(page, action="card_toggle_must", place_code="CS-REAL-32", error="不同内容")
        for action in ("card_remove_place", "card_restore_place", "card_toggle_must", "card_confirm_reservation", "card_cancel_reservation"):
            self.assert_refused(page, action=action, request_key=uuid4().hex, place_code="CS-REAL-04", error="版本冲突")
            fresh = self.client.get(self.url)
            for code in ("", "INVALID", "CS-REAL-10"):
                self.assert_refused(fresh, action=action, place_code=code, error="有效景点")

    def test_reservation_failures_do_not_write_session_or_use_ai(self):
        with patch("planning.assistant_tools.interpret") as interpret:
            for values, extra, code, error in (
                ({"trip_date": ""}, {}, "CS-REAL-04", "先告诉我出游日期"),
                ({"trip_date": "2026-02-30"}, {}, "CS-REAL-04", "先告诉我出游日期"),
                ({}, {"uncertain_fields": ["trip_date"]}, "CS-REAL-04", "先告诉我出游日期"),
                ({}, {"uncertain_fields": ["departure_date"]}, "CS-REAL-04", "先告诉我出游日期"),
                ({}, {}, "CS-REAL-32", "无需预约"),
                ({"reservation_codes": ["CS-REAL-04"]}, {}, "CS-REAL-04", "已经确认"),
            ):
                page = self.seed(values=values, **extra)
                if error.startswith("先"):
                    self.assertFalse(page.context["plan_card"]["places"][0]["can_confirm_reservation"])
                self.assert_refused(page, action="card_confirm_reservation", place_code=code, error=error)
            page = self.seed()
            self.assert_refused(page, action="card_cancel_reservation", place_code="CS-REAL-04", error="尚无预约")
            with patch("planning.assistant_tools.reservation_requirement", return_value="unknown"):
                page = self.seed()
                self.assertFalse(page.context["plan_card"]["places"][0]["can_confirm_reservation"])
                self.assert_refused(page, action="card_confirm_reservation", place_code="CS-REAL-04", error="待核实")
            interpret.assert_not_called()

    def test_existing_trip_adjustment_clears_pending_and_noneditable_trip_rejects(self):
        from .models import TripStatus
        from .testutils import confirm
        trip = Trip.objects.create(owner=self.user, name="待出发", trip_date="2026-11-28")
        CandidateEntry.objects.create(owner=self.user, place=Place.objects.get(code="CS-REAL-32"))
        self.assertEqual(confirm(self.client, trip, origin="CS-START-PRESET-01", rests=()).status_code, 302)
        trip.refresh_from_db()
        self.url = reverse("planning:assistant_trip", args=[trip.pk])
        self.key = f"itinerary_assistant_{trip.pk}"
        self.seed(revision=trip.revision, pending={"key": "old-preview"})
        page = self.adjust("card_toggle_must")
        self.assertNotIn("pending", self.client.session[self.key])
        self.assertEqual(page.context["values"]["must_visit_codes"], ["CS-REAL-04"])
        trip.status = TripStatus.IN_PROGRESS
        trip.save(update_fields=["status"])
        for action in ("card_remove_place", "card_restore_place", "card_toggle_must", "card_confirm_reservation", "card_cancel_reservation"):
            self.assert_refused(self.client.get(self.url), action=action, place_code="CS-REAL-04", error="不可编辑")

    def test_next_model_request_uses_adjusted_facts_and_clears_notice(self):
        self.seed(values={"candidate_codes": ["CS-REAL-04", "CS-REAL-10", "CS-REAL-32"]})
        self.adjust("card_remove_place", "CS-REAL-32")
        self.adjust("card_toggle_must")
        page = self.adjust("card_confirm_reservation")
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "card-followup", "type": "function",
            "function": {"name": "chat", "arguments": json.dumps({"reply": "可以继续调整。"})}}]
        transport, cfg = MockTransport([MockResponse(body=body)]), config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            self.assertEqual(self.client.post(self.url, self.data(page, message="你好")).status_code, 302)
        self.assertEqual(len(transport.calls), 1)
        frame = json.loads(transport.calls[0]["payload"]["messages"][0]["content"].split("当前条件与可用资料\n", 1)[1])
        conditions = frame["conditions"]
        for key, expected in (("candidate_codes", ["CS-REAL-04", "CS-REAL-10"]),
                              ("excluded_codes", ["CS-REAL-32"]), ("must_visit_codes", ["CS-REAL-04"]),
                              ("reservation_codes", ["CS-REAL-04"])):
            self.assertEqual(conditions[key], expected)
        page = self.client.get(self.url)
        self.assertFalse(page.context.get("card_notice"))
        self.assertEqual(len(page.context["chat_turns"]), 2)


class AssistantConcurrentPRGTests(V8ImportedCatalogMixin, TransactionTestCase):
    """Two real request lifetimes overlap while the first model call is pending."""
    def test_delayed_model_response_cannot_overwrite_second_clients_commit(self):
        self.concurrent_submission(asynchronous=False)

    def test_t21_delayed_json_conflict_returns_winners_latest_snapshot(self):
        self.concurrent_submission(asynchronous=True)

    def test_t21_commit_receipt_race_returns_json_snapshot(self):
        self.concurrent_submission(asynchronous=True, same_key=True)

    def concurrent_submission(self, *, asynchronous, same_key=False):
        url = reverse("planning:assistant")
        page = self.client.get(url)
        initial = {"action": "message", "request_key": page.context["form_key"],
                   "draft_version": page.context["draft_version"], "message": "迟到的请求"}
        other = Client()
        other.cookies = self.client.cookies.copy()
        entered, release = Event(), Event()
        responses, errors = [], []

        def provider(**kwargs):
            if kwargs["message"] == "迟到的请求" and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise AssertionError("second request did not complete")
                budget = "100"
            else:
                budget = "200"
            return {"tool": "update_plan", "arguments": {"budget_yuan": budget}}

        def delayed_post():
            close_old_connections()
            try:
                responses.append(other.post(url, initial, **({"HTTP_ACCEPT": "application/json"} if asynchronous else {})))
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            thread = Thread(target=delayed_post)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                winner = self.client.post(url, initial if same_key else
                                          {**initial, "request_key": uuid4().hex, "message": "先完成的请求"})
                self.assertEqual(winner.status_code, 302)
                persisted = Session.objects.get(pk=self.client.session.session_key).session_data
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        loser = responses[0]
        self.assertEqual(loser.status_code, 200 if asynchronous else 302)
        self.assertFalse(loser.wsgi_request.session.modified)
        if asynchronous:
            data = loser.json()
            self.assertEqual(data["ok"], same_key)
            self.assertEqual(data["draft_version"], 1)
            self.assertIn("200", data["plan_card_html"])
            self.assertNotEqual(data["request_key"], initial["request_key"])
            self.assertNotIn("assistant_error", loser.cookies)
            self.assertEqual(loser["Cache-Control"], "no-store")
            if not same_key:
                self.assertIn("版本冲突", data["error"])
                self.assertEqual(data["message_text"], "迟到的请求")
        else:
            loser = other.get(loser.url)
            self.assertIn("版本冲突", loser.context["error"])
            self.assertEqual(loser.context["message_text"], "迟到的请求")
            self.assertFalse(loser.wsgi_request.session.modified)
        self.assertEqual(Session.objects.get(pk=self.client.session.session_key).session_data, persisted)
        latest = self.client.get(url)
        self.assertEqual(latest.context["values"]["budget_yuan"], "200")
        self.assertEqual(latest.context["draft_version"], 1)
        self.assertEqual(len(latest.context["chat_turns"]), 1)
