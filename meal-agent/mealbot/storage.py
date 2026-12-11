"""Transactional canonical state inside the vault + recoverable Markdown views."""
import copy
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock


def initial_state(user_id):
    return {'version': 1, 'profile': {'name': 'student', 'user_id': user_id,
            'timezone': 'Europe/Moscow'}, 'plan': {'завтрак': '08:30', 'обед': '13:00', 'ужин': '19:00'},
            'events': [], 'sources': {}, 'pending': None, 'proposals': {}, 'receipts': {}, 'offset': 0}


def atomic_text(target, text):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Reject redirected managed directories and files.
    if target.is_symlink() or any(p.is_symlink() for p in (target.parent, *target.parents)):
        raise OSError('Symlinks are not supported in a vault')
    try:
        if target.read_bytes() == text.encode('utf-8'):
            return
    except FileNotFoundError:
        pass
    fd, temp = tempfile.mkstemp(prefix='.write-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def note(data, body):
    # JSON values are valid YAML values. Unknown is always null.
    return '---\n' + '\n'.join(f'{k}: {json.dumps(v, ensure_ascii=False)}' for k, v in data.items()) + '\n---\n\n' + body + '\n'


class Store:
    def __init__(self, vault, user_id):
        self._write_lock = Lock()
        self.vault = Path(vault).resolve()
        self.vault.mkdir(parents=True, exist_ok=True)
        state_dir = self.vault / '.state'
        if state_dir.is_symlink():
            raise OSError('Symlink .state is not supported')
        state_dir.mkdir(exist_ok=True)
        self.db_path = state_dir / 'state.sqlite3'
        if self.db_path.is_symlink():
            raise OSError('Symlink database is not supported')
        with closing(self.connect()) as conn, conn:
            conn.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)')
            conn.execute('INSERT OR IGNORE INTO state VALUES (1, ?)', (json.dumps(initial_state(user_id), ensure_ascii=False),))
        state = self.read()
        if state['profile']['user_id'] != user_id:
            raise ValueError('Хранилище принадлежит другому пользователю. Выберите другую папку.')
        self.project(state)

    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=60)
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA journal_mode=DELETE')
        return conn

    def read(self):
        with closing(self.connect()) as conn, conn:
            return json.loads(conn.execute('SELECT body FROM state WHERE id=1').fetchone()[0])

    @contextmanager
    def change(self, *, project=True):
        # Keep projection ordered with respect to other commits in this process.
        with self._write_lock, closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            before = conn.execute('SELECT body FROM state WHERE id=1').fetchone()[0]
            state = json.loads(before)
            yield state
            after = json.dumps(state, ensure_ascii=False)
            if after != before:
                conn.execute('UPDATE state SET body=? WHERE id=1', (after,))
            conn.commit()
            if project:
                # A replay or restart may repair files after a post-commit error.
                self.project(state)

    def set_offset(self, value):
        with self.change(project=False) as state:
            state['offset'] = max(value, state['offset'])

    def project(self, state):
        def write(rel, data, body):
            atomic_text(self.vault / rel, note(data, body))
        write('profile/user.md', state['profile'], '# student\n\n[[index]] · [[plans/meal-plan]]')
        write('plans/meal-plan.md', {'type': 'daily-plan', 'user': '[[profile/user]]', **state['plan']},
              '# Ежедневный график\n\n' + '\n'.join(f'- {meal}: {time}' for meal, time in state['plan'].items()))
        for key, source in state['sources'].items():
            write(f'sources/{key}.md', {k: v for k, v in source.items() if k != 'text'},
                  '# Исходное сообщение\n\n' + '\n'.join('    ' + line for line in source['text'].splitlines()))
        days = {}
        for event in state['events']:
            rel = f"events/{event['meal_date']}/{event['event_id']}"
            data = copy.deepcopy(event)
            data['profile'] = '[[profile/user]]'
            data['source_refs'] = [f'[[sources/{key}]]' for key in event['source_refs']]
            write(rel + '.md', data, '# Приём пищи\n\n' + '\n'.join(data['source_refs']) + '\n\n[[profile/user]]')
            days.setdefault(event['meal_date'], []).append(f'[[{rel}]]')
        for day, refs in days.items():
            write(f'summaries/{day}.md', {'type': 'derived-summary', 'date': day}, '# ' + day + '\n\n' + '\n'.join('- ' + x for x in refs))
        write('dialogs/pending.md', {'pending': state['pending']}, '# Незавершённое уточнение\n\n' + ('Нет.' if not state['pending'] else '[[profile/user]]'))
        for pid, proposal in state['proposals'].items():
            write(f'proposals/{pid}.md', proposal, '# Изменение графика\n\n[[plans/meal-plan]]\n\n' + '\n'.join(f'[[sources/{x}]]' for x in proposal['source_refs']))
        atomic_text(self.vault / 'rules.md', '# Правила\n\nНеизвестное значение: null. План не является фактом. Количество, калории и время не угадываются.\n\n.state/state.sqlite3 — постоянная память. Markdown — восстанавливаемые представления, редактируйте управляемые данные через бота. Произвольные собственные заметки храните в personal/.\n')
        atomic_text(self.vault / 'index.md', '# Дневник питания\n\n[[profile/user]] · [[plans/meal-plan]] · [[rules]] · [[dialogs/pending]]\n\n## Дни\n\n' + '\n'.join(f'- [[summaries/{day}]]' for day in sorted(days)) + '\n\n## Предложения\n\n' + '\n'.join(f'- [[proposals/{pid}]]' for pid in state['proposals']) + '\n')

    def backup(self, destination):
        # SQLite backup API captures a consistent DB, unlike copying a live file.
        with closing(self.connect()) as src, closing(sqlite3.connect(destination)) as dst:
            src.backup(dst)
