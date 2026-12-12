"""Retry-list handling of the chat download task."""

import asyncio
from types import SimpleNamespace

from module import download_entry


async def _empty_history(*_args, **_kwargs):
    for message in ():
        yield message


def test_retry_list_is_requested_in_chunks_telegram_can_answer(monkeypatch):
    requests = []
    added = []

    class Client:
        async def get_messages(self, chat_id, message_ids):
            requests.append(len(message_ids))
            return [SimpleNamespace(id=value) for value in message_ids[:200]]

    async def add_download_task(message, _node):
        added.append(message.id)

    monkeypatch.setattr(download_entry, "get_chat_history_v2", _empty_history)
    monkeypatch.setattr(download_entry, "add_download_task", add_download_task)
    retry_ids = list(range(1, 252))
    config = SimpleNamespace(ids_to_retry=retry_ids, last_read_message_id=0)
    node = SimpleNamespace(chat_id=-1001, limit=0, end_offset_id=0, total_task=0)

    asyncio.run(download_entry.download_chat_task(Client(), config, node))

    assert requests == [200, 51]
    assert added == retry_ids
