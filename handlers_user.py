import html
import json
import logging
import time
from collections import deque

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import load_config
from db import save_question

config = load_config()
router = Router(name="user")
# Только личные чаты: в группах бот молчит
router.message.filter(F.chat.type == "private")

MAX_QUESTION_LEN = 1500
MIN_INTERVAL = 15  # секунд между вопросами
MAX_PER_HOUR = 10

_history: dict[int, deque[float]] = {}

ASK_AGAIN_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Задать ещё вопрос", callback_data="ask_again")]
    ]
)


def _check_rate(user_id: int) -> int:
    """0 — можно отправлять, иначе сколько секунд подождать. Хранится только в памяти."""
    now = time.monotonic()
    if len(_history) > 5000:
        for uid in [u for u, d in _history.items() if not d or now - d[-1] > 3600]:
            del _history[uid]
    dq = _history.setdefault(user_id, deque())
    while dq and now - dq[0] > 3600:
        dq.popleft()
    if dq and now - dq[-1] < MIN_INTERVAL:
        return int(MIN_INTERVAL - (now - dq[-1])) + 1
    if len(dq) >= MAX_PER_HOUR:
        return int(3600 - (now - dq[0])) + 1
    dq.append(now)
    return 0


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Привет!\n\n"
        "Это бот для <b>анонимных вопросов</b>.\n\n"
        "Просто напиши свой вопрос одним сообщением — "
        "я передам его администратору. "
        "Твоё имя и @username <b>не сохраняются и не показываются</b>."
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "ℹ️ <b>Как пользоваться ботом:</b>\n\n"
        "1. Напиши свой вопрос текстом.\n"
        "2. Бот передаст его администратору анонимно.\n"
        "3. Ответ придёт сюда же, когда администратор его подготовит.\n\n"
        "Команды:\n"
        "/start — приветствие\n"
        "/help — эта справка"
    )


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message) -> None:
    await message.answer(
        "🤔 Неизвестная команда.\n"
        "Используйте /start или /help, либо просто напишите вопрос."
    )


@router.callback_query(F.data == "ask_again")
async def cb_ask_again(call: CallbackQuery) -> None:
    if isinstance(call.message, Message):
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await call.message.answer(
            "✍️ Напиши свой следующий вопрос одним сообщением — "
            "я передам его анонимно."
        )
    await call.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def handle_question(message: Message, bot: Bot) -> None:
    user = message.from_user
    if user is None or message.text is None:
        return

    text = message.text.strip()
    if not text:
        return
    if len(text) > MAX_QUESTION_LEN:
        await message.answer(
            f"✂️ Вопрос слишком длинный ({len(text)} симв.). "
            f"Максимум — {MAX_QUESTION_LEN}. Сократите, пожалуйста."
        )
        return

    wait = _check_rate(user.id)
    if wait:
        await message.answer(f"⏳ Слишком часто. Подождите {wait} с и повторите.")
        return

    # В БД попадает только user_id (в зашифрованном виде) — имя и username не сохраняются.
    author_info = None
    if config.debug_show_author:
        author_info = json.dumps(
            {"id": user.id, "username": user.username, "full_name": user.full_name},
            ensure_ascii=False,
        )
    record_id = await save_question(user_id=user.id, text=text, author_info=author_info)

    admin_markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Отметить отвеченным",
                    callback_data=f"mark_answered:{record_id}",
                )
            ]
        ]
    )
    admin_text = (
        f"📩 <b>Новый анонимный вопрос</b> <code>#{record_id}</code>\n\n"
        f"{html.escape(text)}\n\n"
        f"<i>Ответьте (Reply) на это сообщение, чтобы ответить пользователю.</i>"
    )
    try:
        await bot.send_message(config.admin_id, admin_text, reply_markup=admin_markup)
    except Exception:
        logging.exception("Не удалось уведомить админа о вопросе #%s", record_id)
        # Запасной вариант: простой текст без HTML. Вопрос в любом случае уже в БД.
        try:
            await bot.send_message(
                config.admin_id,
                f"📩 Новый анонимный вопрос #{record_id}\n\n{text}\n\n"
                "Ответьте (Reply) на это сообщение, чтобы ответить пользователю.",
                parse_mode=None,
                reply_markup=admin_markup,
            )
        except Exception:
            logging.exception("Запасная отправка вопроса #%s тоже не удалась", record_id)

    await message.answer(
        "✅ Ваш вопрос отправлен анонимно!\n"
        "Ответ придёт сюда, когда администратор его подготовит.",
        reply_markup=ASK_AGAIN_MARKUP,
    )


@router.message()
async def non_text(message: Message) -> None:
    await message.answer("📝 Пожалуйста, отправьте ваш вопрос обычным текстом.")
