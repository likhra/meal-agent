"""Synthetic replay, never presented as a real Telegram/LLM test."""
from datetime import datetime
from .domain import Message
from .engine import Engine
from .storage import Store

DEMO_USER = 10001  # Synthetic учебный identifier, not a real Telegram identity.


def action(intent='record', day='today', time=None, meal='неизвестно', names=()):
    return {'intent': intent, 'day': day, 'time': time, 'meal_type': meal,
            'items': [{'name': name, 'quantity': None} for name in names], 'question': ''}


class ScriptedModel:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.contexts = []

    def interpret(self, context):
        self.contexts.append(context)
        return next(self.actions)


def seed(vault):
    if (vault / '.state' / 'state.sqlite3').exists():
        raise ValueError('Не перезаписываю существующую базу. Укажите новую папку.')
    store = Store(vault, DEMO_USER)
    rows = [
        ('2026-11-05T08:40:00+03:00', 'Сегодня на завтрак в 08:30 ел овсянку и банан', '08:30', 'завтрак', ['овсянка', 'банан']),
        ('2026-11-05T13:20:00+03:00', 'Сегодня в 13:00 на обед ел суп', '13:00', 'обед', ['суп']),
        ('2026-11-05T19:40:00+03:00', 'Сегодня на ужин в 19:00 ел рыбу и рис', '19:00', 'ужин', ['рыба', 'рис']),
        ('2026-11-06T09:00:00+03:00', 'Сегодня на завтрак в 08:30 ел творог', '08:30', 'завтрак', ['творог']),
        ('2026-11-06T13:30:00+03:00', 'Сегодня на обед в 13:00 ел гречку', '13:00', 'обед', ['гречка']),
    ]
    answers = []
    for i, (stamp, text, clock, meal, names) in enumerate(rows, 1):
        moment = datetime.fromisoformat(stamp)
        engine = Engine(store, ScriptedModel([action(time=clock, meal=meal, names=names)]), DEMO_USER, now=lambda m=moment: m)
        answers.append(engine.handle(Message(DEMO_USER, DEMO_USER, i, moment, text)))
    from .storage import atomic_text
    atomic_text(vault / 'SYNTHETIC.md', '# Учебные данные\n\nВсе пять сообщений, ID и результаты синтетические. Они созданы локально ScriptedModel, а не получены через Telegram или реальную языковую модель.\n\n' + '\n\n'.join(answers) + '\n')
    return store
