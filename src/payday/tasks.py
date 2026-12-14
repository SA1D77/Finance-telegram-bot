"""Morning summaries only for the owner who explicitly enabled them in /payday."""
import asyncio
import logging

from sqlalchemy import or_, update

from celery_app import celery
from config import OWNER_ID, TELEGRAM
from middleware import service as storage
from timeutils import local_now
from user.models import User
from .service import profile, render

logger = logging.getLogger(__name__)


@celery.task(ignore_result=True)
def morning():
    asyncio.run(send_digest())


async def send_digest(bot=None, now=None) -> bool:
    import database
    from aiogram import Bot

    now = now or local_now()
    own_bot = bot is None
    try:
        if not OWNER_ID or now.hour != 9:
            return False
        owner = await profile(OWNER_ID)
        today = now.date()
        if not owner or not owner.payday or not owner.payday_digest or owner.payday_sent_on == today:
            return False
        text = await render(owner, now)
        bot = bot or Bot(token=TELEGRAM)
        # Concurrent workers and beat restarts must not duplicate a message.
        claim = (update(User).where(User.id == OWNER_ID, User.payday_digest.is_(True),
                                    or_(User.payday_sent_on.is_(None), User.payday_sent_on < today))
                 .values(payday_sent_on=today).returning(User.id))
        if await storage._execute_scalar(claim) is None:
            return False
        try:
            await bot.send_message(chat_id=OWNER_ID, text=text, parse_mode='HTML')
        except Exception as error:
            logger.warning('Morning delivery failed: %s', type(error).__name__)
            await storage._execute_insert_update_delete_command(
                update(User).where(User.id == OWNER_ID, User.payday_sent_on == today).values(payday_sent_on=None))
            return False
        return True
    finally:
        if own_bot:
            if bot is not None:
                await bot.session.close()
            await database.engine.dispose()
