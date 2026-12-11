"""Application operations. Only this layer may change domain state."""
import copy
import re
import uuid
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from .domain import PLAN_MEALS, validate_action

HELP = '''Я веду дневник фактически сообщённой еды.
Пример: Сегодня на завтрак в 08:30 ел овсянку и банан.
/today — дневник сегодня; /yesterday — вчера; /plan — график.
Можно спросить то же обычными словами.
Перенеси ужин на 19:30 — подготовить предложение.
/confirm НОМЕР или /cancel НОМЕР — решение по предложению.
/clarify НОМЕР текст — ответ на уточнение; /drop НОМЕР — закрыть черновик.
/pending — незавершённые диалоги. Даты: YYYY-MM-DD, ДД.ММ.ГГГГ, 5 ноября, сегодня/вчера.
Время и количество можно не указывать. /help — эта справка.'''

MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']


def _text_day(text, anchor, relative=True):
    """Date evidence comes from source text, never from an invented model date."""
    match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', text)
    if match:
        return date.fromisoformat(match[1]).isoformat()
    match = re.search(r'\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b', text)
    if match:
        return date(int(match[3]), int(match[2]), int(match[1])).isoformat()
    for number, name in enumerate(MONTHS, 1):
        match = re.search(r'\b(\d{1,2})\s+' + name + r'(?:\s+(\d{4}))?\b', text.lower())
        if match:
            return date(int(match[2] or anchor.year), number, int(match[1])).isoformat()
    if relative:
        for word, delta in [('позавчера', -2), ('вчера', -1), ('сегодня', 0), ('завтра', 1)]:
            if re.search(r'\b' + word + r'\b', text.lower()):
                return (anchor + timedelta(days=delta)).isoformat()
    return None


def text_day(text, anchor, relative=True):
    try:
        return _text_day(text, anchor, relative)
    except ValueError:
        return None  # Invalid calendar date must be clarified, never guessed.


def diary_question(text):
    return re.fullmatch(
        r'что\s+(?:я\s+)?(?:(?:сегодня|вчера|позавчера)\s+(?:ел|ела|съел|съела)'
        r'|(?:ел|ела|съел|съела)\s+(?:сегодня|вчера|позавчера))', text)


def local_query(text):
    normalized = text.casefold().strip().rstrip('?! .').strip()
    if diary_question(normalized):
        return 'diary'
    if normalized in ('какой у меня график', 'какой у меня график питания', 'покажи график питания'):
        return 'plan'
    return None


def refs_for_time(pending, key):
    return pending['source_refs'] + [key] if pending else [key]


def items_text(items):
    return ', '.join(x['name'] + (' (' + x['quantity'] + ')' if x['quantity'] else ' (количество неизвестно)') for x in items)


def event_text(event):
    return f"{event['meal_type']}, {event['meal_time'] or 'время неизвестно'}: {items_text(event['items'])}"


def diary(state, day):
    events = [e for e in state['events'] if e['meal_date'] == day and e['user_id'] == state['profile']['user_id']]
    if not events:
        return f'За {day} записей нет. Это не означает, что вы не ели.'
    events.sort(key=lambda e: (e['meal_time'] or '99:99', e['event_id']))
    return f'Дневник за {day}:\n' + '\n'.join('- ' + event_text(e) for e in events)


def pending_text(state):
    result = []
    if state['pending']:
        result.append('Уточнение: /clarify ' + state['pending']['id'] + ' ваш ответ')
    for pid, p in state['proposals'].items():
        if p['status'] == 'pending':
            result.append(f"{p['meal_type']}: {p['old']} → {p['new']}. /confirm {pid} или /cancel {pid}")
    return '\n'.join(result) or 'Незавершённых диалогов нет.'


class Engine:
    def __init__(self, store, model, allowed_user_id, now=None):
        self.store, self.model, self.allowed = store, model, allowed_user_id
        self.now = now or (lambda: datetime.now().astimezone())

    @staticmethod
    def can_overtake(msg):
        command = msg.text.strip().split(maxsplit=1)
        return bool(command and (command[0].lower().split('@')[0] in
                    ('/start', '/help', '/today', '/yesterday', '/plan', '/pending')
                    or local_query(msg.text)))

    def model_context(self, state, msg, sent):
        text = msg.text.strip()
        parts = text.split(maxsplit=2)
        pending = state['pending']
        if parts[0].lower().split('@')[0] == '/clarify':
            if len(parts) != 3 or not pending or parts[1] != pending['id']:
                return None
            text = parts[2]
        elif text.startswith('/') or local_query(text):
            return None
        else:
            pending = None
        anchor = pending['initial_day'] if pending else sent.date().isoformat()
        return {'text': text, 'initial_day': anchor, 'timezone': state['profile']['timezone'],
                'draft': copy.deepcopy(pending['draft']) if pending else None,
                'initial_text': state['sources'][pending['source_refs'][0]]['text'] if pending else None}

    def handle(self, msg):
        # Identity comes from the Telegram envelope. Check it before DB/model access.
        if msg.user_id != self.allowed or not msg.private:
            return None
        if msg.sent_at.tzinfo is None:
            raise ValueError('Нужно время отправки с часовым поясом')
        if not msg.text.strip() or len(msg.text) > 4000:
            return 'Нужен непустой текст до 4000 символов.'

        while True:
            snapshot = self.store.read()
            zone = ZoneInfo(snapshot['profile']['timezone'])
            sent = msg.sent_at.astimezone(zone)
            context = None if msg.key in snapshot['receipts'] else self.model_context(snapshot, msg, sent)
            action = validate_action(self.model.interpret(context)) if context else None

            with self.store.change() as state:
                if msg.key in state['receipts']:
                    return state['receipts'][msg.key]
                # A concurrent caller may have changed the draft during inference.
                if self.model_context(state, msg, sent) != context:
                    continue
                saved = self.now().astimezone(zone)
                state['sources'][msg.key] = {
                    'source_id': msg.key, 'user_id': msg.user_id, 'chat_id': msg.chat_id,
                    'message_id': msg.message_id, 'sent_at': sent.isoformat(),
                    'recorded_at': saved.isoformat(), 'text': msg.text,
                }
                reply = self.dispatch(state, msg, sent, saved, action)
                state['receipts'][msg.key] = reply
                return reply

    def dispatch(self, s, msg, sent, saved, action):
        text = msg.text.strip()
        parts = text.split(maxsplit=2)
        command = parts[0].lower().split('@')[0]
        if command in ('/start', '/help'):
            return HELP
        if command in ('/today', '/yesterday'):
            day = sent.date() - timedelta(days=command == '/yesterday')
            return diary(s, day.isoformat())
        query = local_query(text)
        if query == 'diary':
            return diary(s, text_day(text, sent.date()))
        if command == '/plan' or query == 'plan':
            return 'График:\n' + '\n'.join(f'{k}: {v}' for k, v in s['plan'].items())
        if command == '/pending':
            return pending_text(s)
        if command in ('/confirm', '/cancel'):
            pid = parts[1] if len(parts) == 2 else ''
            proposal = s['proposals'].get(pid)
            if not proposal or proposal['status'] != 'pending':
                return 'Такого ожидающего предложения нет. Посмотрите /pending.'
            proposal['source_refs'].append(msg.key)
            proposal['closed_at'] = saved.isoformat()
            if command == '/cancel':
                proposal['status'] = 'cancelled'
                return 'Предложение отменено. График сохранён без изменений.'
            if s['plan'][proposal['meal_type']] != proposal['old']:
                proposal['status'] = 'stale'
                return 'График уже изменился. Создайте новое предложение.'
            s['plan'][proposal['meal_type']] = proposal['new']
            proposal['status'] = 'confirmed'
            return f"График сохранён: {proposal['meal_type']} в {proposal['new']}."
        if command == '/drop':
            if len(parts) == 2 and s['pending'] and parts[1] == s['pending']['id']:
                s['pending'] = None
                return 'Черновик закрыт. Приём пищи не создан.'
            return 'Нужен номер открытого уточнения. Посмотрите /pending.'
        pending = None
        if command == '/clarify':
            if len(parts) != 3 or not s['pending'] or parts[1] != s['pending']['id']:
                return 'Используйте /clarify НОМЕР текст для открытого уточнения из /pending.'
            pending = s['pending']
            text = parts[2]
        elif text.startswith('/'):
            return 'Неизвестная команда. /help'
        anchor = date.fromisoformat(pending['initial_day']) if pending else sent.date()
        intent = action['intent']
        if intent == 'plan':
            return 'График:\n' + '\n'.join(f'{k}: {v}' for k, v in s['plan'].items())
        if intent == 'diary':
            day = text_day(text, anchor)
            if not day:
                return 'Укажите день дневника, например: Что я ел 2026-11-05?'
            return diary(s, day)
        if intent == 'future':
            return 'Это намерение поесть в будущем. Фактический приём пищи не записан.'
        if intent == 'multiple':
            return 'Опишите каждый приём пищи отдельным сообщением; факты пока не созданы.'
        if intent == 'propose':
            meal, time = action['meal_type'], action['time']
            if meal not in PLAN_MEALS or not time or time not in text:
                return 'Укажите завтрак, обед или ужин и точное время HH:MM.'
            if any(p['status'] == 'pending' for p in s['proposals'].values()):
                return 'Сначала подтвердите или отмените текущее предложение:\n' + pending_text(s)
            pid = uuid.uuid4().hex[:12]
            s['proposals'][pid] = {'id': pid, 'user_id': self.allowed, 'meal_type': meal,
                 'old': s['plan'][meal], 'new': time, 'status': 'pending',
                 'created_at': saved.isoformat(), 'source_refs': [msg.key]}
            return f"Предлагаю: {meal} {s['plan'][meal]} → {time}.\n/confirm {pid}\n/cancel {pid}"
        if intent == 'clarify':
            return 'Уточните, что и в какой день вы ели, либо задайте вопрос о дневнике. Факт пока не создан.'
        if s['pending'] and not pending:
            return 'Есть незавершённая запись. Ответьте через /clarify или закройте через /drop:\n' + pending_text(s)
        draft = copy.deepcopy(pending['draft']) if pending else {'meal_date': None, 'meal_time': None, 'meal_type': 'неизвестно', 'items': []}
        # A known initial day survives midnight. Explicit calendar date or an
        # explicitly phrased correction may change it.
        relative = not draft['meal_date'] or bool(re.search(r'исправ|дата|нет[, :]|не сегодня|не вчера', text.lower()))
        day = text_day(text, anchor, relative=relative)
        if day:
            draft['meal_date'] = day
        if action['time'] is not None:
            evidence = ' '.join(s['sources'][key]['text'] for key in refs_for_time(pending, msg.key))
            if action['time'] in evidence:
                draft['meal_time'] = action['time']
        if action['meal_type'] != 'неизвестно':
            draft['meal_type'] = action['meal_type']
        if action['items']:
            draft['items'] = action['items']
        refs = pending['source_refs'] + [msg.key] if pending else [msg.key]
        if draft['meal_date'] and date.fromisoformat(draft['meal_date']) > sent.date():
            return 'Будущая дата не является состоявшимся приёмом пищи. Факт не создан.'
        if not draft['meal_date'] or not draft['items']:
            pid = pending['id'] if pending else uuid.uuid4().hex[:12]
            s['pending'] = {'id': pid, 'user_id': self.allowed, 'initial_day': anchor.isoformat(),
                            'draft': draft, 'source_refs': refs}
            missing = []
            if not draft['meal_date']:
                missing.append('в какой день')
            if not draft['items']:
                missing.append('какие блюда или продукты')
            return f"Уточните: {', '.join(missing)}. Факт пока не создан.\n/clarify {pid} ваш ответ"
        event = {'event_id': uuid.uuid4().hex, 'user_id': self.allowed, **draft,
                 'source_refs': refs, 'recorded_at': saved.isoformat()}
        s['events'].append(event)
        if pending:
            s['pending'] = None
        return f"Записал за {event['meal_date']}: {event_text(event)}."
