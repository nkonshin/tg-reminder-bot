import json

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import GetUpdates

from src.main import telegram_loads


def test_new_rich_block_does_not_block_polling():
    message = dict(message_id=1, date=100, chat=dict(id=100, type="private"), text="first")
    rich = dict(blocks=[{"type": "buttons"}])
    updates = [dict(update_id=1, business_message=dict(message, rich_message=rich)),
               dict(update_id=2, message=dict(message, text="next"))]
    session = AiohttpSession(json_loads=telegram_loads)
    response = session.check_response(bot=Bot("123:fake"), method=GetUpdates(),
                                      status_code=200, content=json.dumps(dict(ok=True, result=updates)))
    first, second = response.result
    assert first.business_message.text == "first"
    assert second.message.text == "next"
