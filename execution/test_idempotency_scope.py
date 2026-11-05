from django.urls import reverse

from planning.models import IdempotencyRecord
from planning.testutils import T2TestCase


class IdempotencyTripScopeTests(T2TestCase):
    def test_queries_bind_scope_to_url_trip(self):
        trip = self.create_trip('first')
        other = self.create_trip('second')
        for action in ('adopt', 'start', 'report', 'correct', 'finish', 'ga', 'ai-patch',
                       'assistant-adopt', 'execution-preview', 'execution-position', 'quick-execution'):
            with self.subTest(action=action):
                scope = f'{action}:{trip.pk}'
                IdempotencyRecord.objects.create(owner=self.alice, scope=scope, key='same-key',
                                                 payload_hash='a' * 64, response_json={'trip_id': trip.pk})
                good = self.client.get(reverse('execution:idem', args=[trip.pk, scope, 'same-key']))
                self.assertEqual(good.status_code, 200)
                self.assertEqual(good.json()['response'], {'trip_id': trip.pk})
                bad = self.client.get(reverse('execution:idem', args=[other.pk, scope, 'same-key']))
                self.assertEqual(bad.status_code, 404)

    def test_global_scope_and_other_owner_remain_inaccessible(self):
        trip = self.create_trip()
        IdempotencyRecord.objects.create(owner=self.alice, scope='assistant-new', key='global',
                                         payload_hash='b' * 64, response_json={'private': True})
        IdempotencyRecord.objects.create(owner=self.bob, scope=f'adopt:{trip.pk}', key='other-owner',
                                         payload_hash='c' * 64, response_json={'private': True})
        for scope, key in (('assistant-new', 'global'), (f'adopt:{trip.pk}', 'other-owner')):
            self.assertEqual(self.client.get(reverse('execution:idem', args=[trip.pk, scope, key])).status_code, 404)
