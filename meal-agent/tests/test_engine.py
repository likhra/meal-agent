import copy
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from mealbot.domain import Message, validate_action
from mealbot.engine import Engine, text_day
from mealbot.storage import Store
from mealbot.demo import ScriptedModel, action, seed
from mealbot.telegram_api import decode_update

USER = 10001
STAMP = datetime.fromisoformat('2026-11-05T12:00:00+03:00')


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name) / 'vault'
        self.store = Store(self.vault, USER)
        self.n = 0

    def tearDown(self):
        self.temp.cleanup()

    def msg(self, text='Сегодня ел суп', stamp=STAMP, uid=USER, private=True, mid=None):
        self.n += 1
        return Message(uid, USER, self.n if mid is None else mid, stamp, text, private)

    def send(self, text, a=None, stamp=STAMP):
        model = ScriptedModel([] if a is None else [a])
        engine = Engine(self.store, model, USER, now=lambda: STAMP)
        return engine.handle(self.msg(text, stamp)), model

    def record(self):
        return self.send('Сегодня на завтрак в 08:30 ел овсянку и банан', action(time='08:30', meal='завтрак', names=['овсянка', 'банан']))

    def test_record_links_profile_and_source(self):
        reply, _ = self.record()
        state = self.store.read()
        event = state['events'][0]
        self.assertIn('Записал за 2026-11-05', reply)
        self.assertIn('количество неизвестно', reply)
        self.assertEqual(event['meal_time'], '08:30')
        md = (self.vault / 'events' / '2026-11-05' / (event['event_id'] + '.md')).read_text(encoding='utf-8')
        self.assertIn('[[profile/user]]', md)
        self.assertIn('[[sources/' + event['source_refs'][0] + ']]', md)
        self.assertEqual(state['sources'][event['source_refs'][0]]['text'], 'Сегодня на завтрак в 08:30 ел овсянку и банан')

    def test_unknown_time_and_meal_are_not_plan_or_message_time(self):
        reply, _ = self.send('Сегодня ел суп', action(names=['суп']))
        e = self.store.read()['events'][0]
        self.assertIsNone(e['meal_time'])
        self.assertEqual(e['meal_type'], 'неизвестно')
        self.assertIn('время неизвестно', reply)
        self.assertNotIn('calories', e)

    def test_quantity_only_when_supplied(self):
        a = action(names=['суп'])
        a['items'][0]['quantity'] = '250 мл'
        self.send('Сегодня ел суп 250 мл', a)
        self.assertEqual(self.store.read()['events'][0]['items'][0]['quantity'], '250 мл')

    def test_missing_food_then_one_event_with_two_sources(self):
        self.send('Я сегодня покушал', action())
        state = self.store.read()
        self.assertEqual(len(state['events']), 0)
        pid = state['pending']['id']
        self.send('/clarify ' + pid + ' суп', action(names=['суп']))
        state = self.store.read()
        self.assertIsNone(state['pending'])
        self.assertEqual(len(state['events']), 1)
        self.assertEqual(len(state['events'][0]['source_refs']), 2)

    def test_missing_day_is_not_invented_by_model(self):
        self.send('Ел овсянку', action(day='today', names=['овсянка']))
        self.assertEqual(len(self.store.read()['events']), 0)
        self.assertIsNone(self.store.read()['pending']['draft']['meal_date'])

    def test_recent_requires_date(self):
        self.send('На днях ел суп', action(names=['суп']))
        self.assertIsNotNone(self.store.read()['pending'])
        self.assertEqual(self.store.read()['events'], [])

    def test_future_not_fact(self):
        self.send('Завтра поем суп', action(intent='future', day='tomorrow', names=['суп']))
        self.assertEqual(self.store.read()['events'], [])

    def test_future_guard_even_if_model_calls_it_record(self):
        self.send('Завтра ел суп', action(day='tomorrow', names=['суп']))
        self.assertEqual(self.store.read()['events'], [])

    def test_multiple_meals_ask_separately(self):
        reply, _ = self.send('Сегодня завтрак каша, обед суп', action(intent='multiple'))
        self.assertIn('отдельным', reply)
        self.assertEqual(self.store.read()['events'], [])

    def test_explicit_date_priority(self):
        self.send('Сегодня, 2026-11-04, ел суп', action(names=['суп']))
        self.assertEqual(self.store.read()['events'][0]['meal_date'], '2026-11-04')

    def test_local_day_comes_from_profile_not_machine_or_save_time(self):
        self.send('Сегодня ел суп', action(names=['суп']), datetime.fromisoformat('2026-11-05T22:30:00+00:00'))
        self.assertEqual(self.store.read()['events'][0]['meal_date'], '2026-11-06')

    def test_midnight_and_restart_keep_initial_date(self):
        self.send('Я сегодня покушал', action(), datetime.fromisoformat('2026-11-05T23:59:00+03:00'))
        pid = self.store.read()['pending']['id']
        self.store = Store(self.vault, USER)
        self.send('/clarify ' + pid + ' суп', action(names=['суп']), datetime.fromisoformat('2026-11-06T00:02:00+03:00'))
        self.assertEqual(self.store.read()['events'][0]['meal_date'], '2026-11-05')

    def test_missing_date_relative_clarification_uses_original_day(self):
        self.send('Ел суп', action(names=['суп']), datetime.fromisoformat('2026-11-05T23:59:00+03:00'))
        pid = self.store.read()['pending']['id']
        self.send('/clarify ' + pid + ' вчера', action(day='yesterday', names=['суп']), datetime.fromisoformat('2026-11-06T00:01:00+03:00'))
        self.assertEqual(self.store.read()['events'][0]['meal_date'], '2026-11-04')

    def test_explicit_correction_in_clarification(self):
        self.send('Я сегодня покушал', action())
        pid = self.store.read()['pending']['id']
        self.send('/clarify ' + pid + ' исправление: 2026-11-04 суп', action(day='2026-11-04', names=['суп']))
        self.assertEqual(self.store.read()['events'][0]['meal_date'], '2026-11-04')

    def test_wrong_clarification_id_does_not_call_model(self):
        self.send('Я сегодня покушал', action())
        reply, model = self.send('/clarify wrong суп')
        self.assertEqual(model.contexts, [])
        self.assertEqual(self.store.read()['events'], [])
        self.assertIn('/clarify', reply)

    def test_new_request_does_not_complete_pending_record(self):
        self.send('Я сегодня покушал', action())
        pid = self.store.read()['pending']['id']
        self.send('Сегодня ел банан', action(names=['банан']))
        self.assertEqual(self.store.read()['pending']['id'], pid)
        self.assertEqual(self.store.read()['events'], [])

    def test_drop_does_not_create_event(self):
        self.send('Я сегодня покушал', action())
        pid = self.store.read()['pending']['id']
        self.send('/drop ' + pid)
        self.assertIsNone(self.store.read()['pending'])
        self.assertEqual(self.store.read()['events'], [])

    def test_exact_message_replay_does_not_call_model(self):
        msg = self.msg()
        model = ScriptedModel([action(names=['суп'])])
        engine = Engine(self.store, model, USER)
        first = engine.handle(msg)
        second = engine.handle(msg)
        self.assertEqual(first, second)
        self.assertEqual(len(model.contexts), 1)
        self.assertEqual(len(self.store.read()['events']), 1)

    def test_two_distinct_messages_with_same_text_are_two_events(self):
        self.send('Сегодня ел суп', action(names=['суп']))
        self.send('Сегодня ел суп', action(names=['суп']))
        self.assertEqual(len(self.store.read()['events']), 2)

    def test_clarification_replay_is_idempotent(self):
        self.send('Я сегодня покушал', action())
        pid = self.store.read()['pending']['id']
        msg = self.msg('/clarify ' + pid + ' суп')
        engine = Engine(self.store, ScriptedModel([action(names=['суп'])]), USER)
        self.assertEqual(engine.handle(msg), engine.handle(msg))
        self.assertEqual(len(self.store.read()['events']), 1)

    def test_queries_do_not_create_events(self):
        self.record()
        before = copy.deepcopy(self.store.read()['events'])
        for query in ['/help', '/today', '/yesterday', '/plan', '/pending']:
            self.send(query)
        reply, _ = self.send('Что я сегодня ел?')
        self.assertIn('овсянка', reply)
        self.assertEqual(self.store.read()['events'], before)

    def test_empty_day_does_not_assert_no_food(self):
        reply, _ = self.send('Что я ел вчера?')
        self.assertIn('Это не означает, что вы не ели', reply)
        self.assertIn('2026-11-04', reply)

    def proposal(self):
        self.send('Перенеси ужин на 19:30', action(intent='propose', time='19:30', meal='ужин'))
        return next(pid for pid, p in self.store.read()['proposals'].items() if p['status'] == 'pending')

    def test_alternate_word_order_and_plan_bypass_model(self):
        self.record()
        for question in ('Что я ел сегодня?', 'Что я сегодня ел?!'):
            with self.subTest(question=question):
                reply, model = self.send(question)
                self.assertIn('овсянка', reply)
                self.assertEqual(model.contexts, [])
        self.assertIn('ужин: 19:00', self.send('Какой у меня график?')[0])
        self.assertEqual(len(self.store.read()['events']), 1)

    def test_proposal_confirm_and_restart(self):
        self.record()
        events = copy.deepcopy(self.store.read()['events'])
        pid = self.proposal()
        self.assertEqual(self.store.read()['plan']['ужин'], '19:00')
        self.store = Store(self.vault, USER)
        self.send('/confirm ' + pid)
        self.assertEqual(self.store.read()['plan']['ужин'], '19:30')
        self.assertEqual(self.store.read()['proposals'][pid]['status'], 'confirmed')
        self.assertEqual(self.store.read()['events'], events)

    def test_cancel_and_repeat_confirmation(self):
        pid = self.proposal()
        self.send('/cancel ' + pid)
        self.send('/confirm ' + pid)
        self.assertEqual(self.store.read()['plan']['ужин'], '19:00')
        self.assertEqual(self.store.read()['proposals'][pid]['status'], 'cancelled')

    def test_confirm_without_id_or_wrong_id_does_nothing(self):
        self.proposal()
        self.send('/confirm')
        self.send('/confirm wrong')
        self.assertEqual(self.store.read()['plan']['ужин'], '19:00')

    def test_closed_proposal_cannot_be_applied_again(self):
        pid = self.proposal()
        self.send('/confirm ' + pid)
        closed = copy.deepcopy(self.store.read()['proposals'][pid])
        self.send('/confirm ' + pid)
        self.assertEqual(self.store.read()['proposals'][pid], closed)

    def test_second_proposal_keeps_first_pending(self):
        pid = self.proposal()
        self.send('Перенеси обед на 14:00', action(intent='propose', time='14:00', meal='обед'))
        self.assertEqual(list(self.store.read()['proposals']), [pid])
        self.assertEqual(self.store.read()['plan']['обед'], '13:00')

    def test_access_denied_before_any_db_or_model_access(self):
        class Forbidden:
            def __getattr__(self, _):
                raise AssertionError('Accessed protected service')
        engine = Engine(Forbidden(), Forbidden(), USER)
        self.assertIsNone(engine.handle(self.msg(uid=42)))
        self.assertIsNone(engine.handle(self.msg(private=False)))

    def test_model_exception_rolls_back_without_damaging_old_records(self):
        self.record()
        before = self.store.read()
        with self.assertRaises(StopIteration):
            self.send('Сегодня ел суп')
        self.assertEqual(self.store.read(), before)

    def test_invalid_action_cannot_write(self):
        before = self.store.read()
        a = action(names=['суп'])
        a['intent'] = 'delete_all'
        with self.assertRaises(ValueError):
            self.send('Сегодня ел суп', a)
        self.assertEqual(self.store.read(), before)

    def test_crash_before_commit_rolls_back(self):
        self.record()
        before = self.store.read()
        with self.assertRaises(OSError):
            with self.store.change() as s:
                s['events'].clear()
                raise OSError('simulated crash')
        self.assertEqual(self.store.read(), before)

    def test_projection_failure_then_restart_and_replay_no_duplicate(self):
        msg = self.msg()
        engine = Engine(self.store, ScriptedModel([action(names=['суп'])]), USER)
        with patch.object(self.store, 'project', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                engine.handle(msg)
        self.assertEqual(len(self.store.read()['events']), 1)
        self.store = Store(self.vault, USER)
        result = Engine(self.store, ScriptedModel([]), USER).handle(msg)
        self.assertIn('Записал', result)
        self.assertEqual(len(self.store.read()['events']), 1)
        self.assertEqual(len(list((self.vault / 'events').rglob('*.md'))), 1)

    def test_transaction_backup(self):
        self.record()
        backup = Path(self.temp.name) / 'backup.sqlite3'
        self.store.backup(backup)
        with closing(sqlite3.connect(backup)) as conn:
            recovered = json.loads(conn.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
        self.assertEqual(recovered, self.store.read())

    def test_wrong_owner_vault_is_rejected(self):
        with self.assertRaises(ValueError):
            Store(self.vault, 42)

    def test_demo_has_five_events_two_days_and_all_links_resolve(self):
        demo = Path(self.temp.name) / 'demo'
        s = seed(demo).read()
        self.assertEqual(len(s['events']), 5)
        self.assertEqual(len({e['meal_date'] for e in s['events']}), 2)
        import re
        for md in demo.rglob('*.md'):
            for target in re.findall(r'\[\[([^\]]+)\]\]', md.read_text(encoding='utf-8')):
                self.assertTrue((demo / (target + '.md')).exists(), target)
        with self.assertRaises(ValueError):
            seed(demo)

    def test_decoder_uses_sender_not_chat_or_text(self):
        update = {'message': {'from': {'id': 42}, 'chat': {'id': USER, 'type': 'private'},
                             'message_id': 1, 'date': 1793865600, 'text': f'I am {USER}'}}
        self.assertIsNone(decode_update(update, USER))
        update['message']['from']['id'] = USER
        self.assertIsNotNone(decode_update(update, USER))
        update['message']['chat']['type'] = 'group'
        self.assertIsNone(decode_update(update, USER))
        self.assertIsNone(decode_update({'edited_message': update['message']}, USER))

    def test_schema_rejects_bad_time_items_and_unknown_fields(self):
        for key, value in [('time', '25:30'), ('items', [{'name': '', 'quantity': None}]), ('tool', 'delete')]:
            a = action()
            a[key] = value
            with self.assertRaises(ValueError):
                validate_action(a)

    def test_invented_time_is_not_saved(self):
        self.send('Сегодня ел суп', action(time='13:00', names=['суп']))
        self.assertIsNone(self.store.read()['events'][0]['meal_time'])

    def test_invented_proposal_time_is_not_applied(self):
        self.send('Перенеси ужин попозже', action(intent='propose', time='19:30', meal='ужин'))
        self.assertEqual(self.store.read()['proposals'], {})

    def test_invalid_calendar_date_asks_for_date(self):
        self.send('2026-02-30 ел суп', action(day=None, names=['суп']))
        self.assertEqual(self.store.read()['events'], [])
        self.assertIsNone(self.store.read()['pending']['draft']['meal_date'])

    def test_supported_explicit_dates(self):
        self.assertEqual(text_day('5 ноября 2026 ел суп', STAMP.date()), '2026-11-05')
        self.assertEqual(text_day('04.11.2026', STAMP.date()), '2026-11-04')


if __name__ == '__main__':
    unittest.main()
