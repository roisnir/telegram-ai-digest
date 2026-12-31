"""The one way anything is sent on Telegram: through the bot.

The user session only reads the source channels; it never sends.
"""
import logging

from telethon import TelegramClient
from telethon.sessions import StringSession


def _coerce_chat_id(raw: str) -> int | str:
    """Coerce a configured chat id to what Telethon expects.

    A bare (optionally negative) number is passed as an int; anything else,
    such as '@username', is passed through as a string for Telethon to resolve.
    """
    raw = (raw or "").strip()
    return int(raw) if raw.lstrip('-').isdigit() else raw


class BotSender:
    """Sends through the bot. Logs in on the first send; ``close()`` when done."""

    def __init__(self, api_id: int, api_hash: str, bot_token: str):
        self._api_id = api_id
        self._api_hash = api_hash
        self._bot_token = bot_token
        self._client: TelegramClient | None = None

    async def send(self, target: str, text: str, parse_mode: str | None = None) -> None:
        if self._client is None:
            client = TelegramClient(StringSession(), self._api_id, self._api_hash)
            await client.start(bot_token=self._bot_token)
            self._client = client
        await self._client.send_message(_coerce_chat_id(target), text, parse_mode=parse_mode)

    async def close(self) -> None:
        if self._client is None:
            return
        client, self._client = self._client, None
        try:
            await client.disconnect()
        except Exception as e:
            logging.warning(f"Failed to disconnect the bot client: {e}")


class InMemorySender:
    """BotSender's stand-in for tests. The first ``fail`` sends raise."""

    def __init__(self, fail: int = 0):
        self.fail = fail
        self.sent: list[tuple[str, str, str | None]] = []

    async def send(self, target: str, text: str, parse_mode: str | None = None) -> None:
        if self.fail:
            self.fail -= 1
            raise RuntimeError("send failed")
        self.sent.append((target, text, parse_mode))

    async def close(self) -> None:
        pass
