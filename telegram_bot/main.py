import asyncio
import logging
import os
import sys
import time
from threading import Thread

import client
from aiogram import Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from api_server import start_api_server
from handlers import callbacks, commands, inline, member
from middlewares import (
    LoggingMiddleware,
    UserSyncMiddleware,
)
from services.bot_instance import BotInstance
from services.telegram_health import TelegramPollingIncidentHandler
from services.widget_queries import WidgetQueryMiddleware


class RemoteLogHandler(logging.Handler):
    """
    Перехватывает логи бота и отправляет их в базу данных Django через API.
    """

    def emit(self, record):
        try:
            if getattr(record, '_telegram_incident_handled', False):
                return

            # Игнорируем логи от самого aiohttp, чтобы не получить бесконечный цикл при ошибках сети
            if record.name.startswith('aiohttp'):
                return

            # Формируем сообщение
            msg = self.format(record)

            # Пытаемся отправить задачу в текущий event loop
            try:
                loop = asyncio.get_running_loop()
                if loop.is_running():
                    loop.create_task(
                        client.send_log_entry(
                            level=record.levelname, module=record.name, message=msg
                        )
                    )
            except RuntimeError:
                # Если loop не запущен (например, при старте или shutdown), пишем в stderr
                pass

        except Exception:
            self.handleError(record)


root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)

# Консольный хендлер
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))
root_logger.addHandler(console_handler)

# Удаленный хендлер (только для важных ошибок)
remote_handler = RemoteLogHandler()
remote_handler.setLevel(logging.WARNING)
remote_handler.setFormatter(logging.Formatter('%(message)s'))
root_logger.addHandler(remote_handler)

# aiogram already retries polling failures. This handler turns a noisy burst
# into one outage report, periodic summaries, and a recovery notification.
logging.getLogger('aiogram.dispatcher').addHandler(TelegramPollingIncidentHandler())


def register_router() -> Router:
    """
    Registers all the bot's handlers for different types of messages and events.
    """
    router = Router()

    # --- Middlewares ---
    router.message.middleware(UserSyncMiddleware())
    router.callback_query.middleware(UserSyncMiddleware())
    router.inline_query.middleware(UserSyncMiddleware())

    # --- Member Status Updates (Block/Unblock) ---
    router.include_router(member.router)

    # --- Inline Mode ---
    router.include_router(inline.router)

    # --- Commands ---
    router.message.register(
        commands.bot_command_start_private, CommandStart(), F.chat.type == ChatType.PRIVATE
    )
    router.message.register(
        commands.bot_command_start_group,
        CommandStart(),
        F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}),
    )

    # --- Content Search & View ---
    router.message.register(commands.handle_privacy_command, Command('privacy'))
    router.message.register(commands.handle_backup_command, Command('backup'))
    router.message.register(commands.handle_explicit_search, F.text.startswith('/search'))
    router.message.register(commands.handle_stats_command, F.text.startswith('/stats'))
    router.message.register(commands.handle_imdb_lookup, F.text.regexp(r'(?i)^imdb:\s*\d+$'))
    router.message.register(commands.handle_widget_command, F.text.regexp(r'^/widget_\d+$'))
    router.message.register(commands.handle_show_command, F.text.regexp(r'^/show_\d+$'))
    router.message.register(commands.handle_ratings_command, F.text.regexp(r'^/ratings_\d+$'))
    router.message.register(commands.handle_history_command, F.text.regexp(r'^/history_\d+$'))
    router.message.register(
        commands.handle_history_action_command, F.text.regexp(r'^/(claim|unclaim)_\d+_\d+$')
    )
    router.message.register(commands.handle_search_text, F.chat.type == ChatType.PRIVATE, F.text)

    # --- Callbacks ---
    router.callback_query.register(callbacks.role_switch_handler, F.data.startswith('setrole_'))
    # Keep the self-unclaim handler from catching unclaim_group_<view>_<group>.
    router.callback_query.register(
        callbacks.unclaim_group_handler, F.data.startswith('unclaim_group_')
    )
    router.callback_query.register(
        callbacks.cancel_claim_handler, F.data.regexp(r'^unclaim_\d+$')
    )
    router.callback_query.register(
        callbacks.toggle_check_handler, F.data.startswith('toggle_check_')
    )
    router.callback_query.register(
        callbacks.claim_toggle_handler, F.data.startswith('claim_toggle_')
    )
    router.callback_query.register(callbacks.claim_group_handler, F.data.startswith('claim_group_'))
    router.callback_query.register(callbacks.claim_self_handler, F.data.startswith('claim_self_'))
    router.callback_query.register(callbacks.delete_msg_handler, F.data == 'delete_msg')

    # Рейтинг (Шоу)
    router.callback_query.register(
        callbacks.rate_show_start_handler, F.data.startswith('rate_start_')
    )
    router.callback_query.register(
        callbacks.rate_show_back_handler, F.data.startswith('rate_back_')
    )
    router.callback_query.register(
        callbacks.rate_mode_show_handler, F.data.startswith('rate_mode_show_')
    )
    router.callback_query.register(callbacks.rate_show_set_handler, F.data.startswith('rate_set_'))

    # Рейтинг (Навигация эпизодов)
    router.callback_query.register(
        callbacks.rate_mode_ep_handler, F.data.startswith('rate_mode_ep_')
    )
    router.callback_query.register(
        callbacks.rate_select_season_handler, F.data.startswith('rate_sel_seas_')
    )

    # Рейтинг (Выставление оценки эпизоду)
    router.callback_query.register(
        callbacks.rate_episode_start_handler, F.data.startswith('rate_ep_start_')
    )
    router.callback_query.register(
        callbacks.rate_episode_set_handler, F.data.startswith('rate_ep_set_')
    )

    # Приватность оценок
    router.callback_query.register(callbacks.privacy_choice_handler, F.data.startswith('set_priv_'))

    # Просмотр списка оценок
    router.callback_query.register(
        callbacks.show_ratings_list_handler, F.data.startswith('show_ratings_')
    )

    return router


async def main():
    """
    Initializes the handlers and starts the bot.
    """
    # Initialize Bot Instance
    bot = BotInstance().main_bot
    await client.load_runtime_config()

    # Register handlers
    dispatcher = Dispatcher()
    widgets_enabled = str(client.get_runtime_config('TELEGRAM_WIDGETS_ENABLED', '')).lower() in (
        '1',
        'true',
        'yes',
    )
    if widgets_enabled:
        dispatcher.update.outer_middleware(WidgetQueryMiddleware())
    dispatcher.update.outer_middleware(LoggingMiddleware())
    router = register_router()
    dispatcher.include_router(router)

    logging.info('Starting Telegram Bot...')

    # Запускаем API сервер и поллинг параллельно
    await start_api_server(bot)

    # Явно указываем типы обновлений, чтобы получать события редактирования,
    # даже если для них нет логических хендлеров (необходимо для Middleware логирования).
    allowed_updates = [
        'message',
        'edited_message',
        'channel_post',
        'edited_channel_post',
        'callback_query',
        'my_chat_member',
        'chat_member',
        'inline_query',
    ]
    if widgets_enabled:
        allowed_updates.append('widget_query')

    await dispatcher.start_polling(bot, allowed_updates=allowed_updates)


def start_reloader():
    def watch_files():
        watch_dir = '/app'
        mtimes = {}
        for root, _, files in os.walk(watch_dir):
            for file in files:
                if file.endswith('.py'):
                    path = os.path.join(root, file)
                    try:
                        mtimes[path] = os.path.getmtime(path)
                    except OSError:
                        pass
        while True:
            time.sleep(1)
            changed = False
            for root, _, files in os.walk(watch_dir):
                for file in files:
                    if file.endswith('.py'):
                        path = os.path.join(root, file)
                        try:
                            mtime = os.path.getmtime(path)
                            if path not in mtimes:
                                mtimes[path] = mtime
                                changed = True
                            elif mtimes[path] != mtime:
                                mtimes[path] = mtime
                                changed = True
                        except OSError:
                            pass
            if changed:
                os.execv(sys.executable, [sys.executable] + sys.argv)

    Thread(target=watch_files, daemon=True).start()


if __name__ == '__main__':
    if os.getenv('ENVIRONMENT') == 'DEV':
        start_reloader()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
