import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from config import load_config
from db import init_db
from handlers_admin import router as admin_router
from handlers_user import router as user_router


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    config = load_config()
    await init_db(config.secret, debug=config.debug_show_author)
    if config.debug_show_author:
        logging.warning(
            "DEBUG_SHOW_AUTHOR=1: автор вопросов СОХРАНЯЕТСЯ и виден админу. "
            "Не используйте в проде!"
        )

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    # Админский роутер первым: у него фильтр IsAdmin, обычные юзеры
    # туда не попадут, но его Reply-обработчик должен срабатывать раньше.
    dp.include_router(admin_router)
    dp.include_router(user_router)

    @dp.errors()
    async def on_error(event) -> bool:
        # Не логируем содержимое апдейта — там могут быть данные пользователей
        logging.error("Ошибка в обработчике: %r", event.exception, exc_info=event.exception)
        return True

    logging.info("Бот запущен")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен")
