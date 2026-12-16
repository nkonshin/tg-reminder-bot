import logging
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)

from src.health import report

router = Router(name="health")
log = logging.getLogger(__name__)
PERIODS = {1: "24 часа", 7: "7 дней", 30: "30 дней"}


def allowed(uid, cfg):
    return uid in (cfg.admin_user_id, cfg.her_user_id)


async def add_menu_entry(bot, uid):
    # Opt in per chat after the first command, never on deployment.
    scope = BotCommandScopeChat(chat_id=uid)
    commands = await bot.get_my_commands(scope=scope)
    if not commands:
        commands = await bot.get_my_commands()
    if not any(c.command == "errors" for c in commands):
        commands = [*commands, BotCommand(command="errors", description="🩺 Состояние бота")]
        await bot.set_my_commands(commands, scope=scope)


async def screen(uid, days, deps, monitor, health):
    buttons = [InlineKeyboardButton(text=("✓ " if d == days else "") + label,
                                    callback_data=f"health:{d}") for d, label in PERIODS.items()]
    refresh = InlineKeyboardButton(text="🔄 Обновить", callback_data=f"health:{days}")
    markup = InlineKeyboardMarkup(inline_keyboard=[buttons, [refresh]])
    try:
        now = int(time.time())
        await health.flush(now)
        owners = await monitor.store.list_owners()
        text = await report(health, owners, uid, days, now,
                            uid == deps.cfg.her_user_id and deps.cal_outage)
    except Exception:
        log.exception("Health report unavailable")
        text = "🔴 Не удалось проверить журнал. Попробуй обновить отчёт позже."
    return text, markup


@router.message(Command("errors"), F.chat.type == "private")
async def errors(msg: Message, deps, monitor, health):
    uid = msg.from_user.id
    if not allowed(uid, deps.cfg):
        return
    text, markup = await screen(uid, 1, deps, monitor, health)
    await msg.answer(text, reply_markup=markup)
    try:
        await add_menu_entry(deps.bot, uid)
    except Exception:
        log.warning("Could not register the health command", exc_info=True)


@router.callback_query(F.data.startswith("health:"))
async def refresh(cb: CallbackQuery, deps, monitor, health):
    uid = cb.from_user.id
    message = cb.message
    await cb.answer()
    if (not allowed(uid, deps.cfg) or not isinstance(message, Message)
            or message.chat.type != "private" or message.chat.id != uid):
        return
    if cb.data not in {f"health:{d}" for d in PERIODS}:
        return
    days = int(cb.data.split(":")[1])
    text, markup = await screen(uid, days, deps, monitor, health)
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message:
            raise
