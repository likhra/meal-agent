import argparse
import os
import sys
import time
from pathlib import Path
from .config import Config, load_env
from .demo import seed
from .engine import Engine
from .llm import LLM
from .lock import instance_lock
from .storage import Store
from .telegram_api import Telegram, run


def main():
    parser = argparse.ArgumentParser(description='Лабораторная: Telegram + ИИ + Obsidian')
    parser.add_argument('command', choices=['run', 'seed', 'identify', 'remove-webhook', 'backup', 'rebuild'])
    parser.add_argument('--vault', type=Path, default=Path('./sample-vault'))
    parser.add_argument('--output', type=Path, default=Path('./backup.sqlite3'))
    args = parser.parse_args()
    if args.command == 'seed':
        seed(args.vault.resolve())
        print('Создано 5 синтетических событий за два дня. Это локальная демонстрация.')
        return
    if args.command in ('identify', 'remove-webhook'):
        load_env()
        token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
        if not token:
            raise ValueError('Заполните TELEGRAM_BOT_TOKEN в .env')
        api = Telegram(token)
        if args.command == 'remove-webhook':
            api.call('deleteWebhook', drop_pending_updates=False)
            print('Webhook отключён, ожидающие сообщения сохранены.')
            return
        print('Напишите своему боту личное сообщение. Будут показаны только ID отправителей.')
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            updates = api.call('getUpdates', timeout=20, allowed_updates=['message'])
            ids = {u['message']['from']['id'] for u in updates if 'message' in u and
                   u['message'].get('chat', {}).get('type') == 'private' and 'from' in u['message']}
            if ids:
                print('ID отправителей (выберите свой):', ', '.join(map(str, sorted(ids))))
                return
        print('Личные сообщения не получены. Проверьте токен и webhook.')
        return
    cfg = Config.read()
    with instance_lock(cfg.vault):
        store = Store(cfg.vault, cfg.user_id)
        if args.command == 'backup':
            if args.output.exists():
                raise ValueError('Файл резервной копии уже существует. Выберите новый --output.')
            store.backup(args.output)
            print('Согласованная резервная копия создана. Храните её конфиденциально.')
        elif args.command == 'rebuild':
            store.project(store.read())
            print('Markdown восстановлен из транзакционной базы.')
        else:
            run(Telegram(cfg.token), Engine(store, LLM(cfg.base_url, cfg.api_key, cfg.model), cfg.user_id), store)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('Остановлено.')
    except Exception as exc:
        # Config errors are authored by us. Never expose network exception URLs.
        if isinstance(exc, (ValueError, RuntimeError)):
            print('Ошибка:', str(exc), file=sys.stderr)
        else:
            print('Ошибка запуска:', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
