import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from handlers.commands import bot_command_start_private


class StartCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_replies_when_public_url_is_not_configured(self):
        user = SimpleNamespace(id=123, username='viewer', first_name='Viewer', language_code='ru')
        message = SimpleNamespace(from_user=user)
        sender = SimpleNamespace(send_message=AsyncMock())
        with (
            patch('handlers.commands.client.register_user', new=AsyncMock(return_value=True)),
            patch('handlers.commands.client.get_runtime_config', return_value=None),
            patch('handlers.commands.os.getenv', return_value=None),
            patch('handlers.commands.MessageSender', return_value=sender),
        ):
            await bot_command_start_private(message, bot=object())
        sender.send_message.assert_awaited_once()
        self.assertEqual(sender.send_message.await_args.kwargs['chat_id'], 123)
