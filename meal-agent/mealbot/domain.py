import re
from dataclasses import dataclass
from datetime import datetime, date, timedelta

MEALS = ('завтрак', 'обед', 'ужин', 'перекус', 'неизвестно')
PLAN_MEALS = MEALS[:3]


@dataclass(frozen=True)
class Message:
    user_id: int
    chat_id: int
    message_id: int
    sent_at: datetime
    text: str
    private: bool = True

    @property
    def key(self):
        return f'{self.chat_id}_{self.message_id}'


def day_value(value, anchor):
    if value is None:
        return None
    if value in ('today', 'yesterday', 'tomorrow'):
        return (anchor + timedelta(days={'today': 0, 'yesterday': -1, 'tomorrow': 1}[value])).isoformat()
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Неверная дата')
    return date.fromisoformat(value).isoformat()


def clock_value(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('Неверное время')
    return value


def validate_action(action):
    """Treat every model field as untrusted. No paths, code or arbitrary tools."""
    keys = {'intent', 'day', 'time', 'meal_type', 'items', 'question'}
    if not isinstance(action, dict) or set(action) != keys:
        raise ValueError('Некорректная структура ответа модели')
    if action['intent'] not in ('record', 'diary', 'plan', 'propose', 'future', 'clarify', 'multiple'):
        raise ValueError('Недопустимое действие')
    if action['meal_type'] not in MEALS:
        raise ValueError('Недопустимый тип еды')
    clock_value(action['time'])
    if action['day'] is not None:
        day_value(action['day'], date(2026, 1, 1))
    if not isinstance(action['items'], list) or len(action['items']) > 30:
        raise ValueError('Некорректные продукты')
    for item in action['items']:
        if not isinstance(item, dict) or set(item) != {'name', 'quantity'}:
            raise ValueError('Некорректный продукт')
        if not isinstance(item['name'], str) or not item['name'].strip() or len(item['name']) > 200:
            raise ValueError('Пустое или слишком длинное название')
        if item['quantity'] is not None and (not isinstance(item['quantity'], str) or not item['quantity'].strip() or len(item['quantity']) > 100):
            raise ValueError('Некорректное количество')
    if not isinstance(action['question'], str) or len(action['question']) > 500:
        raise ValueError('Некорректный вопрос')
    return action
