"""Starts the Telegram bot (long polling) and the dashboard web server together."""
import asyncio
import logging
import os
import signal

from telegram import Update

import cloud_backup
import config
import db
from bot import build_application, setup_bot, setup_owner_chat
import tunnel
from web import start_web

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")


async def refresh_owner_menus(app) -> None:
    """Re-point every business owner's chat menu button at the current dashboard URL.

    The trycloudflare URL changes on every restart, so per-chat menu buttons set
    earlier would otherwise keep pointing at a dead tunnel. setup_bot already covers
    config.OWNER_IDS; this covers business owners stored in the db.
    """
    try:
        rows = db._query("SELECT DISTINCT tg_id FROM business_owners")
    except Exception as e:
        log.warning("Could not load business owners to refresh menus: %s", e)
        return
    ids = [r["tg_id"] for r in rows if r.get("tg_id") and r["tg_id"] not in config.OWNER_IDS]
    for tg_id in ids:
        try:
            await setup_owner_chat(app.bot, tg_id)
        except Exception as e:
            log.info("Menu refresh for owner %s failed: %s", tg_id, e)
        await asyncio.sleep(0.1)  # 2 API calls each; stay well under Telegram's ~30 req/s
    if ids:
        log.info("Refreshed dashboard menu for %d business owner(s).", len(ids))


async def restore_database(app) -> None:
    """On hosts with a temporary disk (Render free), bring the database back from the backup channel."""
    for attempt in range(1, 6):
        try:
            await cloud_backup.restore(app.bot)
            return
        except cloud_backup.RestoreError:
            raise
        except Exception as e:  # network trouble: try again rather than start with an empty database
            if attempt == 5:
                raise cloud_backup.RestoreError(f"Could not download the database backup: {e}") from e
            log.warning("Downloading the database backup failed (attempt %d/5: %s). Retrying...", attempt, e)
            await asyncio.sleep(5)


async def keep_awake() -> None:
    """Render's free plan puts a service to sleep after 15 minutes without web visits, and Telegram
    messages don't wake it. Visiting our own public address every 10 minutes keeps the bot running.
    (It can't wake a sleeping server - an outside pinger like UptimeRobot is still the safest.)"""
    import aiohttp
    url = config.WEBAPP_URL.rstrip("/") + "/"
    while True:
        await asyncio.sleep(config.KEEP_AWAKE_SECONDS)
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    log.debug("Keep-awake visit: HTTP %s", r.status)
        except Exception as e:  # noqa: BLE001 - try again next time
            log.info("Keep-awake visit failed: %s", e)


async def recheck_loop(bot, first_delay: float = 60) -> None:
    """Every RECHECK_MINUTES, asks the bank / cheki again about payments still WAITING because they got no
    clear answer (bank site down, cheki busy). Small rounds, one payment at a time: gentle on cheki's
    rate limit and on Render's tiny CPU."""
    from bot import recheck_waiting
    await asyncio.sleep(first_delay)       # let the bot settle (and a restored database load) first
    while True:
        try:
            await recheck_waiting(bot)
        except Exception:  # noqa: BLE001 - try again next round
            log.exception("Automatic re-check round failed")
        await asyncio.sleep(config.RECHECK_MINUTES * 60)


async def main() -> None:
    tunnel_proc = None
    runner = None
    backup_task = None
    app = build_application()

    # Retry initializing bot connection in case of network hiccups
    for attempt in range(1, 6):
        try:
            await app.initialize()
            break
        except Exception as e:
            if attempt == 5:
                raise
            log.warning("Connecting to Telegram timed out (attempt %d/5: %s). Retrying in 4s...", attempt, e)
            await asyncio.sleep(4)

    if cloud_backup.enabled():
        await restore_database(app)
    elif config.ON_RENDER:
        log.warning("BACKUP_CHAT_ID is not set: on Render's free plan the database is LOST on every restart. "
                    "See DEPLOY_RENDER.md.")
    db.init()

    # Render (and Linux in general) stops the bot with SIGTERM: shut down cleanly so the last backup is made.
    stop = asyncio.Event()
    if os.name != "nt":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)

    try:
        runner = await start_web(app.bot)
        if not config.WEBAPP_URL:
            tunnel_proc, t_url = await tunnel.start_tunnel(config.WEB_PORT)
            if t_url:
                config.WEBAPP_URL = t_url
                log.info("Dashboard URL: %s", config.WEBAPP_URL)

        # Retry bot setup commands
        setup_ok = False
        for attempt in range(1, 5):
            try:
                await setup_bot(app)
                setup_ok = True
                break
            except Exception as e:
                if attempt == 4:
                    log.warning("Setup bot menu commands skipped: %s", e)
                    break
                await asyncio.sleep(3)

        await app.start()
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        # Refresh owners' menu buttons in the background (keep a reference so it isn't GC'd).
        menu_task = asyncio.create_task(refresh_owner_menus(app)) if setup_ok else None
        if cloud_backup.enabled():
            backup_task = asyncio.create_task(cloud_backup.run(app.bot))
        awake_task = (asyncio.create_task(keep_awake())
                      if config.ON_RENDER and config.WEBAPP_URL and config.KEEP_AWAKE_SECONDS > 0 else None)
        recheck_task = (asyncio.create_task(recheck_loop(app.bot))
                        if config.BANK_CHECK and config.RECHECK_MINUTES > 0 else None)
        me = await app.bot.get_me()
        log.info("Bot @%s is running. Owners: %s. Press Ctrl+C to stop.", me.username, sorted(config.OWNER_IDS))
        try:
            await stop.wait()
            log.info("Stop signal received - shutting down.")
        finally:
            if menu_task and not menu_task.done():
                menu_task.cancel()
            if awake_task:
                awake_task.cancel()
            if recheck_task:
                recheck_task.cancel()
            await app.updater.stop()
            await app.stop()
    finally:
        if backup_task:
            backup_task.cancel()
        if cloud_backup.enabled() and db._conn is not None:
            try:
                if await cloud_backup.backup(app.bot):
                    log.info("Final database backup saved to Telegram.")
            except Exception as e:  # noqa: BLE001
                log.warning("Final database backup failed: %s", e)
        await app.shutdown()
        if runner:
            await runner.cleanup()
        if tunnel_proc:
            await tunnel.close_tunnel(tunnel_proc)
        import receipt_browser
        if receipt_browser.AVAILABLE:
            await receipt_browser.close()


if __name__ == "__main__":
    from telegram.error import InvalidToken, NetworkError

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except cloud_backup.RestoreError as e:
        raise SystemExit(f"Not starting, to protect your data: {e}")
    except InvalidToken:
        raise SystemExit("Telegram rejected BOT_TOKEN. Copy the token again from @BotFather into .env.")
    except NetworkError as e:
        raise SystemExit(f"Can't reach Telegram ({e}). Check your internet connection.")
    except OSError as e:
        if getattr(e, "winerror", None) == 10048 or e.errno in (98, 10048):
            raise SystemExit(f"Port {config.WEB_PORT} is in use — is the bot already running in another window? "
                             "Close it, or change WEB_PORT in .env.")
        raise
