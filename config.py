import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv() -> None:
    """Подхватывает .env из папки бота (для локального запуска, например на Windows).
    Уже заданные переменные окружения имеют приоритет. На VPS это делает systemd."""
    path = Path(__file__).resolve().parent / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_id: int
    secret: str  # Fernet-ключ: шифрует user_id в БД и подписывает хеши
    debug_show_author: bool = False  # ТОЛЬКО для отладки: админ видит автора


def load_config() -> Config:
    _load_dotenv()
    token = os.environ.get("BOT_TOKEN", "").strip()
    admin_raw = os.environ.get("ADMIN_ID", "").strip()
    secret = os.environ.get("ANON_SECRET", "").strip()

    if not token:
        raise RuntimeError("Переменная окружения BOT_TOKEN не задана")
    if not admin_raw or not admin_raw.isdigit():
        raise RuntimeError("Переменная окружения ADMIN_ID не задана или не число")
    if not secret:
        raise RuntimeError(
            "Переменная окружения ANON_SECRET не задана. Сгенерируйте ключ:\n"
            "  python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        )

    debug = os.environ.get("DEBUG_SHOW_AUTHOR", "").strip().lower() in ("1", "true", "yes", "on")
    return Config(
        bot_token=token, admin_id=int(admin_raw), secret=secret, debug_show_author=debug
    )
