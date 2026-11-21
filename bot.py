"""Telegram bot: waiters submit receipts, owners get alerts, summaries, PDF reports and the dashboard."""
import asyncio
import html
import logging
import re
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone

from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup,
                      MenuButtonCommands, MenuButtonWebApp, Update, WebAppInfo)
from telegram.error import TelegramError
from telegram.ext import (AIORateLimiter, Application, ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)
from telegram.request import HTTPXRequest

import banks
import config
import db
import parsing
import pdf_report
import reports
import verify

log = logging.getLogger(__name__)
H = html.escape

WAITER_HELP = (
    "🛒 <b>Waiter guide</b>\n\n"
    "📸 Take a photo of the customer's payment screen (CBE, telebirr, any bank) and send it here.\n"
    "You can also forward the bank SMS, or type the code and amount, e.g. <code>FT263113HT19 450</code>.\n\n"
    "The bot checks the receipt with the bank and sends it to your business owner.\n\n"
    "• /today – your entries today\n"
    "• /undo – delete your last entry (within 10 minutes)"
)

OWNER_HELP = (
    "🏢 <b>Business owner guide</b>\n\n"
    "Every receipt photo your waiters send comes to you here, with the bank check result.\n\n"
    "<b>Waiters</b>\n"
    "• <code>/addwaiter 123456789 Meron</code> – register a waiter by Telegram ID\n"
    "• /waiters – list your waiters\n"
    "• <code>/removewaiter 123456789</code> – remove a waiter\n"
    "<i>A waiter gets their Telegram ID by sending /start to this bot.</i>\n\n"
    "<b>Your payment accounts</b> – money only counts if it reached one of these; "
    "receipts paid to any other account are rejected as fraud\n"
    "• <code>/setcbe 1000123456076</code>\n"
    "• <code>/settelebirr 0911223344</code>\n"
    "• <code>/setnames Abebe Kebede</code> – account holder name on receipts\n\n"
    "<b>Reports</b>\n"
    "• /summary · /pdf · /export · /mybusiness\n"
    "• /report – open the dashboard"
)

ADMIN_HELP = (
    "👑 <b>Admin guide</b>\n\n"
    "• <code>/addowner 123456789 Abebe Cafe</code> – register a business owner and their store\n"
    "• /owners – list all stores and owners\n"
    "• <code>/removeowner 123456789</code> – remove an owner and close their store\n"
    "• /report – open the dashboard (all stores)\n\n"
    "<i>The owner gets their Telegram ID by sending /start to this bot.</i>"
)

UNDO_WINDOW = timedelta(minutes=10)

CHECK_ICONS = {"ok": "✅", "mismatch": "🔴", "not_found": "🔴", "error": "⚠️", "unsupported": "ℹ️"}


# ------------------------------------------------------------------ roles
# Three roles: the admin (OWNER_IDS in .env), a business owner (owns one store),
# and a waiter (works at one store, sends receipt photos that go to the owner).
def is_superadmin(uid: int) -> bool:
    return db.is_superadmin(uid)


def is_any_owner(uid: int) -> bool:
    return db.get_owner_business(uid) is not None


def can_use_business(uid: int, business_id: int) -> bool:
    if is_superadmin(uid):
        return True
    return db.is_business_owner_strict(business_id, uid) or db.is_waiter_active_in_business(business_id, uid)


def get_active_business(uid: int) -> dict | None:
    """The store this person works in: the one they own, else the one they wait at."""
    return db.get_owner_business(uid) or db.get_waiter_business(uid)


def can_submit(uid: int) -> bool:
    return get_active_business(uid) is not None


def not_registered_text(uid: int) -> str:
    return (f"🔒 <b>You are not registered yet.</b>\n\n"
            f"Your Telegram ID is: <code>{uid}</code>\n\n"
            f"Send this number to your business owner so they can add you as a waiter.")


def parse_target(args: list[str]) -> tuple[int | None, list[str]]:
    """Telegram ID from the first argument (a number, or the @username of someone who has used the bot)."""
    if not args:
        return None, []
    first = args[0].strip()
    if first.isdigit():
        return int(first), args[1:]
    if first.startswith("@"):
        found = db.get_user_by_username(first)
        if found:
            return found["tg_id"], args[1:]
    return None, args


def dashboard_markup() -> InlineKeyboardMarkup | None:
    if not config.WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📱 Open Dashboard", web_app=WebAppInfo(url=config.WEBAPP_URL + "/"))]]
    )


async def notify_business_owners(bot, business_id: int, text: str, markup=None, photo_path=None) -> None:
    """Delivers alerts specifically to the owners of the business."""
    owners = db.get_business_owners(business_id)
    owner_ids = {o["tg_id"] for o in owners}
    if not owner_ids:
        owner_ids = set(config.OWNER_IDS)

    photo_file = (config.PHOTOS_DIR / photo_path) if photo_path else None
    # The local copy can be gone after a restart on a host with a temporary disk (Render free):
    # Telegram still has the photo, so send it by its file id instead.
    file_id = db.photo_file_id(photo_path) if photo_file and not photo_file.is_file() else None

    for oid in owner_ids:
        try:
            if file_id:
                short = len(text) <= 1024
                await bot.send_photo(oid, photo=file_id, caption=text if short else text[:1000] + "…",
                                     parse_mode="HTML", reply_markup=markup if short else None)
                if len(text) > 1024:
                    await bot.send_message(oid, text, parse_mode="HTML", reply_markup=markup)
            elif photo_file and photo_file.is_file():
                if len(text) <= 1024:
                    with open(photo_file, "rb") as pf:
                        await bot.send_photo(oid, photo=pf, caption=text, parse_mode="HTML", reply_markup=markup)
                else:
                    with open(photo_file, "rb") as pf:
                        await bot.send_photo(oid, photo=pf, caption=text[:1000] + "…", parse_mode="HTML")
                    await bot.send_message(oid, text, parse_mode="HTML", reply_markup=markup)
            else:
                await bot.send_message(oid, text, parse_mode="HTML", reply_markup=markup)
        except TelegramError as e:
            log.warning("Could not message owner %s for business %s: %s", oid, business_id, e)


def parse_period_arg(args: list[str]) -> tuple[str, str] | tuple[None, None]:
    """Parses [today | yesterday | YYYY-MM-DD | YYYY-MM | YYYY]. Returns (period_type, value)."""
    if not args:
        return "day", config.business_day()
    a = args[0].strip().lower()
    if a in ("today", "day"):
        return "day", config.business_day()
    if a == "yesterday":
        val = (date.fromisoformat(config.business_day()) - timedelta(days=1)).isoformat()
        return "day", val
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a):
        return "day", a
    if re.fullmatch(r"\d{4}-\d{2}", a):
        return "month", a
    if re.fullmatch(r"\d{4}", a):
        return "year", a
    return None, None


async def check_duplicate(bot, pid: int, ref: str | None, who: str, business_id: int, url: str | None = None) -> str:
    """Flags entry if tx_ref or QR link was submitted before. Detects cross-store duplicate attempts."""
    dup, same_biz = (None, True)
    what = ""
    if ref:
        dup, same_biz = db.find_duplicate(ref, pid, business_id)
        what = f"code <code>{H(ref)}</code>"
    if not dup and url:
        dup, same_biz = db.find_duplicate_url(url, pid, business_id)
        what = "this receipt (same QR code)"

    if not dup:
        return ""

    db.update_payment(pid, duplicate_of=dup["id"])

    if same_biz:
        warning = (f"⚠️ <b>DUPLICATE</b>: {what} was already sent as #{dup['id']} "
                   f"by {H(dup['waiter_name'])} ({config.local_datetime(dup['created_at'])}).")
    else:
        warning = (f"🚨 <b>CROSS-STORE FRAUD ALERT</b>: {what} was already redeemed at "
                   f"<b>{H(dup.get('business_name') or 'another business')}</b> (#{dup['id']} on {dup['day']})!")

    await notify_business_owners(bot, business_id, f"🚨 {warning}\nNew entry #{pid} from {H(who)}.")
    return warning


FRAUD_FLAG = banks.FRAUD_FLAG


def fraud_alert_text(pid: int, who: str, amount: float | None, receiver: str, biz: dict,
                     details: list[str] | None = None) -> str:
    amount_s = config.money(amount, biz.get("currency")) if amount is not None else "❓ not read"
    return (
        f"🚨 <b>FRAUD ALERT — PAYMENT #{pid} NOT REGISTERED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Waiter: <b>{H(who)}</b>\n"
        f"💰 Amount: <b>{amount_s}</b>\n"
        f"📥 Paid to: <b>{H(receiver)}</b>\n"
        f"❌ This money did <b>not</b> go to your saved account, so it is <b>not</b> added to your total.\n"
        + "".join(f"• {H(d)}\n" for d in (details or []) if d)
        + "<i>If this is a mistake (for example a misread photo), open the dashboard and tap Verify.</i>"
    )


async def alert_flags(bot, pid: int, flags: list[str], who: str, business_id: int) -> None:
    if flags:
        await notify_business_owners(bot, business_id, f"🚩 <b>Check entry #{pid}</b> from {H(who)}:\n" +
                                     "\n".join(f"• {H(f)}" for f in flags))


def _receiver(p: dict) -> str | None:
    if not (p.get("receiver") or p.get("receiver_account")):
        return None
    return banks.receiver_label(banks.Receipt(receiver=p.get("receiver"), receiver_account=p.get("receiver_account")))


def entry_text(p: dict, extra: list[str], checking: bool, title: str = "Saved") -> str:
    biz_name = p.get("business_name") or ""
    biz_header = f" [{H(biz_name)}]" if biz_name else ""
    curr = p.get("business_currency") or config.CURRENCY

    lines = [
        f"🧾 <b>{title} #{p['id']}</b>{biz_header}" + (f" · {H(p['bank'])}" if p.get("bank") else ""),
        f"Code: <code>{H(p['tx_ref'])}</code>" if p["tx_ref"] else "Code: ❓ not found",
        f"Amount: <b>{config.money(p['amount'], curr)}</b>" if p["amount"] is not None else "Amount: ❓ not found"
    ]
    if p.get("payer"):
        lines.append(f"From: <b>{H(p['payer'])}</b>")
    if _receiver(p):
        lines.append(f"To: {H(_receiver(p))}")
    lines += [f"🚩 {H(f)}" for f in (p.get("flags") or "").split("; ") if f]
    lines += [x for x in extra if x]
    if p.get("bank_check_msg"):
        lines.append(f"{CHECK_ICONS.get(p['bank_check'], 'ℹ️')} {H(p['bank_check_msg'])}")
    elif checking:
        lines.append("🏦 <i>Checking with the bank…</i>")
    if p["status"] == "verified":
        lines.append("✅ <b>Verified Real</b>")
    elif p["status"] == "rejected":
        lines.append("❌ <b>REJECTED / INVALID</b>")
    if (p["tx_ref"] is None or p["amount"] is None) and not checking and p.get("bank_check") != "ok":
        lines.append("\n↩️ <i>Reply to this message with the missing amount and/or code.</i>")
    return "\n".join(lines)


def batch_text(pids: list[int], extras: dict, checking: bool, footer: list[str]) -> str:
    if len(pids) == 1 and not footer:
        return entry_text(db.get_payment(pids[0]), extras.get(pids[0], []), checking)
    lines = []
    for pid in pids:
        p = db.get_payment(pid)
        curr = p.get("business_currency") or config.CURRENCY
        line = f"🧾 #{pid} <code>{H(p['tx_ref'])}</code> · " + (
            config.money(p["amount"], curr) if p["amount"] is not None else "❓ amount")
        if p.get("bank_check_msg"):
            line += f"\n   {CHECK_ICONS.get(p['bank_check'], 'ℹ️')} {H(p['bank_check_msg'])}"
        elif checking:
            line += "  🏦…"
        line += "".join(f"\n   🚩 {H(f)}" for f in (p.get("flags") or "").split("; ") if f)
        line += "".join(f"\n   {x}" for x in extras.get(pid, []) if x)
        lines.append(line)
    return "\n".join(lines + footer)


def owner_payment_text(p: dict) -> str:
    m = lambda val: config.money(val, p.get("business_currency") or config.CURRENCY)
    biz_name = p.get("business_name") or "Store"
    who = p.get("waiter_name") or f"Cashier {p['waiter_id']}"
    bank = p.get("bank") or "Unknown Bank"
    amount_str = m(p["amount"]) if p["amount"] is not None else "❓ Amount not detected"
    ref_str = p["tx_ref"] or "❓ Not detected"
    receiver = _receiver(p) or "Not specified"
    payer = p.get("payer") or "Customer"

    check = p.get("bank_check")
    if check == "ok":
        verif = f"✅ <b>Verified Real by Bank</b>\n   ↳ <i>{H(p.get('bank_check_msg', ''))}</i>"
    elif check in ("mismatch", "not_found"):
        verif = f"🔴 <b>FRAUD ALERT / MISMATCH!</b>\n   ↳ <i>{H(p.get('bank_check_msg', ''))}</i>"
    elif p["status"] == "verified":
        verif = "✅ <b>Verified</b>"
    elif p["status"] == "rejected":
        verif = "❌ <b>REJECTED / INVALID</b> (Money went to another account!)"
    elif p.get("duplicate_of"):
        dup = db.get_payment(p["duplicate_of"])
        dup_by = dup["waiter_name"] if dup else "earlier"
        verif = f"🚨 <b>DUPLICATE RECEIPT!</b> (Sent as #{p['duplicate_of']} by {H(dup_by)})"
    else:
        verif = f"⏳ <b>Pending manual check</b> (QR: {'✓' if p.get('qr_data') else 'none'})"

    lines = [
        f"🛒 <b>{H(biz_name)} · Cashier Sale #{p['id']}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👤 <b>Cashier / Waiter:</b> {H(who)}",
        f"🧑‍💼 <b>Customer:</b> {H(payer)}",
        f"💰 <b>Amount:</b> <b>{amount_str}</b>",
        f"💳 <b>Bank / Method:</b> {H(bank)}",
        f"🔢 <b>Reference:</b> <code>{H(ref_str)}</code>",
        f"📥 <b>Paid To:</b> {H(receiver)}",
        f"🛡️ <b>Status:</b> {verif}",
    ]
    flags = [f for f in (p.get("flags") or "").split("; ") if f]
    if flags:
        lines.append("🚩 <b>Alerts:</b>")
        for f in flags:
            lines.append(f"  • {H(f)}")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(running_totals_text(p.get("business_id"), p["day"], m))
    return "\n".join(lines)


def running_totals_text(business_id: int, day: str, m) -> str:
    """Today's money received by the store, and which waiter brought in how much."""
    s = db.summary(business_id=business_id, period_type="day", period_value=day)
    lines = [
        "📊 <b>Today so far</b>",
        f"💰 <b>Received in your account: {m(s['verified']['total'])}</b> ({s['verified']['count']} payments)",
    ]
    if s["pending"]["count"]:
        lines.append(f"⏳ Waiting for check: {m(s['pending']['total'])} ({s['pending']['count']})")
    if s["rejected"]["count"]:
        lines.append(f"🚨 Fraud / rejected (not counted): {m(s['rejected']['total'])} ({s['rejected']['count']})")
    if s["by_waiter"]:
        lines.append("\n👥 <b>By waiter</b>")
        for w in s["by_waiter"]:
            extra = []
            if w["pending"]:
                extra.append(f"⏳ {m(w['pending'])} waiting")
            if w["rejected_count"]:
                extra.append(f"🚨 {w['rejected_count']} fraud/rejected")
            lines.append(f"• <b>{H(w['name'] or str(w['waiter_id']))}:</b> {m(w['verified'])} received"
                         + (f" · {' · '.join(extra)}" if extra else ""))
    return "\n".join(lines)


async def finish_checks(bot, pids: list[int], chat_id: int, msg_id: int, extras: dict, who: str,
                        business_id: int, footer: list[str] | None = None) -> None:
    """Background task: check transactions with bank, update message, and alert business owners."""
    footer = footer or []
    dup_before = {pid: db.get_payment(pid)["duplicate_of"] for pid in pids}
    results = await asyncio.gather(*(verify.check_payment(pid) for pid in pids), return_exceptions=True)
    for pid, res in zip(pids, results):
        p = db.get_payment(pid)
        if p["duplicate_of"] and not dup_before[pid]:
            dup = db.get_payment(p["duplicate_of"])
            warning = (f"⚠️ <b>DUPLICATE</b>: code <code>{H(p['tx_ref'])}</code> was already sent as "
                       f"#{dup['id']} by {H(dup['waiter_name'])} ({config.local_datetime(dup['created_at'])}).")
            extras.setdefault(pid, []).append(warning)
            await notify_business_owners(bot, business_id, f"🚨 {warning}\nNew entry #{pid} from {H(who)}.")
        if isinstance(res, Exception):
            log.exception("Bank check crashed for #%s", pid, exc_info=res)
            db.update_payment(pid, bank_check="error", bank_check_msg="Bank check failed (internal error)")
        elif res and res.status in ("mismatch", "not_found"):
            p = db.get_payment(pid)
            biz = db.get_business(business_id) or {}
            receiver = _receiver(p) or "unknown"
            await notify_business_owners(bot, business_id,
                                         fraud_alert_text(pid, who, p["amount"], receiver, biz, [res.message]))

        # Notify business owners with photo & structured receipt card
        photo_path = p.get("photo_path")
        await notify_business_owners(bot, business_id, owner_payment_text(p), photo_path=photo_path)

    try:
        await bot.edit_message_text(batch_text(pids, extras, False, footer), chat_id=chat_id, message_id=msg_id,
                                    parse_mode="HTML")
    except TelegramError as e:
        log.debug("Could not update message: %s", e)


def start_checks(ctx: ContextTypes.DEFAULT_TYPE, pids: list[int], sent, extras: dict, who: str,
                 business_id: int, footer: list[str] | None = None) -> None:
    if config.BANK_CHECK and pids:
        ctx.application.create_task(finish_checks(ctx.bot, pids, sent.chat_id, sent.message_id, extras, who,
                                                  business_id, footer))


# ------------------------------------------------------------------ general commands
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u, msg = update.effective_user, update.effective_message
    owned = db.get_owner_business(u.id)
    waiter_biz = db.get_waiter_business(u.id)
    db.upsert_user(u.id, u.full_name, u.username, "owner" if owned else "waiter")

    if is_superadmin(u.id):
        await setup_owner_chat(ctx.bot, u.id)
        extra = f"\n\nYou also own <b>{H(owned['name'])}</b>.\n\n" + OWNER_HELP if owned else ""
        await msg.reply_html(f"👋 Welcome, admin! Your ID: <code>{u.id}</code>\n\n" + ADMIN_HELP + extra,
                             reply_markup=dashboard_markup())
    elif owned:
        await setup_owner_chat(ctx.bot, u.id)
        await msg.reply_html(f"👋 Welcome, owner of <b>{H(owned['name'])}</b>!\n\n" + OWNER_HELP,
                             reply_markup=dashboard_markup())
    elif waiter_biz:
        await msg.reply_html(f"👋 Welcome! You are a waiter at <b>{H(waiter_biz['name'])}</b>.\n\n" + WAITER_HELP)
    else:
        await msg.reply_html(
            f"👋 <b>Welcome to Transaction Checker!</b>\n\n"
            f"Your Telegram ID is: <code>{u.id}</code>\n\n"
            f"• <b>Waiter?</b> Send this number to your business owner.\n"
            f"• <b>Business owner?</b> Send this number to the admin.\n\n"
            f"You'll get a message here as soon as you're registered."
        )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if is_superadmin(uid):
        text = ADMIN_HELP + ("\n\n" + OWNER_HELP if is_any_owner(uid) else "")
    elif is_any_owner(uid):
        text = OWNER_HELP
    elif can_submit(uid):
        text = WAITER_HELP
    else:
        text = not_registered_text(uid)
    await update.effective_message.reply_html(text)


# ------------------------------------------------------------------ waiter: transaction submissions
async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u, msg = update.effective_user, update.effective_message
    if not can_submit(u.id):
        await msg.reply_html(not_registered_text(u.id))
        return

    biz = get_active_business(u.id)
    if not biz:
        await msg.reply_html(not_registered_text(u.id))
        return

    biz_id = biz["id"]
    accounts = [a.strip() for a in (biz["accounts"] or "").split(",") if a.strip()]
    names = [n.strip() for n in (biz["names"] or "").split(",") if n.strip()]

    # If owner hasn't set accounts yet, warn owner
    if not accounts and not names:
        await notify_business_owners(
            ctx.bot, biz_id,
            f"⚠️ <b>{H(biz['name'])}:</b> waiter {H(u.full_name)} sent a payment, but you haven't set your "
            f"payment accounts yet, so the receiver can't be checked.\n"
            f"Use <code>/setcbe</code> and <code>/settelebirr</code>."
        )

    tg_file = await (msg.photo[-1].get_file() if msg.photo else msg.document.get_file())
    day = config.business_day()
    folder = config.PHOTOS_DIR / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.jpg"
    await tg_file.download_to_drive(path)

    caption = msg.caption or ""
    info = await asyncio.to_thread(parsing.analyze_image, str(path), caption)
    r: banks.Receipt = info["receipt"]

    # Money only counts when it went to the owner's saved account. A receipt that shows another
    # receiver is rejected as fraud straight away (the owner can still overrule it in the dashboard).
    receiver_mismatch = banks.receiver_ok(r, accounts=accounts, names=names) is False

    flags = banks.offline_flags(r, accounts=accounts, names=names)
    flags += info.get("tamper_flags", [])
    if receiver_mismatch:
        flags.insert(0, FRAUD_FLAG)

    photo_rel = str(path.relative_to(config.PHOTOS_DIR))
    pid = db.add_payment(
        business_id=biz_id,
        waiter_id=u.id, day=day, kind="photo",
        status="rejected" if receiver_mismatch else "pending",
        photo_path=photo_rel,
        photo_file_id=tg_file.file_id,
        qr_data="\n".join(info["qr_data"]) or None,
        ocr_text=info["ocr_text"] or None,
        raw_text=caption or None,
        tx_ref=r.ref, amount=r.amount,
        note=" ".join(info["notes"]) or None,
    )
    verify.save_receipt_fields(pid, r, flags)

    extra = ["📷 QR code read ✓" if info["qr_data"] else "📷 No QR code found in the photo"]
    extra += [f"ℹ️ {H(n)}" for n in info["notes"]]
    extra.append(await check_duplicate(ctx.bot, pid, r.ref, u.full_name, biz_id, r.url))
    if receiver_mismatch:
        db.update_payment(pid, reviewed_at=config.now_utc().isoformat())
        extra.append(
            f"🚨 <b>NOT ACCEPTED:</b> this money went to <b>{H(banks.receiver_label(r))}</b>, "
            f"not to {H(biz['name'])}'s account. The owner has been alerted."
        )
        await notify_business_owners(
            ctx.bot, biz_id,
            fraud_alert_text(pid, u.full_name, r.amount, banks.receiver_label(r), biz, flags[1:]),
            photo_path=photo_rel
        )
        sent = await msg.reply_html(entry_text(db.get_payment(pid), extra, False))
        db.update_payment(pid, chat_id=sent.chat_id, reply_msg_id=sent.message_id)
        return
    await alert_flags(ctx.bot, pid, flags, u.full_name, biz_id)

    checking = config.BANK_CHECK and bool(r.ref or r.url)
    sent = await msg.reply_html(entry_text(db.get_payment(pid), extra, checking))
    db.update_payment(pid, chat_id=sent.chat_id, reply_msg_id=sent.message_id)
    if r.amount is None:
        ctx.user_data["awaiting_amount"] = pid
    if checking:
        start_checks(ctx, [pid], sent, {pid: extra}, u.full_name, biz_id)
    else:
        photo_rel = db.get_payment(pid).get("photo_path")
        await notify_business_owners(ctx.bot, biz_id, owner_payment_text(db.get_payment(pid)), photo_path=photo_rel)


async def _update_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE, target: dict,
                        ref: str | None, amount: float | None) -> None:
    """Waiter filled in a missing amount/code by replying."""
    u, msg = update.effective_user, update.effective_message
    pid = target["id"]
    biz_id = target.get("business_id")
    if target.get("deleted_at"):
        ctx.user_data.pop("awaiting_amount", None)
        await msg.reply_text(f"#{pid} was deleted and can't be changed.")
        return
    if target["status"] != "pending" and not (biz_id and db.is_business_owner(biz_id, u.id)):
        ctx.user_data.pop("awaiting_amount", None)
        await msg.reply_text(f"#{pid} was already reviewed ({target['status']}) and can't be changed. "
                             f"Ask the store owner if something is wrong.")
        return
    changes = {}
    if amount is not None:
        changes["amount"] = amount
    if ref:
        changes["tx_ref"] = ref
        if not target.get("bank"):
            changes["bank"] = banks.guess_bank_from_ref(ref)
    changes.update(bank_check=None, bank_check_msg=None)
    db.update_payment(pid, **changes)
    ctx.user_data.pop("awaiting_amount", None)
    p = db.get_payment(pid)
    extra = [await check_duplicate(ctx.bot, pid, p["tx_ref"], u.full_name, biz_id)] if ref else []
    checking = config.BANK_CHECK and bool(p["tx_ref"] or p.get("receipt_url")) and p["status"] == "pending"
    sent = await msg.reply_html(entry_text(p, extra, checking, title="Updated"))
    db.update_payment(pid, chat_id=sent.chat_id, reply_msg_id=sent.message_id)
    if checking:
        start_checks(ctx, [pid], sent, {pid: extra}, u.full_name, biz_id)
    else:
        photo_rel = p.get("photo_path")
        await notify_business_owners(ctx.bot, biz_id, owner_payment_text(p), photo_path=photo_rel)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u, msg = update.effective_user, update.effective_message
    if not can_submit(u.id):
        await msg.reply_html(not_registered_text(u.id))
        return

    biz = get_active_business(u.id)
    if not biz:
        await msg.reply_html(not_registered_text(u.id))
        return
    biz_id = biz["id"]
    accounts = [a.strip() for a in (biz["accounts"] or "").split(",") if a.strip()]
    names = [n.strip() for n in (biz["names"] or "").split(",") if n.strip()]

    text = msg.text.strip()

    # 1) Reply to one of the bot's receipt messages -> fill in the missing amount / code
    target = None
    if msg.reply_to_message:
        target = db.payment_by_reply(msg.chat_id, msg.reply_to_message.message_id)
        if target and target["waiter_id"] != u.id and not (
                target.get("business_id") and db.is_business_owner(target["business_id"], u.id)):
            target = None
    amount_only = parsing.plain_amount(text)
    if target is None and amount_only is not None and ctx.user_data.get("awaiting_amount"):
        target = db.get_payment(ctx.user_data["awaiting_amount"])

    if target is not None:
        ref, amount = (None, amount_only) if amount_only is not None else parsing.parse_text_entry(text)
        if ref is None and amount is None:
            await msg.reply_html("I couldn't find an amount or code in that. Example: <code>450</code>")
            return
        await _update_entry(update, ctx, target, ref, amount)
        return

    if amount_only is not None:
        await msg.reply_html("Which payment is this amount for? <b>Reply</b> to the bot's receipt message, "
                             "or send the code with the amount: <code>FT263113HT19 450</code>")
        return

    # 2) New entries typed (or a bank SMS forwarded) by the waiter
    entries = parsing.split_entries(text)
    if not any(r.ref for r, _ in entries):
        await msg.reply_html("❓ I couldn't find a transaction code.\n\n" + WAITER_HELP)
        return

    pids, extras, footer = [], {}, []
    for r, raw in entries:
        if not r.ref:
            footer.append(f"⏭ Skipped (no code): <code>{H(raw[:40])}</code>")
            continue
        if not r.bank:
            r.bank = banks.guess_bank_from_ref(r.ref)

        # A receiver mismatch is flagged (offline_flags adds it) and left pending for the owner + bank check.
        receiver_mismatch = banks.receiver_ok(r, accounts=accounts, names=names) is False
        flags = banks.offline_flags(r, accounts=accounts, names=names)

        pid = db.add_payment(
            business_id=biz_id, waiter_id=u.id, kind="text", raw_text=raw,
            tx_ref=r.ref, amount=r.amount, status="pending",
        )
        verify.save_receipt_fields(pid, r, flags)

        extras[pid] = [await check_duplicate(ctx.bot, pid, r.ref, u.full_name, biz_id)]
        if receiver_mismatch:
            extras[pid].append(f"⚠️ <b>Flagged for owner review:</b> receiver {H(banks.receiver_label(r))} "
                               f"does not match the store account.")
            await notify_business_owners(
                ctx.bot, biz_id,
                f"🚨 <b>RECEIVER MISMATCH — CHECK PAYMENT #{pid}</b>\n"
                f"👤 Cashier: {H(u.full_name)} · 💰 Amount: {config.money(r.amount, biz.get('currency'))}\n"
                f"📥 Receiver: {H(banks.receiver_label(r))} (not your registered account?)\n"
                f"Held as pending for your review.\n" +
                "".join(f"• {H(f)}\n" for f in flags)
            )
        else:
            await alert_flags(ctx.bot, pid, flags, u.full_name, biz_id)
        pids.append(pid)

    if not pids and footer:
        await msg.reply_html("\n".join(footer))
        return

    checking = config.BANK_CHECK
    sent = await msg.reply_html(batch_text(pids, extras, checking, footer))
    if len(pids) == 1:
        db.update_payment(pids[0], chat_id=sent.chat_id, reply_msg_id=sent.message_id)
        if db.get_payment(pids[0])["amount"] is None:
            ctx.user_data["awaiting_amount"] = pids[0]
    start_checks(ctx, pids, sent, extras, u.full_name, biz_id, footer)


async def cmd_today(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_html(not_registered_text(u.id))
        return
    biz_id = biz["id"]
    curr = biz.get("currency") or config.CURRENCY

    day = config.business_day()
    rows = db.payments_for_day(day, waiter_id=u.id, business_id=biz_id)
    if not rows:
        await update.effective_message.reply_text(f"No entries from you today yet for {biz['name']}.")
        return
    counted = [r for r in rows if not db.is_excluded(r)]
    total = sum(r["amount"] or 0 for r in counted)
    lines = [f"📋 <b>Your entries — {H(biz['name'])} ({day})</b>"]
    for r in rows[-40:]:
        flag = {"verified": "✅", "rejected": "❌"}.get(r["status"], "⏳")
        if r["duplicate_of"] or db.has_problem(r):
            flag = "⚠️"
        lines.append(f"{flag} #{r['id']} {config.local_time(r['created_at'])} "
                     f"<code>{H(r['tx_ref'] or '—')}</code> {config.money(r['amount'], curr)}")
    lines.append(f"\nTotal: <b>{config.money(total, curr)}</b> ({len(counted)} entries)")
    await update.effective_message.reply_html("\n".join(lines))


async def cmd_undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u, msg = update.effective_user, update.effective_message
    biz = get_active_business(u.id)
    biz_id = biz["id"] if biz else None
    curr = biz.get("currency") or config.CURRENCY if biz else config.CURRENCY

    if not biz:
        await msg.reply_html(not_registered_text(u.id))
        return

    # Only the very last entry, only shortly after sending, and never anything that is flagged / a duplicate
    # (those are evidence the owner must see). Deletion is soft: the row and photo are kept for audit.
    p = db.last_payment(u.id, business_id=biz_id)
    if not p:
        await msg.reply_text("Nothing to undo.")
        return
    if p["status"] != "pending":
        await msg.reply_text(f"#{p['id']} was already {p['status']} and can't be deleted. Ask the owner.")
        return
    try:
        created = datetime.fromisoformat(p["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        too_old = config.now_utc() - created > UNDO_WINDOW
    except (TypeError, ValueError):
        too_old = True
    if too_old:
        await msg.reply_text(f"#{p['id']} is older than {int(UNDO_WINDOW.total_seconds() // 60)} minutes and "
                             f"can't be deleted. Ask the owner.")
        return
    if p["duplicate_of"] or p.get("flags") or db.has_duplicates_pointing_to(p["id"]):
        await msg.reply_text(f"#{p['id']} is flagged for review and can't be deleted. Ask the owner.")
        return
    if not db.soft_delete_payment(p["id"]):
        await msg.reply_text("Nothing to undo.")
        return
    ctx.user_data.pop("awaiting_amount", None)
    await msg.reply_html(f"🗑 Deleted #{p['id']} (<code>{H(p['tx_ref'] or '—')}</code> {config.money(p['amount'], curr)})")


# ------------------------------------------------------------------ business owner commands
def owner_only(func):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not is_any_owner(uid):
            text = ("This is for business owners. As admin, use /owners, /addowner and the dashboard."
                    if is_superadmin(uid) else "Only business owners can use this.")
            await update.effective_message.reply_text(text)
            return
        return await func(update, ctx)
    return wrapper


def superadmin_only(func):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not is_superadmin(update.effective_user.id):
            await update.effective_message.reply_text("Only the admin can use this.")
            return
        return await func(update, ctx)
    return wrapper


@owner_only
async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    markup = dashboard_markup()
    if not markup:
        await update.effective_message.reply_text("Set WEBAPP_URL in .env to enable the dashboard. Use /summary meanwhile.")
        return
    await update.effective_message.reply_text("Tap below to open your live dashboard:", reply_markup=markup)


@owner_only
async def cmd_summary(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No active business found.")
        return

    ptype, pval = parse_period_arg(ctx.args)
    if not ptype:
        await update.effective_message.reply_text("Usage: /summary [today | yesterday | YYYY-MM-DD | YYYY-MM | YYYY]")
        return

    s = db.summary(business_id=biz["id"], period_type=ptype, period_value=pval)
    await update.effective_message.reply_html(reports.format_summary(s), reply_markup=dashboard_markup())


@owner_only
async def cmd_pdf(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No active business found.")
        return

    ptype, pval = parse_period_arg(ctx.args)
    if not ptype:
        await update.effective_message.reply_text("Usage: /pdf [today | yesterday | YYYY-MM-DD | YYYY-MM | YYYY]")
        return

    wait_msg = await update.effective_message.reply_text(f"⏳ Generating {ptype} PDF report for {biz['name']} ({pval})…")
    try:
        s = db.summary(business_id=biz["id"], period_type=ptype, period_value=pval)
        payments = db.payments_for_period(biz["id"], ptype, pval)
        title = f"{ptype.capitalize()} Report — {pval}"
        pdf_bytes = await pdf_report.generate_pdf(biz, s, payments, title)
        filename = f"report_{biz['code']}_{pval}.pdf"
        caption = (f"📄 <b>{H(biz['name'])} — {title}</b>\n"
                   f"💰 Claimed: <b>{config.money(s['claimed']['total'], biz.get('currency'))}</b> ({s['claimed']['count']} sales)\n"
                   f"✅ Verified: <b>{config.money(s['verified']['total'], biz.get('currency'))}</b>")
        await update.effective_message.reply_document(document=pdf_bytes, filename=filename,
                                                      caption=caption, parse_mode="HTML")
        await wait_msg.delete()
    except Exception as e:
        log.exception("Error generating PDF: %s", e)
        await wait_msg.edit_text(f"⚠️ Failed to generate PDF: {e}")


@owner_only
async def cmd_export(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No active business found.")
        return

    ptype, pval = parse_period_arg(ctx.args)
    if not ptype:
        await update.effective_message.reply_text("Usage: /export [today | yesterday | YYYY-MM-DD | YYYY-MM | YYYY]")
        return

    csv_data = reports.csv_bytes(pval, business_id=biz["id"], period_type=ptype)
    filename = f"payments_{biz['code']}_{pval}.csv"
    await update.effective_message.reply_document(document=csv_data, filename=filename,
                                                  caption=f"Spreadsheet: {H(biz['name'])} ({pval})",
                                                  parse_mode="HTML")


@owner_only
async def cmd_addwaiter(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The business owner registers a waiter by Telegram ID."""
    u, msg = update.effective_user, update.effective_message
    biz = db.get_owner_business(u.id)

    target_id, rest = parse_target(ctx.args)
    if not target_id:
        await msg.reply_html(
            "<b>Register a waiter:</b>\n"
            "<code>/addwaiter &lt;telegram_id&gt; [name]</code>\n"
            "Example: <code>/addwaiter 987654321 Meron</code>\n\n"
            "<i>The waiter gets their Telegram ID by sending /start to this bot.</i>")
        return
    if target_id == u.id:
        await msg.reply_text("That's your own ID. Enter the waiter's Telegram ID.")
        return
    if is_superadmin(target_id) or db.get_owner_business(target_id):
        await msg.reply_text("That person is a business owner or the admin, so they can't be a waiter.")
        return
    other = db.get_waiter_business(target_id)
    if other and other["id"] != biz["id"]:
        await msg.reply_html(f"❌ <code>{target_id}</code> is already a waiter at another store. "
                             f"They must be removed there first.")
        return

    target_user = db.get_user(target_id)
    name = " ".join(rest).strip() or (target_user["name"] if target_user else f"Waiter {target_id}")
    db.upsert_user(target_id, target_user["name"] if target_user else name,
                   target_user["username"] if target_user else None, "waiter")
    db.add_waiter_to_business(biz["id"], target_id, name, active=1)

    await msg.reply_html(f"✅ <b>{H(name)}</b> (<code>{target_id}</code>) is now a waiter at <b>{H(biz['name'])}</b>.\n"
                         f"Their receipt photos will come to you here.")
    try:
        await ctx.bot.send_message(
            target_id,
            f"🎉 <b>You are now a waiter at {H(biz['name'])}!</b>\n\n" + WAITER_HELP,
            parse_mode="HTML")
    except TelegramError:
        await msg.reply_html("ℹ️ I couldn't message them yet. Ask them to open the bot and press /start.")


@owner_only
async def cmd_mybusiness(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    biz = db.get_owner_business(update.effective_user.id)
    waiters = [w for w in db.get_waiters_for_business(biz["id"]) if w["active"]]
    text = (
        f"🏢 <b>{H(biz['name'])}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Waiters: <b>{len(waiters)}</b> (see /waiters)\n\n"
        f"🏦 <b>Payment accounts:</b> <code>{H(biz['accounts'] or 'not set – use /setcbe and /settelebirr')}</code>\n"
        f"👤 <b>Account holder name:</b> <code>{H(biz['names'] or 'not set – use /setnames')}</code>\n\n"
        "Receipts paid to any other account are flagged for you."
    )
    await update.effective_message.reply_html(text)


@owner_only
async def cmd_setcbe(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    if not ctx.args:
        await update.effective_message.reply_html(
            "<b>Set your Commercial Bank of Ethiopia (CBE) Account:</b>\n\n"
            "Usage: <code>/setcbe 1000123456076</code>\n"
            "(Must be your 13-digit CBE account number)."
        )
        return
    acc = re.sub(r"\D", "", ctx.args[0])
    if len(acc) != 13 or not acc.startswith("1"):
        await update.effective_message.reply_text("⚠️ CBE account numbers are 13 digits starting with 1 (e.g. 1000123456076).")
        return

    current = [a.strip() for a in (biz["accounts"] or "").split(",") if a.strip()]
    # Replace old CBE or add
    kept = [a for a in current if not (len(re.sub(r"\D", "", a)) == 13 and re.sub(r"\D", "", a).startswith("1"))]
    kept.insert(0, acc)
    new_accounts_str = ",".join(kept)
    db.update_business(biz["id"], accounts=new_accounts_str)

    await update.effective_message.reply_html(
        f"✅ <b>CBE Account Set!</b>\n\n"
        f"• Store: <b>{H(biz['name'])}</b>\n"
        f"• CBE Account: <code>{acc}</code>\n\n"
        f"Automatic CBE bank confirmation is now active! CBE receipts paid to another account will be flagged for you."
    )


@owner_only
async def cmd_settelebirr(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    if not ctx.args:
        await update.effective_message.reply_html(
            "<b>Set your telebirr Account or Merchant Till:</b>\n\n"
            "Usage: <code>/settelebirr 0911223344</code> or <code>/settelebirr 582910</code>\n"
            "(Enter your phone number or merchant till code)."
        )
        return
    acc = re.sub(r"\D", "", ctx.args[0])
    current = [a.strip() for a in (biz["accounts"] or "").split(",") if a.strip()]
    # Keep CBE accounts
    kept = [a for a in current if len(re.sub(r"\D", "", a)) == 13 and re.sub(r"\D", "", a).startswith("1")]
    kept.append(acc)
    new_accounts_str = ",".join(kept)
    db.update_business(biz["id"], accounts=new_accounts_str)

    await update.effective_message.reply_html(
        f"✅ <b>telebirr Account Set!</b>\n\n"
        f"• Store: <b>{H(biz['name'])}</b>\n"
        f"• telebirr: <code>{acc}</code>\n\n"
        f"telebirr payments to other numbers will be flagged for you."
    )


@owner_only
async def cmd_setnames(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    if not ctx.args:
        await update.effective_message.reply_html(
            f"Current receiver names: <code>{H(biz['names'] or 'None')}</code>\n\n"
            "Usage: <code>/setnames Bole Cafe PLC, Abebe Balcha</code>\n"
            "(Enter business account holder names as they appear on bank receipts)."
        )
        return
    new_names = " ".join(ctx.args).strip()
    db.update_business(biz["id"], names=new_names)
    await update.effective_message.reply_html(
        f"✅ Account holder names updated for <b>{H(biz['name'])}</b>:\n<code>{H(new_names)}</code>\n\n"
        "Receipts with a different receiver name will be flagged for you."
    )


@owner_only
async def cmd_waiters(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    biz = db.get_owner_business(update.effective_user.id)
    waiters = [w for w in db.get_waiters_for_business(biz["id"]) if w["active"]]
    if not waiters:
        await update.effective_message.reply_html(
            f"No waiters yet at <b>{H(biz['name'])}</b>.\n\n"
            f"Add one: <code>/addwaiter &lt;telegram_id&gt; [name]</code>")
        return
    lines = [f"👥 <b>Waiters at {H(biz['name'])}</b>"]
    for w in waiters:
        lines.append(f"• <b>{H(w['counter_name'] or w['user_name'])}</b> – <code>{w['tg_id']}</code>")
    lines.append("\nRemove one: <code>/removewaiter &lt;telegram_id&gt;</code>")
    await update.effective_message.reply_html("\n".join(lines))


@owner_only
async def cmd_removewaiter(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    biz = db.get_owner_business(update.effective_user.id)
    wid, _ = parse_target(ctx.args)
    if not wid:
        await update.effective_message.reply_html("Usage: <code>/removewaiter &lt;telegram_id&gt;</code> (see /waiters)")
        return
    if not db.remove_waiter_from_business(biz["id"], wid):
        await update.effective_message.reply_html(f"❌ <code>{wid}</code> is not a waiter at {H(biz['name'])} (see /waiters).")
        return
    await update.effective_message.reply_html(f"✅ <code>{wid}</code> removed from {H(biz['name'])}. "
                                              f"Their past entries are kept.")
    try:
        await ctx.bot.send_message(wid, f"ℹ️ You are no longer a waiter at {biz['name']}.")
    except TelegramError:
        pass


# ------------------------------------------------------------------ admin commands
@superadmin_only
async def cmd_addowner(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/addowner <telegram_id> <Business Name> – creates the store and makes them its owner."""
    msg = update.effective_message
    owner_id, rest = parse_target(ctx.args)
    name = " ".join(rest).strip()
    if not owner_id or not name:
        await msg.reply_html(
            "<b>Register a business owner:</b>\n"
            "<code>/addowner &lt;telegram_id&gt; &lt;Business Name&gt;</code>\n"
            "Example: <code>/addowner 987654321 Abebe Cafe</code>\n\n"
            "<i>The owner gets their Telegram ID by sending /start to this bot.</i>")
        return
    existing = db.get_owner_business(owner_id)
    if existing:
        await msg.reply_html(f"❌ <code>{owner_id}</code> already owns <b>{H(existing['name'])}</b>.")
        return
    waiter_at = db.get_waiter_business(owner_id)
    if waiter_at:
        await msg.reply_html(f"❌ <code>{owner_id}</code> is a waiter at <b>{H(waiter_at['name'])}</b>. "
                             f"That owner must remove them first.")
        return

    bid = db.create_business(name=name)
    db.add_business_owner(bid, owner_id)
    known = db.get_user(owner_id)
    db.upsert_user(owner_id, known["name"] if known else f"Owner {owner_id}",
                   known["username"] if known else None, "owner")
    await setup_owner_chat(ctx.bot, owner_id)

    await msg.reply_html(f"✅ <b>{H(name)}</b> created. Owner: <code>{owner_id}</code>.")
    try:
        await ctx.bot.send_message(
            owner_id,
            f"🎉 <b>You are now the owner of {H(name)}!</b>\n\n"
            f"First, set your payment accounts with /setcbe and /settelebirr, "
            f"then add your waiters with /addwaiter.\n\n" + OWNER_HELP,
            parse_mode="HTML", reply_markup=dashboard_markup())
    except TelegramError:
        await msg.reply_html("ℹ️ I couldn't message them yet. Ask them to open the bot and press /start.")


@superadmin_only
async def cmd_owners(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    stores = db.list_businesses()
    if not stores:
        await update.effective_message.reply_html("No stores yet. Add one: <code>/addowner &lt;telegram_id&gt; &lt;Business Name&gt;</code>")
        return
    lines = ["🏢 <b>Stores and owners</b>"]
    for b in stores:
        owners = db.get_business_owners(b["id"])
        waiters = [w for w in db.get_waiters_for_business(b["id"]) if w["active"]]
        who = ", ".join(f"{H(o['name'])} (<code>{o['tg_id']}</code>)" for o in owners) or "⚠️ no owner"
        lines.append(f"• <b>{H(b['name'])}</b> – {who} · {len(waiters)} waiter(s)")
    lines.append("\nAdd: <code>/addowner &lt;id&gt; &lt;Business Name&gt;</code> · "
                 "Remove: <code>/removeowner &lt;id&gt;</code>")
    await update.effective_message.reply_html("\n".join(lines))


@superadmin_only
async def cmd_removeowner(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Removes the owner and closes their store. Its waiters lose access; all past entries are kept."""
    msg = update.effective_message
    owner_id, _ = parse_target(ctx.args)
    if not owner_id:
        await msg.reply_html("Usage: <code>/removeowner &lt;telegram_id&gt;</code> (see /owners)")
        return
    biz = db.get_owner_business(owner_id)
    if not biz:
        await msg.reply_html(f"❌ <code>{owner_id}</code> doesn't own a store (see /owners).")
        return
    db.remove_business_owner(biz["id"], owner_id)
    if not db.get_business_owners(biz["id"]):
        db.delete_business(biz["id"])  # deactivates; payments stay for records
    try:
        await ctx.bot.delete_my_commands(scope=BotCommandScopeChat(owner_id))
    except TelegramError:
        pass
    await msg.reply_html(f"✅ <code>{owner_id}</code> removed. <b>{H(biz['name'])}</b> is closed; its records are kept.")
    try:
        await ctx.bot.send_message(owner_id, f"ℹ️ Your access to {biz['name']} has been removed by the admin.")
    except TelegramError:
        pass


# ------------------------------------------------------------------ scheduled + setup
async def daily_report(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends nightly summary to owners of each active business."""
    for biz in db.list_businesses():
        s = db.summary(business_id=biz["id"], period_type="day", period_value=config.business_day())
        if s["count"] > 0:
            text = f"🌙 <b>End of Day Report — {H(biz['name'])}</b>\n\n" + reports.format_summary(s)
            await notify_business_owners(ctx.bot, biz["id"], text, dashboard_markup())


WAITER_COMMANDS = [
    BotCommand("today", "My entries today"),
    BotCommand("undo", "Delete my last entry"),
    BotCommand("help", "How to send payments"),
]
OWNER_COMMANDS = [
    BotCommand("addwaiter", "Register a waiter by Telegram ID"),
    BotCommand("waiters", "List my waiters"),
    BotCommand("removewaiter", "Remove a waiter"),
    BotCommand("setcbe", "Set CBE account"),
    BotCommand("settelebirr", "Set telebirr account"),
    BotCommand("setnames", "Set account holder name"),
    BotCommand("summary", "Sales summary"),
    BotCommand("pdf", "PDF report"),
    BotCommand("export", "CSV spreadsheet"),
    BotCommand("mybusiness", "My store and accounts"),
    BotCommand("report", "Open dashboard"),
    BotCommand("help", "Help"),
]
ADMIN_COMMANDS = [
    BotCommand("addowner", "Register a business owner"),
    BotCommand("owners", "List stores and owners"),
    BotCommand("removeowner", "Remove an owner"),
    BotCommand("report", "Open dashboard"),
    BotCommand("help", "Help"),
]


async def setup_owner_chat(bot, uid: int) -> None:
    """Gives the admin / an owner their command menu and the Dashboard button."""
    if is_superadmin(uid):
        commands = ADMIN_COMMANDS + ([c for c in OWNER_COMMANDS if c.command not in ("report", "help")]
                                     if is_any_owner(uid) else [])
    elif is_any_owner(uid):
        commands = OWNER_COMMANDS
    else:
        return
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(uid))
        if config.WEBAPP_URL:
            await bot.set_chat_menu_button(
                chat_id=uid,
                menu_button=MenuButtonWebApp("Dashboard", WebAppInfo(url=config.WEBAPP_URL + "/")),
            )
    except TelegramError as e:
        log.info("Chat setup for %s skipped: %s", uid, e)


async def setup_bot(app: Application) -> None:
    await app.bot.set_my_commands(WAITER_COMMANDS)
    try:
        # Waiters don't need the dashboard: they just send photos. Owners/admin get it per chat.
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramError as e:
        log.info("Default menu button setup skipped: %s", e)
    for oid in config.OWNER_IDS:
        await setup_owner_chat(app.bot, oid)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Error while handling update", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ Something went wrong, please try again.")
        except TelegramError:
            pass


async def on_added_to_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """When the admin makes the bot an admin of a channel, tell them the channel's ID (for BACKUP_CHAT_ID)."""
    change = update.my_chat_member
    if not change or change.chat.type != "channel" or change.from_user.id not in config.OWNER_IDS:
        return
    if change.new_chat_member.status != "administrator":
        return
    in_use = str(change.chat.id) == config.BACKUP_CHAT_ID
    await ctx.bot.send_message(
        change.from_user.id,
        f"📦 I'm now an admin of the channel <b>{H(change.chat.title or '')}</b>.\n"
        f"Its ID is <code>{change.chat.id}</code>\n\n"
        + ("✅ This is already your backup channel." if in_use else
           "To keep your database safe on Render, set <code>BACKUP_CHAT_ID</code> to this number in Render's "
           "<b>Environment</b> settings, then save (Render restarts the bot)."),
        parse_mode="HTML")


def build_application() -> Application:
    request_kwargs = {
        "connect_timeout": 20.0,
        "read_timeout": 20.0,
        "write_timeout": 20.0,
        "pool_timeout": 5.0,
    }
    if config.TELEGRAM_PROXY:
        request_kwargs["proxy"] = config.TELEGRAM_PROXY

    request = HTTPXRequest(**request_kwargs)
    get_updates_request = HTTPXRequest(**request_kwargs)

    # Process updates concurrently so one slow OCR / bank check doesn't block every other user.
    builder = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(True)
    )
    try:
        builder = builder.rate_limiter(AIORateLimiter())
    except RuntimeError:
        log.warning('Rate limiter disabled: run  pip install "python-telegram-bot[rate-limiter]"')
    app = builder.build()
    private = filters.ChatType.PRIVATE

    # Everyone
    app.add_handler(CommandHandler("start", cmd_start, private))
    app.add_handler(CommandHandler("help", cmd_help, private))
    # Waiters
    app.add_handler(CommandHandler("today", cmd_today, private))
    app.add_handler(CommandHandler("undo", cmd_undo, private))
    # Business owners
    app.add_handler(CommandHandler("report", cmd_report, private))
    app.add_handler(CommandHandler("summary", cmd_summary, private))
    app.add_handler(CommandHandler("pdf", cmd_pdf, private))
    app.add_handler(CommandHandler("export", cmd_export, private))
    app.add_handler(CommandHandler("mybusiness", cmd_mybusiness, private))
    app.add_handler(CommandHandler(["addwaiter", "addcashier"], cmd_addwaiter, private))
    app.add_handler(CommandHandler(["waiters", "cashiers"], cmd_waiters, private))
    app.add_handler(CommandHandler(["removewaiter", "remove"], cmd_removewaiter, private))
    app.add_handler(CommandHandler("setcbe", cmd_setcbe, private))
    app.add_handler(CommandHandler("settelebirr", cmd_settelebirr, private))
    app.add_handler(CommandHandler("setnames", cmd_setnames, private))
    # Admin
    app.add_handler(CommandHandler("addowner", cmd_addowner, private))
    app.add_handler(CommandHandler("owners", cmd_owners, private))
    app.add_handler(CommandHandler("removeowner", cmd_removeowner, private))

    # Receipts
    app.add_handler(MessageHandler(private & (filters.PHOTO | filters.Document.IMAGE), on_photo))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(ChatMemberHandler(on_added_to_channel, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(on_error)

    hour, minute = (int(x) for x in config.DAILY_REPORT_TIME.split(":"))
    if app.job_queue is None:
        log.warning('Nightly report disabled: run  pip install "python-telegram-bot[job-queue]"')
    else:
        app.job_queue.run_daily(daily_report, time=dtime(hour, minute, tzinfo=config.TZ), name="daily_report")
    return app
