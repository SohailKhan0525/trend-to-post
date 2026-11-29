import copy
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import editorial, movie_posts
from app.reply_schedule import half_hour_start
from test_editorial import empty


NOW = datetime(2026, 11, 29, 16, 37, tzinfo=timezone.utc)
FILM_LINE = {'quote': 'We can still take the last train.', 'speaker': 'Mara', 'title': 'Test Film',
             'source': 'https://example.org/test-film-script'}


class StoppedMoviePublishingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = {**empty(), 'actions_inbox_since': (NOW - timedelta(days=1)).isoformat()}
        self.user = SimpleNamespace(id='999', screen_name='qofenoai')
        self.connection = SimpleNamespace(
            get_user_by_screen_name=AsyncMock(return_value=self.user),
            get_tweet_by_id=AsyncMock(), create_tweet=AsyncMock())
        self.enterContext(patch.object(editorial, 'utcnow', return_value=NOW))
        self.enterContext(patch.object(editorial, 'load', return_value=self.state))
        self.enterContext(patch.object(editorial, 'client', return_value=self.connection))
        self.save = self.enterContext(patch.object(editorial, 'save_and_push'))
        self.enterContext(patch.object(editorial, 'summary'))
        self.enterContext(patch.object(editorial, 'stage'))
        self.priority = self.enterContext(patch.object(editorial, 'process_priority', new_callable=AsyncMock))
        self.inbox = self.enterContext(patch.object(editorial, 'process_inbox', new_callable=AsyncMock))
        self.select = self.enterContext(patch.object(movie_posts, 'scheduled_draft'))
        self.decide = self.enterContext(patch.object(editorial, 'decide', new_callable=AsyncMock))
        self.decide.side_effect = lambda state, slot, *a, **kw: editorial.record_silence(state, slot, NOW, {})

    async def test_all_dispatch_modes_check_replies_and_do_not_generate_a_reset_or_movie_line(self):
        original_history = {'kind': 'original', 'tweet_id': '880', 'text': movie_posts.RESET_TEXT,
                            'event_key': movie_posts.RESET_EVENT, 'posted_at': (NOW - timedelta(days=1)).isoformat(),
                            'verified_at': (NOW - timedelta(days=1)).isoformat()}
        for history in ([], [original_history]):
            for mode in ('push', 'scheduled', 'workflow_dispatch', 'repository_dispatch'):
                with self.subTest(mode=mode, known_originals=len(history)):
                    self.state['history'] = copy.deepcopy(history)
                    self.state['decision_slots'] = {}
                    calls = self.decide.await_count
                    await editorial.run(mode)
                    self.assertEqual(self.decide.await_count, calls + 1)
                    self.assertEqual(self.decide.await_args.args[1]['allowed_actions'], ['reply'])
                    self.assertEqual(self.state['history'], history)
                    self.assertFalse(self.state.get('outbox'))
        self.assertEqual(self.priority.await_count, 8)
        self.assertEqual(self.inbox.await_count, 8)
        self.select.assert_not_called()
        self.connection.create_tweet.assert_not_awaited()
        self.assertEqual(self.state['used_events'], [])
        self.assertEqual(self.state['used_texts'], [])

    async def test_former_canonical_original_slots_stop_before_reservation_and_native_send(self):
        start = half_hour_start(NOW)
        before = copy.deepcopy(self.state)
        for policy, draft in (('movie', movie_posts.RESET_DRAFT), ('movie', movie_posts.line_draft(FILM_LINE)),
                              ('question', {'text': 'Hey @grok, which dependency would you remove first?',
                                            'event_key': 'legacy question'})):
            slot = {'slot': f'{start.date()}:actions-{policy}:{start.hour * 2 + start.minute // 30}',
                    'kind': 'original', 'scheduled_at': start.isoformat(),
                    'expires_at': (start + timedelta(minutes=30)).isoformat()}
            with self.subTest(policy=policy, text=draft['text']):
                await editorial.send_once(self.state, slot, draft, self.connection, self.user)
                self.assertEqual(self.state, before)
        self.select.assert_not_called()
        self.save.assert_not_called()
        self.connection.create_tweet.assert_not_awaited()

    async def test_known_original_reconciles_by_id_and_is_never_resent_or_replaced(self):
        draft = movie_posts.line_draft(FILM_LINE)
        pending = {**draft, 'kind': 'original', 'post_style': 'movie_quote', 'movie_credit': FILM_LINE,
                   'slot': '2026-11-29:actions-movie:33', 'tweet_id': '998', 'author_id': self.user.id,
                   'reserved_at': NOW.isoformat()}
        self.state['outbox'] = pending
        post = SimpleNamespace(id='998', user=self.user, full_text=draft['text'], in_reply_to=None,
                               created_at_datetime=NOW, _data={'legacy': {}})
        self.connection.get_tweet_by_id.side_effect = [TimeoutError(), post]
        await editorial.run('scheduled')
        self.assertEqual(self.state['outbox'], pending)
        self.assertEqual(self.state['history'], [])
        self.decide.assert_not_awaited()
        await editorial.run('workflow_dispatch')
        self.assertIsNone(self.state['outbox'])
        self.assertEqual(len(self.state['history']), 1)
        receipt = self.state['history'][0]
        self.assertEqual((receipt['tweet_id'], receipt['kind'], receipt['movie_credit']),
                         ('998', 'original', FILM_LINE))
        self.assertTrue(receipt['verified_at'])
        self.decide.assert_awaited_once()
        self.select.assert_not_called()
        self.connection.create_tweet.assert_not_awaited()
