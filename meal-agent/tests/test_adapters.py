"""Network contracts are mocked; these are not real service tests."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch
from mealbot.llm import LLM
from mealbot.storage import Store
from mealbot.engine import Engine
from mealbot.demo import ScriptedModel, action
from mealbot.telegram_api import Telegram, enqueue, run
from mealbot.lock import instance_lock


class HTTPResponse:
    def __init__(self, value):
        self.value = value
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def read(self, limit):
        return json.dumps(self.value).encode('utf-8')


class AdapterTests(unittest.TestCase):
    def test_llm_sends_schema_and_minimal_context(self):
        context = {'text': 'Сегодня ел суп', 'initial_day': '2026-11-05', 'timezone': 'Europe/Moscow', 'draft': None, 'initial_text': None}
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(action(names=['суп']))}}]}
        with patch('mealbot.llm.urlopen', return_value=HTTPResponse(response)) as call:
            result = LLM('https://example.invalid/v1', 'TEST_ONLY_KEY', 'TEST_MODEL').interpret(context)
        request = call.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://example.invalid/v1/chat/completions')
        self.assertTrue(payload['response_format']['json_schema']['strict'])
        self.assertEqual(json.loads(payload['messages'][1]['content']), context)
        self.assertEqual(result['intent'], 'record')

    def test_model_refusal_or_truncation_not_accepted(self):
        for choice in [{'finish_reason': 'length', 'message': {'content': '{}'}},
                       {'finish_reason': 'stop', 'message': {'refusal': 'test'}}]:
            with patch('mealbot.llm.urlopen', return_value=HTTPResponse({'choices': [choice]})):
                with self.assertRaises(ValueError):
                    LLM('https://example.invalid', 'TEST', 'TEST').interpret({})

    def test_telegram_plain_text_without_parse_mode(self):
        with patch('mealbot.telegram_api.urlopen', return_value=HTTPResponse({'ok': True, 'result': {}})) as call:
            Telegram('TEST_TOKEN').send(10001, '<b>еда</b>')
        payload = json.loads(call.call_args.args[0].data)
        self.assertEqual(payload, {'chat_id': 10001, 'text': '<b>еда</b>'})

    def test_telegram_api_rejection_is_sanitized(self):
        with patch('mealbot.telegram_api.urlopen', return_value=HTTPResponse({'ok': False, 'description': 'provider details TEST_TOKEN'})):
            with self.assertRaises(RuntimeError) as err:
                Telegram('TEST_TOKEN').call('getMe')
        self.assertNotIn('TEST_TOKEN', str(err.exception))

    def update(self):
        return {'update_id': 50, 'message': {'message_id': 7, 'from': {'id': 10001},
             'chat': {'id': 10001, 'type': 'private'}, 'date': 1793865600, 'text': 'Сегодня ел суп'}}

    def fake_api(self, updates, fail_send=False, expected_replies=1, on_send=None):
        class FakeAPI:
            def __init__(self):
                self.sequence = iter(updates)
                self.sent = []
                self.fail = fail_send
                self.delivered = Event()
            def call(self, method, **kwargs):
                if method == 'getWebhookInfo':
                    return {'url': ''}
                if method == 'getMe':
                    return {}
                if method == 'getUpdates':
                    result = next(self.sequence, None)
                    if result is None:
                        if not self.delivered.wait(8):
                            self.timed_out = True
                        raise KeyboardInterrupt
                    return result() if callable(result) else result
                raise AssertionError(method)
            def send(self, chat, text):
                if self.fail:
                    self.fail = False
                    raise OSError('simulated network error')
                self.sent.append(text)
                if on_send:
                    on_send(text)
                if len(self.sent) == expected_replies:
                    self.delivered.set()
        return FakeAPI()

    def test_send_failure_replays_same_update_without_duplicate_event(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder), 10001)
            model = ScriptedModel([action(names=['суп'])])
            engine = Engine(store, model, 10001)
            api = self.fake_api([[self.update()], [self.update()], None], fail_send=True)
            with redirect_stdout(io.StringIO()):
                run(api, engine, store)
            self.assertEqual(len(store.read()['events']), 1)
            self.assertEqual(store.read()['offset'], 51)
            self.assertEqual(len(model.contexts), 1)
            self.assertEqual(len(api.sent), 1)

    def test_model_error_leaves_no_event_and_does_not_block_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder), 10001)
            api = self.fake_api([[self.update()], None])
            with redirect_stdout(io.StringIO()):
                run(api, Engine(store, ScriptedModel([]), 10001), store)
            self.assertEqual(store.read()['events'], [])
            self.assertEqual(store.read()['offset'], 51)
            self.assertIn('Факт не создан', api.sent[0])

    def test_postcommit_failure_recovers_success_receipt_without_lying(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder), 10001)
            real_project = store.project
            count = 0
            def flaky(state):
                nonlocal count
                count += 1
                if count == 1:
                    raise OSError('simulated projection error')
                real_project(state)
            api = self.fake_api([[self.update()], None])
            with patch.object(store, 'project', side_effect=flaky), redirect_stdout(io.StringIO()):
                run(api, Engine(store, ScriptedModel([action(names=['суп'])]), 10001), store)
            self.assertEqual(len(store.read()['events']), 1)
            self.assertIn('Записал', api.sent[0])
            self.assertEqual(len(list((Path(folder) / 'events').rglob('*.md'))), 1)

    def test_help_completes_while_model_is_waiting(self):
        started, release = Event(), Event()

        class SlowModel:
            def interpret(self, context):
                started.set()
                if not release.wait(5):
                    raise RuntimeError('Help did not bypass inference')
                return action(names=['суп'])

        def help_update():
            self.assertTrue(started.wait(2))
            update = self.update()
            update['update_id'] += 1
            update['message']['message_id'] += 1
            update['message']['text'] = '/help'
            return [update]

        def on_send(text):
            if text.startswith('Я веду'):
                release.set()

        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder), 10001)
            api = self.fake_api([[self.update()], help_update], expected_replies=2, on_send=on_send)
            with redirect_stdout(io.StringIO()):
                run(api, Engine(store, SlowModel(), 10001), store)
            self.assertTrue(api.sent[0].startswith('Я веду'))
            self.assertTrue(api.sent[1].startswith('Записал'))
            self.assertEqual(store.read()['telegram_inbox'], {})

    def test_inbox_and_offset_survive_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder), 10001)
            enqueue([self.update()], Engine(store, ScriptedModel([]), 10001), store)
            store = Store(Path(folder), 10001)
            self.assertEqual(store.read()['offset'], 51)
            api = self.fake_api([])
            with redirect_stdout(io.StringIO()):
                run(api, Engine(store, ScriptedModel([action(names=['суп'])]), 10001), store)
            self.assertTrue(api.sent[0].startswith('Записал'))
            self.assertEqual(store.read()['telegram_inbox'], {})

    def test_instance_lock_rejects_second_process_handle(self):
        with tempfile.TemporaryDirectory() as folder:
            with instance_lock(folder):
                with self.assertRaises(RuntimeError):
                    with instance_lock(folder):
                        pass


if __name__ == '__main__':
    unittest.main()
