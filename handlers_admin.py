import html
import json
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import load_config
from db import (
    claim_question,
    clear_questions,
    finalize_question,
    get_question,
    get_questions_paginated,
    get_recipient,
    get_stats,
    make_backup,
    release_question,
    search_questions,
)
from filters import IsAdmin

config = load_config()
router = Router(name="admin")
router.message.filter(IsAdmin(config.admin_id), F.chat.type == "private")
router.callback_query.filter(IsAdmin(config.admin_id))

PAGE_SIZE = 5
MAX_ANSWER_LEN = 2000

# Reply засчитывается только на сообщения, где номер вопроса стоит в заголовке
# (а не в списке, где #id много).
_HEADER_RE = re.compile(r"^(?:📩 Новый анонимный вопрос|Вопрос) #(\d+)")


def _icon(q: dict) -> str:
    return "✅" if q.get("answered_at") else "🕓"


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "…"


async def _show(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None) -> None:
    """Редактирует сообщение, а если нельзя (старое/недоступное) — шлёт новое."""
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        await call.bot.send_message(call.from_user.id, text, reply_markup=markup)
    except AttributeError:
        await call.bot.send_message(call.from_user.id, text, reply_markup=markup)


# ---------- рендер списка ----------
async def _render_list(page: int) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, page)
    offset = page * PAGE_SIZE
    questions, total = await get_questions_paginated(offset, PAGE_SIZE)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)

    if not questions:
        text = "📭 Вопросов пока нет."
    else:
        lines = [f"📋 <b>Вопросы</b> — страница {page + 1}/{total_pages}\n"]
        for q in questions:
            preview = q["question_text"][:60].replace("\n", " ")
            if len(q["question_text"]) > 60:
                preview += "…"
            lines.append(
                f"{_icon(q)} <code>#{q['id']}</code> — {html.escape(preview)}"
            )
        text = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    q_row: list[InlineKeyboardButton] = []
    for q in questions:
        q_row.append(
            InlineKeyboardButton(
                text=f"{_icon(q)} #{q['id']}", callback_data=f"view:{q['id']}"
            )
        )
        if len(q_row) == 5:
            rows.append(q_row)
            q_row = []
    if q_row:
        rows.append(q_row)

    pag: list[InlineKeyboardButton] = []
    if page > 0:
        pag.append(InlineKeyboardButton(text="⬅️", callback_data=f"list:{page - 1}"))
    pag.append(
        InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop")
    )
    if page + 1 < total_pages:
        pag.append(InlineKeyboardButton(text="➡️", callback_data=f"list:{page + 1}"))
    rows.append(pag)
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=f"list:{page}")])

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- рендер детали (без каких-либо данных об авторе) ----------
async def _render_detail(q_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    q = await get_question(q_id)
    if not q:
        return f"❌ Вопрос <code>#{q_id}</code> не найден.", None

    status = "✅ Отвечен" if q.get("answered_at") else "🕓 Ожидает ответа"
    parts = [
        f"Вопрос <code>#{q['id']}</code> — {status}",
        f"📅 <code>{q['created_at']}</code> UTC",
        "",
        f"📝 <b>Текст:</b>\n{html.escape(_clip(q['question_text'], 1800))}",
    ]

    if q.get("author_info"):
        try:
            a = json.loads(q["author_info"])
            parts[3:3] = [
                "",
                "🐞 <b>DEBUG</b>",
                f"👤 <b>От:</b> {html.escape(a.get('full_name') or '')}"
                + (f" (@{html.escape(a['username'])})" if a.get("username") else ""),
                f"🆔 <b>User ID:</b> <code>{a.get('id')}</code>",
            ]
        except (ValueError, TypeError):
            pass

    if q.get("answered_at"):
        answer_text = q.get("answer_text") or ""
        if answer_text.startswith("["):
            parts += [
                "",
                f"✅ <b>Отвечен</b> (<code>{q['answered_at']}</code> UTC)",
                f"📝 <i>{html.escape(answer_text)}</i>",
            ]
        else:
            parts += [
                "",
                f"✅ <b>Ответ</b> от <code>{q['answered_at']}</code> UTC:",
                html.escape(_clip(answer_text, 1800)),
            ]
    else:
        parts += ["", "💡 <i>Отправьте Reply на это сообщение, чтобы ответить.</i>"]

    rows: list[list[InlineKeyboardButton]] = []
    if not q.get("answered_at"):
        rows.append(
            [
                InlineKeyboardButton(
                    text="✅ Отметить отвеченным",
                    callback_data=f"mark_answered:{q_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 К списку", callback_data="list:0")])
    return "\n".join(parts), InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- отправка ответа пользователю ----------
async def _send_answer(bot: Bot, q_id: int, answer: str) -> tuple[bool, str]:
    answer = answer.strip()
    if not answer:
        return False, "Пустой ответ."
    if len(answer) > MAX_ANSWER_LEN:
        return False, f"Ответ слишком длинный ({len(answer)}), максимум {MAX_ANSWER_LEN}."

    q = await get_question(q_id)
    if not q:
        return False, f"Вопрос <code>#{q_id}</code> не найден."
    if q.get("answered_at"):
        return False, f"На вопрос <code>#{q_id}</code> уже был дан ответ."

    recipient = await get_recipient(q_id)
    if recipient is None:
        return False, f"Не удалось определить адресата вопроса <code>#{q_id}</code>."

    # Атомарно занимаем вопрос: двойной Reply не отправит ответ дважды
    if not await claim_question(q_id):
        return False, f"На вопрос <code>#{q_id}</code> уже был дан ответ."

    text = f"💬 <b>Ответ на ваш вопрос:</b>\n\n{html.escape(answer)}"
    try:
        await bot.send_message(recipient, text)
    except Exception as e:
        await release_question(q_id)
        logging.warning("Не удалось доставить ответ на #%s: %s", q_id, type(e).__name__)
        return False, (
            "Не удалось отправить ответ пользователю "
            f"(возможно, он заблокировал бота): {html.escape(str(e))}"
        )

    await finalize_question(q_id, answer)
    return True, f"Ответ на <code>#{q_id}</code> отправлен пользователю."


def _stats_text(s: dict) -> str:
    return (
        "📊 <b>Статистика</b>\n\n"
        f"📥 Всего вопросов: <b>{s['total']}</b>\n"
        f"🕓 Ожидают ответа: <b>{s['unanswered']}</b>\n"
        f"✅ Отвечено: <b>{s['answered']}</b>\n"
        f"👥 Уникальных пользователей: <b>{s['unique_users']}</b>\n"
        f"📅 Сегодня: <b>{s['today']}</b>"
    )


# ---------- команды ----------
@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Вопросы", callback_data="list:0"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="stats"),
            ],
            [InlineKeyboardButton(text="🗑 Очистить БД", callback_data="clear_menu")],
        ]
    )
    await message.answer(
        "🛠 <b>Админ-панель</b>\n\n"
        "Команды:\n"
        "<code>/list [стр]</code> — список вопросов\n"
        "<code>/view &lt;id&gt;</code> — детали\n"
        "<code>/reply &lt;id&gt; &lt;текст&gt;</code> — ответить\n"
        "<code>/search &lt;текст&gt;</code> — поиск\n"
        "<code>/stats</code> — статистика\n"
        "<code>/backup</code> — скачать бэкап БД\n"
        "<code>/clear</code> — очистить БД (с подтверждением)\n\n"
        "💡 Можно просто <b>ответить (Reply)</b> на уведомление о вопросе — "
        "и ответ уйдёт пользователю.\n"
        + (
            "🐞 <b>DEBUG_SHOW_AUTHOR включён:</b> автор виден в /view."
            if config.debug_show_author
            else "🔒 Автор вопроса вам не виден нигде — это сделано намеренно."
        ),
        reply_markup=markup,
    )


@router.message(Command("list"))
async def cmd_list(message: Message, command: CommandObject) -> None:
    page = int(command.args) if command.args and command.args.isdigit() else 0
    text, markup = await _render_list(max(0, page - 1) if page else 0)
    await message.answer(text, reply_markup=markup)


@router.message(Command("view"))
async def cmd_view(message: Message, command: CommandObject) -> None:
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: <code>/view &lt;id&gt;</code>")
        return
    text, markup = await _render_detail(int(command.args.strip()))
    await message.answer(text, reply_markup=markup)


@router.message(Command("reply"))
async def cmd_reply(message: Message, command: CommandObject, bot: Bot) -> None:
    usage = "Использование: <code>/reply &lt;id&gt; &lt;текст&gt;</code>"
    if not command.args:
        await message.answer(usage)
        return
    parts = command.args.split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer(usage)
        return
    ok, msg = await _send_answer(bot, int(parts[0]), parts[1])
    await message.answer(("✅ " if ok else "⚠️ ") + msg)


@router.message(Command("search"))
async def cmd_search(message: Message, command: CommandObject) -> None:
    if not command.args:
        await message.answer("Использование: <code>/search &lt;текст&gt;</code>")
        return
    results = await search_questions(command.args, limit=20)
    if not results:
        await message.answer("🔍 Ничего не найдено.")
        return
    lines = [f"🔍 <b>Результаты поиска:</b> «{html.escape(_clip(command.args, 100))}»\n"]
    for q in results:
        preview = q["question_text"][:80].replace("\n", " ")
        lines.append(f"{_icon(q)} <code>#{q['id']}</code> — {html.escape(preview)}")
    await message.answer("\n".join(lines))


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    await message.answer(_stats_text(await get_stats()))


@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    # Временная папка удаляется сама — копии БД на диске не копятся
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / f"questions_{ts}.db"
        try:
            await make_backup(path)
        except Exception as e:
            logging.exception("Ошибка бэкапа")
            await message.answer(f"⚠️ Не удалось создать бэкап: {html.escape(str(e))}")
            return
        await message.answer_document(
            FSInputFile(path, filename=path.name),
            caption=f"💾 Бэкап БД на {ts}",
        )


# ---------- "Отметить отвеченным" без отправки ответа ----------
@router.callback_query(F.data.startswith("mark_answered:"))
async def cb_mark_answered(call: CallbackQuery) -> None:
    q_id = int(call.data.split(":", 1)[1])
    q = await get_question(q_id)

    if not q:
        await call.answer("Вопрос не найден.", show_alert=True)
        return
    if q.get("answered_at"):
        await call.answer("Этот вопрос уже отвечен.", show_alert=True)
        return

    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📨 Уведомить пользователя",
                    callback_data=f"mark_do:{q_id}:notify",
                ),
                InlineKeyboardButton(
                    text="🔇 Без уведомления",
                    callback_data=f"mark_do:{q_id}:silent",
                ),
            ],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data=f"view:{q_id}")],
        ]
    )
    await _show(
        call,
        f"Вопрос <code>#{q_id}</code>\n\n"
        "Пометить как отвеченный?\n\n"
        "• <b>Уведомить</b> — пользователь получит сообщение:\n"
        "  «Администратор ответил на ваш вопрос в своём блоге».\n"
        "• <b>Без уведомления</b> — просто пометим в БД, "
        "пользователь ничего не увидит.",
        markup,
    )
    await call.answer()


@router.callback_query(F.data.startswith("mark_do:"))
async def cb_mark_do(call: CallbackQuery, bot: Bot) -> None:
    _, q_id_str, mode = call.data.split(":", 2)
    q_id = int(q_id_str)

    q = await get_question(q_id)
    if not q:
        await call.answer("Вопрос не найден.", show_alert=True)
        return
    if q.get("answered_at"):
        await call.answer("Этот вопрос уже отвечен.", show_alert=True)
        return

    recipient = await get_recipient(q_id) if mode == "notify" else None
    if not await claim_question(q_id):
        await call.answer("Этот вопрос уже отвечен.", show_alert=True)
        return

    notified = False
    if mode == "notify" and recipient is not None:
        try:
            await bot.send_message(
                recipient,
                "💬 <b>Ответ на ваш вопрос</b>\n\n"
                "Администратор ответил на ваш вопрос в своём блоге. "
                "Спасибо за обращение!",
            )
            notified = True
        except Exception as e:
            await bot.send_message(
                call.from_user.id,
                "⚠️ Не удалось отправить уведомление пользователю: "
                f"{html.escape(str(e))}\nВопрос всё равно помечен как отвеченный.",
            )

    note = "[ответ в блоге]" if mode == "notify" else "[ответ вне бота, без уведомления]"
    await finalize_question(q_id, note)

    status = "✅ Уведомление отправлено" if notified else "🔇 Без уведомления"
    await _show(
        call,
        f"Вопрос <code>#{q_id}</code> помечен как отвеченный.\n{status}.",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 К списку", callback_data="list:0")]
            ]
        ),
    )
    await call.answer()


# ---------- очистка БД ----------
async def _clear_menu() -> tuple[str, InlineKeyboardMarkup]:
    s = await get_stats()
    text = (
        "🗑 <b>Очистка БД</b>\n\n"
        f"Сейчас: всего <b>{s['total']}</b>, отвечено <b>{s['answered']}</b>, "
        f"ожидают ответа <b>{s['unanswered']}</b>.\n\n"
        "Что удалить?"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🧹 Только отвеченные ({s['answered']})",
                    callback_data="clear_ask:answered",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"💣 Всё ({s['total']})", callback_data="clear_ask:all"
                )
            ],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="clear_cancel")],
        ]
    )
    return text, markup


@router.message(Command("clear"))
async def cmd_clear(message: Message) -> None:
    text, markup = await _clear_menu()
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "clear_menu")
async def cb_clear_menu(call: CallbackQuery) -> None:
    text, markup = await _clear_menu()
    await _show(call, text, markup)
    await call.answer()


@router.callback_query(F.data == "clear_cancel")
async def cb_clear_cancel(call: CallbackQuery) -> None:
    await _show(call, "Очистка отменена.", None)
    await call.answer()


@router.callback_query(F.data.startswith("clear_ask:"))
async def cb_clear_ask(call: CallbackQuery) -> None:
    mode = call.data.split(":", 1)[1]
    if mode not in ("all", "answered"):
        await call.answer()
        return
    s = await get_stats()
    if mode == "all":
        count = s["total"]
        warn = (
            f"Будут удалены <b>все {count}</b> вопросов, включая "
            f"<b>{s['unanswered']} без ответа</b>."
        )
    else:
        count = s["answered"]
        warn = f"Будут удалены <b>{count}</b> отвеченных вопросов. Неотвеченные останутся."
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, удалить", callback_data=f"clear_do:{mode}"
                ),
                InlineKeyboardButton(text="🔙 Отмена", callback_data="clear_cancel"),
            ]
        ]
    )
    await _show(
        call,
        f"⚠️ <b>Подтвердите очистку</b>\n\n{warn}\n"
        "Это <b>необратимо</b>. Если нужна копия — сначала сделайте /backup.",
        markup,
    )
    await call.answer()


@router.callback_query(F.data.startswith("clear_do:"))
async def cb_clear_do(call: CallbackQuery) -> None:
    mode = call.data.split(":", 1)[1]
    if mode not in ("all", "answered"):
        await call.answer()
        return
    try:
        deleted = await clear_questions(only_answered=(mode == "answered"))
    except Exception as e:
        logging.exception("Ошибка очистки БД")
        await _show(call, f"⚠️ Не удалось очистить БД: {html.escape(str(e))}", None)
        await call.answer()
        return
    logging.info("БД очищена администратором (режим=%s, удалено=%s)", mode, deleted)
    await _show(call, f"🗑 Готово. Удалено вопросов: <b>{deleted}</b>.", None)
    await call.answer()


# ---------- ответ через Reply ----------
@router.message(F.reply_to_message, F.text, ~F.text.startswith("/"))
async def auto_reply(message: Message, bot: Bot) -> None:
    src = message.reply_to_message
    if src is None or src.from_user is None or src.from_user.id != bot.id:
        await message.answer("❓ Сделайте Reply на сообщение бота с вопросом.")
        return
    match = _HEADER_RE.match(src.text or "")
    if not match:
        await message.answer(
            "❓ Не могу определить номер вопроса в этом сообщении.\n"
            "Ответьте на уведомление о вопросе или используйте "
            "<code>/reply &lt;id&gt; &lt;текст&gt;</code>."
        )
        return
    ok, msg = await _send_answer(bot, int(match.group(1)), message.text)
    await message.answer(("✅ " if ok else "⚠️ ") + msg)


# ---------- callbacks ----------
@router.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.callback_query(F.data.startswith("list:"))
async def cb_list(call: CallbackQuery) -> None:
    page = int(call.data.split(":", 1)[1])
    text, markup = await _render_list(page)
    await _show(call, text, markup)
    await call.answer()


@router.callback_query(F.data.startswith("view:"))
async def cb_view(call: CallbackQuery) -> None:
    q_id = int(call.data.split(":", 1)[1])
    text, markup = await _render_detail(q_id)
    await _show(call, text, markup)
    await call.answer()


@router.callback_query(F.data == "stats")
async def cb_stats(call: CallbackQuery) -> None:
    await call.bot.send_message(call.from_user.id, _stats_text(await get_stats()))
    await call.answer()
