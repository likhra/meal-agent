"""Telegram polling with a persistent inbox and independent read-only commands."""
import json
import time
from dataclasses import asdict
from threading import Event, Thread
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from .domain import Message


class Telegram:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot' + token + '/'

    def call(self, method, **params):
        req = Request(self.base + method, data=json.dumps(params).encode('utf-8'),
                      headers={'Content-Type': 'application/json'})
        with urlopen(req, timeout=40) as response:
            data = json.loads(response.read(4_000_000))
        if not data.get('ok'):
            raise RuntimeError('Telegram API отклонил запрос')
        return data['result']

    def send(self, chat_id, text):
        # Plain text: no user text is interpreted as HTML/Markdown.
        for start in range(0, len(text), 3000):
            self.call('sendMessage', chat_id=chat_id, text=text[start:start+3000])


def decode_update(update, allowed):
    """Reject non-private, foreign, edited, forwarded and non-text messages early."""
    m = update.get('message')
    if not isinstance(m, dict):
        return None
    sender, chat = m.get('from', {}), m.get('chat', {})
    if sender.get('id') != allowed or sender.get('is_bot') or chat.get('type') != 'private':
        return None
    if not isinstance(m.get('text'), str) or m.get('forward_origin'):
        return None
    return Message(sender['id'], chat['id'], m['message_id'],
                   datetime.fromtimestamp(m['date'], timezone.utc), m['text'])


def process(api, engine, store, msg):
    started = time.monotonic()
    try:
        reply = engine.handle(msg)
    except Exception as exc:
        # Never log message bodies, URLs, credentials or provider responses.
        print('Обработка не завершена:', type(exc).__name__)
        if msg.key in store.read()['receipts']:
            # The domain commit succeeded. Retry projection before sending its receipt.
            reply = engine.handle(msg)
        else:
            with store.change(project=False) as state:
                reply = state['receipts'].setdefault(
                    msg.key, 'Не удалось интерпретировать сообщение. Факт не создан. '
                    'Уточните дату и блюда или повторите запрос позже.')
    handled = time.monotonic()
    if reply:
        api.send(msg.chat_id, reply)
    print(f'Обработка: {handled - started:.2f} с, отправка Telegram: {time.monotonic() - handled:.2f} с.')


def consume(api, engine, store, fast, wake, stop):
    while not stop.is_set():
        wake.clear()
        if stop.is_set():
            return
        try:
            inbox = store.read().get('telegram_inbox', {})
            for key, entry in inbox.items():
                msg = Message(**{**entry, 'sent_at': datetime.fromisoformat(entry['sent_at'])})
                if engine.can_overtake(msg) != fast:
                    continue
                process(api, engine, store, msg)
                with store.change(project=False) as state:
                    state['telegram_inbox'].pop(key, None)
                break
            else:
                wake.wait()
        except Exception as exc:
            print('Повтор обработки или отправки:', type(exc).__name__)
            stop.wait(3)


def enqueue(updates, engine, store):
    # Telegram drops acknowledged updates. Persist authorized messages and
    # their next polling offset in the same commit before acknowledging them.
    with store.change(project=False) as state:
        inbox = state.setdefault('telegram_inbox', {})
        for update in updates:
            update_id = update['update_id']
            if update_id < state['offset']:
                continue
            msg = decode_update(update, engine.allowed)
            if msg:
                inbox[str(update_id)] = {**asdict(msg), 'sent_at': msg.sent_at.isoformat()}
            state['offset'] = update_id + 1


def run(api, engine, store):
    if api.call('getWebhookInfo').get('url'):
        raise ValueError('У бота настроен webhook. Отключите его командой python -m mealbot remove-webhook.')
    api.call('getMe')
    print('Бот запущен. Для остановки Ctrl+C. Секреты и тексты не выводятся.')
    stop = Event()
    workers = []
    for fast in (True, False):
        wake = Event()
        worker = Thread(target=consume, args=(api, engine, store, fast, wake, stop))
        worker.start()
        workers.append((worker, wake))

    try:
        while True:
            try:
                offset = store.read()['offset']
                updates = api.call('getUpdates', offset=offset, timeout=25,
                                   allowed_updates=['message'])
                if updates:
                    enqueue(updates, engine, store)
                    for _, wake in workers:
                        wake.set()
            except Exception as exc:
                print('Опрос Telegram будет повторён:', type(exc).__name__)
                time.sleep(3)
    except KeyboardInterrupt:
        print('Останавливаю бота. Если запрос уже обрабатывается, дождитесь его завершения.')
    finally:
        stop.set()
        for _, wake in workers:
            wake.set()
        for worker, _ in workers:
            worker.join()
    print('Бот остановлен.')
