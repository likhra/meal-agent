"""Read only explicit settings; never print credentials."""
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


def load_env(path=Path('.env')):
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip().strip('\"').strip("'"))


@dataclass(frozen=True)
class Config:
    token: str
    user_id: int
    vault: Path
    base_url: str
    api_key: str
    model: str

    @classmethod
    def read(cls):
        load_env()
        try:
            uid = int(os.environ.get('ALLOWED_USER_ID', ''))
            if uid <= 0:
                raise ValueError
        except ValueError:
            raise ValueError('Укажите положительный ALLOWED_USER_ID в .env') from None
        token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
        key = os.environ.get('LLM_API_KEY', '')
        if not token or not key:
            raise ValueError('Заполните TELEGRAM_BOT_TOKEN и LLM_API_KEY в .env')
        base = os.environ.get('LLM_BASE_URL', 'https://api.openai.com/v1').rstrip('/')
        url = urlparse(base)
        if url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1')):
            raise ValueError('LLM_BASE_URL: нужен HTTPS либо локальный HTTP')
        return cls(token, uid, Path(os.environ.get('VAULT_PATH', './vault')).resolve(),
                   base, key, os.environ.get('LLM_MODEL', 'gpt-6.1-terra'))
