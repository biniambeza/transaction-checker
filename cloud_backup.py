"""Keeps the database in a private Telegram channel, for hosts that wipe their disk on restart.

Render's free plan forgets every file when the service restarts or is updated. With BACKUP_CHAT_ID
set, the bot:
  * on startup downloads the newest backup (the channel's pinned message) before opening the database
  * every BACKUP_EVERY_SECONDS, if anything changed, replaces that pinned file with a fresh copy
  * makes a last copy when the host shuts it down

The channel holds one message, edited in place. Don't delete or unpin it, and don't pin anything else.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import logging

from telegram import InputFile, InputMediaDocument
from telegram.error import BadRequest, TelegramError

import config
import db

log = logging.getLogger(__name__)

MARKER = "#tc-db-backup"
SQLITE_HEADER = b"SQLite format 3\x00"

_msg_id: int | None = None     # the pinned backup message we keep editing
_last_hash: str | None = None  # what's in it now, so unchanged data isn't uploaded again
_failures = 0


def enabled() -> bool:
    return bool(config.BACKUP_CHAT_ID)


def _chat():
    c = config.BACKUP_CHAT_ID
    return int(c) if c.lstrip("-").isdigit() else c


class RestoreError(RuntimeError):
    """The backup channel can't be read safely: better not to start than to start with an empty database."""


async def restore(bot) -> str:
    """Puts the newest backup in place of the local database. Call before db.init()."""
    global _msg_id, _last_hash
    try:
        chat = await bot.get_chat(_chat())
    except TelegramError as e:
        raise RestoreError(f"Can't open the backup channel {config.BACKUP_CHAT_ID}: {e}. "
                           "Is the bot an admin of that channel, and is BACKUP_CHAT_ID right?") from e
    pinned = chat.pinned_message
    if pinned is None:
        log.info("Backup channel has no backup yet - starting with the local database.")
        return "none"
    if not (pinned.document and MARKER in (pinned.caption or "")):
        raise RestoreError("The pinned message in the backup channel isn't a database backup. "
                           "Unpin it (and pin the latest 📦 backup message) so the bot can find its data.")
    tg_file = await bot.get_file(pinned.document.file_id)
    raw = gzip.decompress(bytes(await tg_file.download_as_bytearray()))
    if not raw.startswith(SQLITE_HEADER):
        raise RestoreError("The backup file in the channel is damaged (not a database).")

    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    for extra in ("-wal", "-shm"):
        config.DB_PATH.with_name(config.DB_PATH.name + extra).unlink(missing_ok=True)
    config.DB_PATH.write_bytes(raw)
    _msg_id = pinned.message_id
    _last_hash = hashlib.sha256(raw).hexdigest()
    log.info("Restored the database from the backup channel (%d KB).", len(raw) // 1024)
    return "restored"


async def backup(bot) -> bool:
    """Uploads the database if it changed since the last upload. Returns True if uploaded."""
    global _msg_id, _last_hash
    raw = await asyncio.to_thread(db.snapshot_bytes)
    digest = hashlib.sha256(raw).hexdigest()
    if digest == _last_hash:
        return False
    packed = gzip.compress(raw, 6)
    when = config.now_utc().astimezone(config.TZ).strftime("%Y-%m-%d %H:%M")
    caption = (f"📦 Database backup · {when} · {len(packed) // 1024 + 1} KB\n"
               f"Don't delete or unpin this message. {MARKER}")

    def doc() -> InputFile:
        return InputFile(io.BytesIO(packed), filename="payments.db.gz")

    if _msg_id is not None:
        try:
            await bot.edit_message_media(chat_id=_chat(), message_id=_msg_id,
                                         media=InputMediaDocument(doc(), caption=caption))
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("Couldn't update the backup message (%s) - posting a new one.", e)
                _msg_id = None
    if _msg_id is None:
        msg = await bot.send_document(_chat(), document=doc(), caption=caption, disable_notification=True)
        await bot.pin_chat_message(_chat(), msg.message_id, disable_notification=True)
        _msg_id = msg.message_id
    _last_hash = digest
    return True


async def run(bot) -> None:
    """Background task: back up every few minutes when something changed."""
    global _failures
    while True:
        await asyncio.sleep(config.BACKUP_EVERY_SECONDS)
        try:
            if await backup(bot):
                log.debug("Database backed up to Telegram.")
            _failures = 0
        except Exception as e:  # noqa: BLE001 - keep trying; tell the admin if it keeps failing
            _failures += 1
            log.warning("Database backup failed (%d in a row): %s", _failures, e)
            if _failures == 3:
                for admin in config.OWNER_IDS:
                    try:
                        await bot.send_message(admin, f"⚠️ Database backup to the Telegram channel is failing: {e}\n"
                                                      "Recent changes could be lost if the server restarts.")
                    except TelegramError:
                        pass
