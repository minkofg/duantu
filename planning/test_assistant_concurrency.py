from datetime import timedelta
from unittest.mock import patch

from aiadapter.errors import AiInFlight
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from catalog.models import Place

from . import assistant_deepseek, test_assistant
from .errors import InvalidInput
from .models import AiLedger, CandidateEntry, IdempotencyRecord, Trip
from .test_realdata_business_v8 import V8ImportedCatalogMixin


class AssistantDraftConcurrencyTests(V8ImportedCatalogMixin, TestCase):
    form = test_assistant.AssistantTests.form

    def setUp(self):
        super().setUp()
        self.url = reverse('planning:assistant')
        self.other_tab = Client()
        self.other_tab.cookies = self.client.cookies.copy()

    def submit(self, client, page, action, **data):
        return client.post(self.url, {
            'action': action, 'request_key': page.context['request_keys'][action],
            'draft_version': page.context['draft_version'], **data,
        })

    def assert_late_turn_rejected(self, action):
        first = self.client.get(self.url + '?local=1')
        second = self.other_tab.get(self.url + '?local=1')
        winning_response = None

        def delayed_model(**kwargs):
            nonlocal winning_response
            data = self.form() if action == 'generate' else {}
            if action == 'use_saved':
                saved = self.other_tab.get(reverse('planning:candidates'))
                data.update(request_key=saved.context['assistant_form_key'],
                            draft_version=saved.context['assistant_draft_version'])
            winning_response = self.submit(self.other_tab, second, action, **data)
            return {'tool': 'plan_trip', 'arguments': {'budget_yuan': '999'}}

        with self.settings(ITINERARY_ASSISTANT_PROVIDER=delayed_model):
            late = self.submit(self.client, first, 'message', message='预算改成999')
        self.assertEqual(winning_response.status_code, 200 if action == 'use_saved' else 302)
        self.assertContains(late, '草稿已更新')
        fresh = self.client.get(self.url)
        self.assertNotEqual(fresh.context['values'].get('budget_yuan'), '999')
        self.assertGreater(fresh.context['draft_version'], first.context['draft_version'])
        if action == 'use_saved':
            self.assertEqual(fresh.context['values']['candidate_codes'], ['CS-REAL-32'])
        else:
            self.assertFalse(fresh.context['values'].get('candidate_codes'))

    def test_delayed_message_cannot_restore_reset_draft(self):
        self.assert_late_turn_rejected('reset')

    def test_delayed_message_cannot_overwrite_saved_places_import(self):
        CandidateEntry.objects.create(owner=self.user, place=Place.objects.get(code='CS-REAL-32'))
        self.assert_late_turn_rejected('use_saved')

    def test_delayed_message_cannot_restore_generated_draft(self):
        self.assert_late_turn_rejected('generate')
        self.assertEqual(Trip.objects.filter(owner=self.user).count(), 1)

    def test_failed_search_keeps_draft_and_retries_on_same_trip(self):
        page = self.client.get(self.url + '?local=1')
        with patch('planning.search_services.run_genetic_search', side_effect=InvalidInput('搜索暂时失败')):
            failed = self.submit(self.client, page, 'generate', **self.form())
        self.assertContains(failed, '搜索暂时失败')
        trip = Trip.objects.get(owner=self.user)
        fresh = self.client.get(self.url)
        self.assertEqual(fresh.context['values']['candidate_codes'], list(self.form()['candidate_codes']))
        result = self.submit(self.client, fresh, 'generate')
        self.assertRedirects(result, reverse('planning:guided_result', args=[trip.pk]), fetch_redirect_response=False)
        self.assertEqual(Trip.objects.filter(owner=self.user).count(), 1)


class AssistantAiRecoveryTests(V8ImportedCatalogMixin, TestCase):
    mock_client = test_assistant.DeepSeekAssistantTests.mock_client
    invoke = test_assistant.DeepSeekAssistantTests.invoke

    def test_write_failure_after_billing_has_terminal_replay(self):
        self.mock_client('plan_trip', '{}')
        finish = assistant_deepseek._finish

        def fail_result(record, response):
            if response.get('tool'):
                raise RuntimeError('write interrupted')
            return finish(record, response)

        with patch.object(assistant_deepseek, '_finish', fail_result):
            with self.assertRaisesRegex(RuntimeError, 'write interrupted'):
                self.invoke()
        with self.assertRaisesMessage(InvalidInput, '已有安排已保留'):
            self.invoke()
        self.assertEqual(len(self.transport.calls), 1)
        ledger = AiLedger.objects.get(stage='assistant-tools')
        self.assertEqual((ledger.status, ledger.settled_micros), ('settled', 300))

    def test_expired_claim_becomes_terminal_without_reissuing(self):
        self.mock_client('plan_trip', '{}')
        with patch.object(assistant_deepseek, '_finish', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.invoke()
        with self.assertRaises(AiInFlight):
            self.invoke()
        IdempotencyRecord.objects.filter(scope='assistant-deepseek').update(
            created_at=timezone.now() - timedelta(hours=1),
        )
        for _ in range(2):
            with self.assertRaisesMessage(InvalidInput, '已有安排已保留'):
                self.invoke()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(IdempotencyRecord.objects.get(scope='assistant-deepseek').response_json, {'error': 'expired'})
        self.assertEqual(AiLedger.objects.get(stage='assistant-tools').settled_micros, 300)

    def test_execution_message_replays_across_server_clock_ticks(self):
        self.mock_client('plan_trip', '{}')
        context = {'trip_status': 'in_progress', 'execution': {'reported_time': '14:20', 'server_time': '14:30:00'}}
        with patch('planning.ai_services.build_client', return_value=self.deepseek):
            def submit():
                return assistant_deepseek.interpret(
                    message='预计15点离开', context=context, user=self.user, trip_id=1, request_key='clock-replay',
                )

            first = submit()
            context['execution']['server_time'] = '14:30:01'
            self.assertEqual(submit(), first)
        self.assertEqual(len(self.transport.calls), 1)

    def test_draft_load_saves_unsaved_session_before_creating_draft(self):
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory
        from . import assistant_drafts

        request = RequestFactory().get('/planning/assistant/')
        request.user = self.user
        request.session = SessionStore()
        self.assertIsNone(request.session.session_key)
        draft = assistant_drafts.load(request, None)
        self.assertIsNotNone(request.session.session_key)
        self.assertEqual(draft.session_id, request.session.session_key)
