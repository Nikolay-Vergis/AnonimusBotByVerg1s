from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sqlite3
from pathlib import Path

import aiosqlite
from cryptography.fernet import Fernet, InvalidToken

# Абсолютный путь: не зависит от рабочей директории
DB_PATH = os.environ.get("DB_PATH") or str(
    Path(__file__).resolve().parent / "questions.db"
)
# Хранится максимум N последних ОТВЕЧЕННЫХ вопросов. Неотвеченные не удаляются никогда.
MAX_ANSWERED_KEPT = 1000

_fernet: Fernet | None = None
_hash_key: bytes = b""
_debug: bool = False  # DEBUG_SHOW_AUTHOR: хранить и показывать данные автора

_SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_enc BLOB,                 -- зашифрованный user_id (обнуляется после ответа)
    user_hash TEXT NOT NULL,       -- HMAC(user_id): для статистики, не обратим без ключа
    question_text TEXT NOT NULL,
    answer_text TEXT,
    answered_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    author_info TEXT               -- JSON с автором; заполняется ТОЛЬКО в debug-режиме
)
"""


def _connect() -> aiosqlite.Connection:
    return aiosqlite.connect(DB_PATH, timeout=10)


def _user_hash(user_id: int) -> str:
    return hmac.new(_hash_key, str(user_id).encode(), hashlib.sha256).hexdigest()


def _encrypt(user_id: int) -> bytes:
    assert _fernet is not None
    return _fernet.encrypt(str(user_id).encode())


async def _migrate_legacy(db: aiosqlite.Connection) -> None:
    """Старая схема хранила user_id/username/full_name открытым текстом."""
    async with db.execute("PRAGMA table_info(questions)") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    if "user_id" not in cols:
        return

    async with db.execute(
        "SELECT id, user_id, question_text, answer_text, answered_at, created_at "
        "FROM questions"
    ) as cur:
        rows = await cur.fetchall()

    await db.execute("DROP INDEX IF EXISTS idx_q_answered")
    await db.execute("DROP INDEX IF EXISTS idx_q_created")
    await db.execute("ALTER TABLE questions RENAME TO questions_old")
    await db.execute(_SCHEMA)
    for q_id, uid, text, answer, answered_at, created_at in rows:
        enc = None if answered_at else _encrypt(uid)
        await db.execute(
            "INSERT INTO questions (id, user_enc, user_hash, question_text, "
            "answer_text, answered_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (q_id, enc, _user_hash(uid), text, answer, answered_at, created_at),
        )
    await db.execute("DROP TABLE questions_old")
    await db.commit()


async def init_db(secret: str, debug: bool = False) -> None:
    global _fernet, _hash_key, _debug
    _debug = debug
    try:
        _fernet = Fernet(secret.encode())
    except ValueError as e:
        raise RuntimeError(
            "ANON_SECRET некорректен: нужен ключ Fernet "
            "(Fernet.generate_key().decode())"
        ) from e
    _hash_key = hashlib.sha256(b"user-hash:" + secret.encode()).digest()

    async with _connect() as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await _migrate_legacy(db)
        await db.execute(_SCHEMA)
        async with db.execute("PRAGMA table_info(questions)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "author_info" not in cols:
            await db.execute("ALTER TABLE questions ADD COLUMN author_info TEXT")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_q_answered ON questions(answered_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_q_created ON questions(created_at)"
        )
        await db.commit()

    # Файлы БД доступны только владельцу
    for suffix in ("", "-wal", "-shm"):
        p = Path(DB_PATH + suffix)
        if p.exists():
            os.chmod(p, 0o600)


async def save_question(
    user_id: int, text: str, author_info: str | None = None
) -> int:
    """Сохраняет вопрос. Имя и @username сохраняются ТОЛЬКО в debug-режиме."""
    async with _connect() as db:
        cursor = await db.execute(
            "INSERT INTO questions (user_enc, user_hash, question_text, author_info) "
            "VALUES (?, ?, ?, ?)",
            (_encrypt(user_id), _user_hash(user_id), text,
             author_info if _debug else None),
        )
        new_id = cursor.lastrowid
        # Чистим только старые ОТВЕЧЕННЫЕ, неотвеченные не трогаем
        await db.execute(
            """
            DELETE FROM questions
            WHERE answered_at IS NOT NULL
              AND id NOT IN (SELECT id FROM questions ORDER BY id DESC LIMIT ?)
            """,
            (MAX_ANSWERED_KEPT,),
        )
        await db.commit()
    return new_id


async def get_question(q_id: int) -> dict | None:
    """Данные вопроса БЕЗ личных данных автора."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, question_text, answer_text, answered_at, created_at, author_info, "
            "(user_enc IS NOT NULL) AS can_reply FROM questions WHERE id = ?",
            (q_id,),
        ) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


async def get_recipient(q_id: int) -> int | None:
    """Расшифровывает адресата ответа. Нужно только в момент отправки."""
    async with _connect() as db:
        async with db.execute(
            "SELECT user_enc FROM questions WHERE id = ? AND answered_at IS NULL",
            (q_id,),
        ) as cursor:
            row = await cursor.fetchone()
    if not row or row[0] is None or _fernet is None:
        return None
    try:
        return int(_fernet.decrypt(bytes(row[0])))
    except (InvalidToken, ValueError):
        return None


async def claim_question(q_id: int) -> bool:
    """Атомарно «занимает» неотвеченный вопрос. Защита от двойного ответа."""
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE questions SET answered_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND answered_at IS NULL",
            (q_id,),
        )
        await db.commit()
        return cursor.rowcount == 1


async def release_question(q_id: int) -> None:
    """Откат claim, если отправка ответа не удалась."""
    async with _connect() as db:
        await db.execute(
            "UPDATE questions SET answered_at = NULL, answer_text = NULL WHERE id = ?",
            (q_id,),
        )
        await db.commit()


async def finalize_question(q_id: int, answer_text: str) -> None:
    """Записывает ответ и стирает зашифрованный user_id: связь с автором уничтожена."""
    async with _connect() as db:
        # В debug-режиме author_info остаётся, чтобы автора было видно и после ответа
        sql = (
            "UPDATE questions SET answer_text = ?, user_enc = NULL WHERE id = ?"
            if _debug
            else "UPDATE questions SET answer_text = ?, user_enc = NULL, "
            "author_info = NULL WHERE id = ?"
        )
        await db.execute(sql, (answer_text, q_id))
        await db.commit()


async def get_questions_paginated(offset: int, limit: int) -> tuple[list[dict], int]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, question_text, answered_at, created_at "
            "FROM questions ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ) as cursor:
            rows = await cursor.fetchall()
        async with db.execute("SELECT COUNT(*) FROM questions") as cursor:
            total = (await cursor.fetchone())[0]
    return [dict(r) for r in rows], total


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_questions(query: str, limit: int = 20) -> list[dict]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, question_text, answered_at, created_at "
            "FROM questions WHERE question_text LIKE ? ESCAPE '\\' "
            "ORDER BY id DESC LIMIT ?",
            (f"%{_like_escape(query)}%", limit),
        ) as cursor:
            rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_stats() -> dict:
    async with _connect() as db:

        async def count(sql: str) -> int:
            async with db.execute(sql) as cursor:
                return (await cursor.fetchone())[0]

        return {
            "total": await count("SELECT COUNT(*) FROM questions"),
            "unanswered": await count(
                "SELECT COUNT(*) FROM questions WHERE answered_at IS NULL"
            ),
            "answered": await count(
                "SELECT COUNT(*) FROM questions WHERE answered_at IS NOT NULL"
            ),
            "unique_users": await count(
                "SELECT COUNT(DISTINCT user_hash) FROM questions"
            ),
            "today": await count(
                "SELECT COUNT(*) FROM questions "
                "WHERE date(created_at) = date('now')"
            ),
        }


async def clear_questions(only_answered: bool = False) -> int:
    """Удаляет вопросы (все или только отвеченные). Возвращает число удалённых.
    Счётчик id НЕ сбрасывается: старые уведомления в чате не смогут
    случайно сослаться на новые вопросы."""
    async with _connect() as db:
        cursor = await db.execute(
            "DELETE FROM questions WHERE answered_at IS NOT NULL"
            if only_answered
            else "DELETE FROM questions"
        )
        deleted = cursor.rowcount
        await db.commit()
        # Физически стираем данные из файла БД и WAL
        await db.execute("VACUUM")
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return deleted


def _backup_sync(dest: str) -> None:
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)  # атомарно и безопасно при работающем боте
    finally:
        dst.close()
        src.close()
    os.chmod(dest, 0o600)


async def make_backup(dest: Path) -> None:
    await asyncio.to_thread(_backup_sync, str(dest))
