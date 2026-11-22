"""Telegram bot: waiters submit receipts, owners get alerts, summaries, PDF reports and the dashboard."""
import asyncio
import html
import logging
import re
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone

from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup,
                      MenuButtonCommands, MenuButtonWebApp, ReplyParameters, Update, WebAppInfo)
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
import store_accounts
import verify

log = logging.getLogger(__name__)
H = html.escape

WAITER_HELP = (
    "🛒 <b>Waiter guide</b>\n\n"
    "📸 Send a photo of the customer's payment screen where the <b>QR code is visible</b> "
    "(CBE, telebirr, any bank). If there's no QR code, you can also paste the receipt link here.\n"
    "You can also type the code and amount, e.g. <code>FT263113HT19 450</code>.\n\n"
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
    "• <code>/setnames Abebe Kebede</code> – account holder name exactly as printed on receipts\n"
    "• Abyssinia, Dashen, Awash and other banks: dashboard → Accounts → Other bank accounts\n\n"
    + ("<b>Bank SMS confirmation</b> – works even when the bank can't be checked online (telebirr, M-Pesa…)\n"
       "• Forward your bank's 'money received' SMS here: the waiter's receipt with the same reference "
       "becomes Valid (a different amount is marked as fraud)\n"
       "• /smslink – let your phone send those SMS automatically\n"
       "• /credits – money received today without a receipt\n\n" if config.SMS_CONFIRM else "")
    + "<b>Reports</b>\n"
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


FRAUD_FLAG = banks.FRAUD_FLAG


# ------------------------------------------------------------------ the three lists: VALID / FRAUD / WAITING
def fraud_alert_text(p: dict, details: list[str] | None = None) -> str:
    """The owner's 🚨 alert for a payment that went to the FRAUD list (sent with the photo)."""
    curr = p.get("business_currency") or config.CURRENCY
    who = p.get("waiter_name") or f"Waiter {p['waiter_id']}"
    amount_s = config.money(p["amount"], curr) if p["amount"] is not None else "❓ not read"
    reason = verify.fraud_reason_of(p)
    lines = [
        f"🚨 <b>FRAUD ALERT — PAYMENT #{p['id']} NOT COUNTED</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"❌ <b>{H(reason)}</b>",
        f"👤 Waiter: <b>{H(who)}</b>",
        f"💰 Amount: <b>{amount_s}</b>",
    ]
    if p.get("tx_ref"):
        lines.append(f"🔢 Reference: <code>{H(p['tx_ref'])}</code>")
    if _receiver(p):
        lines.append(f"📥 Paid to: {H(_receiver(p))}")
    lines.append("It is <b>not</b> added to your total.")
    lines += [f"• {H(d)}" for d in (details or []) if d and d != reason]
    lines.append("<i>If this is a mistake (for example a misread photo), open the dashboard and tap Verify.</i>")
    return "\n".join(lines)


async def alert_fraud(bot, pid: int, details: list[str] | None = None) -> None:
    p = db.get_payment(pid)
    await notify_business_owners(bot, p["business_id"], fraud_alert_text(p, details), photo_path=p.get("photo_path"))


async def alert_flags(bot, pid: int, flags: list[str], who: str, business_id: int) -> None:
    if flags:
        await notify_business_owners(bot, business_id, f"🚩 <b>Check entry #{pid}</b> from {H(who)}:\n" +
                                     "\n".join(f"• {H(f)}" for f in flags))


def _receiver(p: dict) -> str | None:
    if not (p.get("receiver") or p.get("receiver_account")):
        return None
    return banks.receiver_label(banks.Receipt(receiver=p.get("receiver"), receiver_account=p.get("receiver_account")))


def _flags(p: dict) -> list[str]:
    return [f for f in (p.get("flags") or "").split("; ") if f]


# Banks whose receipts can only be checked with the receipt LINK (from the receipt's QR code or the SMS).
LINK_ONLY_BANKS = {"Awash", "eBirr", "Wegagen", "Bunna", "ZamZam", "Siinqee", "CBE Birr"}


def needs_receipt_link(p: dict) -> bool:
    return p.get("bank") in LINK_ONLY_BANKS and not p.get("receipt_url") and p.get("bank_check") != "ok"


def waiting_reason(p: dict) -> str:
    """Why a payment is in the WAITING list (not counted yet), in plain words."""
    if needs_receipt_link(p):
        return (f"{p['bank']} payments can only be checked with the receipt link — "
                f"send a screenshot where the QR code is visible, or paste the receipt link")
    if not p.get("tx_ref") and not p.get("receipt_url"):
        return "the transaction code could not be read"
    old = next((f for f in _flags(p) if f.lower().startswith("old receipt")), None)
    if old:
        return old[0].lower() + old[1:]
    check = p.get("bank_check")
    if check == "ok":
        if _flags(p):
            return "the bank confirmed it, but it needs the owner's check: " + _flags(p)[0]
        if not config.AUTO_VERIFY:
            return "the bank confirmed it — waiting for the owner's OK"
        return "the bank confirmed it, but the receiver couldn't be matched to the store's account"
    if check == "error":
        return "the bank could not be reached"
    if check == "unsupported":
        return "this payment can't be checked with the bank automatically"
    if p.get("duplicate_of"):
        return f"same code as #{p['duplicate_of']}"
    if p["amount"] is None:
        return "the amount could not be read"
    return "not checked with the bank yet"


def outcome_line(p: dict, checking: bool = False) -> str:
    """The waiter's one-line result: Valid / Not accepted / Waiting."""
    if p["status"] == "verified":
        return "✅ <b>Valid — added to the total</b>"
    if p["status"] == "rejected":
        return f"🚨 <b>Not accepted — {H(verify.fraud_reason_of(p))}</b>"
    if checking:
        return "🏦 <i>Checking with the bank…</i>"
    return f"⏳ <b>Waiting — {H(waiting_reason(p))}</b>"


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
    if p["status"] != "rejected":  # a fraud entry shows its reason below instead
        lines += [f"🚩 {H(f)}" for f in _flags(p)]
    lines += [x for x in extra if x]
    if p.get("bank_check_msg") and p["status"] != "rejected":
        lines.append(f"{CHECK_ICONS.get(p['bank_check'], 'ℹ️')} {H(p['bank_check_msg'])}")
    lines.append(outcome_line(p, checking))
    # (for link-only banks the waiting reason already says to forward the receipt link / SMS)
    if p["status"] == "pending" and not checking and not needs_receipt_link(p):
        if not p["tx_ref"] and not p.get("receipt_url"):
            lines.append("↩️ <i>Reply to this message with the transaction code.</i>")
        elif p["amount"] is None:
            lines.append("↩️ <i>Reply to this message with the amount.</i>")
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
        line += "".join(f"\n   {x}" for x in extras.get(pid, []) if x)
        line += f"\n   {outcome_line(p, checking and p['status'] == 'pending')}"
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

    if p["status"] == "verified":
        verif = "✅ <b>VALID</b> — counted in your total"
    elif p["status"] == "rejected":
        verif = f"🚨 <b>FRAUD</b> — {H(verify.fraud_reason_of(p))} (not counted)"
    else:
        verif = f"⏳ <b>WAITING</b> — {H(waiting_reason(p))} (not counted yet)"
    if p.get("bank_check_msg") and p["status"] != "rejected":
        verif += f"\n   ↳ {CHECK_ICONS.get(p.get('bank_check'), 'ℹ️')} <i>{H(p['bank_check_msg'])}</i>"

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
    flags = _flags(p)
    if flags:
        lines.append("🚩 <b>Alerts:</b>")
        for f in flags:
            lines.append(f"  • {H(f)}")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(running_totals_text(p.get("business_id"), p["day"], m))
    return "\n".join(lines)


def running_totals_text(business_id: int, day: str, m) -> str:
    """Today's Valid / Fraud / Waiting for the store, and per waiter."""
    s = db.summary(business_id=business_id, period_type="day", period_value=day)
    valid, fraud, waiting = s["valid"], s["fraud"], s["waiting"]
    lines = [
        "📊 <b>Today so far</b>",
        f"✅ <b>Valid: {m(valid['total'])}</b> ({valid['count']}) — counted in your total",
    ]
    if fraud["count"]:
        lines.append(f"🚨 Fraud: {fraud['count']} · {m(fraud['total'])} — not counted")
    if waiting["count"]:
        lines.append(f"⏳ Waiting: {waiting['count']} · {m(waiting['total'])} — not counted yet")
    if s["by_waiter"]:
        lines.append("\n👥 <b>By waiter</b>")
        for w in s["by_waiter"]:
            parts = [f"✅ {w['valid_count']} valid · {m(w['valid_total'])}"]
            if w["fraud_count"]:
                parts.append(f"🚨 {w['fraud_count']} fraud · {m(w['fraud_total'])}")
            if w["waiting_count"]:
                parts.append(f"⏳ {w['waiting_count']} waiting")
            lines.append(f"• <b>{H(w['name'] or str(w['waiter_id']))}:</b> " + "  ".join(parts))
    return "\n".join(lines)


async def report_outcome(bot, pid: int) -> None:
    """Tells the owner how a payment was sorted: a 🚨 fraud alert, or the receipt card (Valid / Waiting)."""
    p = db.get_payment(pid)
    if p["status"] == "rejected":
        await alert_fraud(bot, pid)
    else:
        await notify_business_owners(bot, p["business_id"], owner_payment_text(p), photo_path=p.get("photo_path"))


async def finish_checks(bot, pids: list[int], chat_id: int, msg_id: int, extras: dict, who: str,
                        business_id: int, footer: list[str] | None = None) -> None:
    """Background task: check the still-waiting entries with the bank, update the waiter's message, tell the owner."""
    footer = footer or []
    to_check = [pid for pid in pids if db.get_payment(pid)["status"] == "pending"]
    results = await asyncio.gather(*(verify.check_payment(pid) for pid in to_check), return_exceptions=True)
    for pid, res in zip(to_check, results):
        if isinstance(res, Exception):
            log.exception("Bank check crashed for #%s", pid, exc_info=res)
            db.update_payment(pid, bank_check="error", bank_check_msg="Bank check failed (internal error)")
        await report_outcome(bot, pid)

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

    # A store whose saved CBE account / name can't work: one short line, details in /mybusiness.
    warn = settings_warning_html(owned, short=True)
    warn = f"\n\n{warn}" if warn else ""
    if is_superadmin(u.id):
        await setup_owner_chat(ctx.bot, u.id)
        extra = f"\n\nYou also own <b>{H(owned['name'])}</b>.\n\n" + OWNER_HELP + warn if owned else ""
        await msg.reply_html(f"👋 Welcome, admin! Your ID: <code>{u.id}</code>\n\n" + ADMIN_HELP + extra,
                             reply_markup=dashboard_markup())
    elif owned:
        await setup_owner_chat(ctx.bot, u.id)
        await msg.reply_html(f"👋 Welcome, owner of <b>{H(owned['name'])}</b>!\n\n" + OWNER_HELP + warn,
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
    tamper_flags = info.get("tamper_flags", [])
    flags = banks.offline_flags(r, accounts=accounts, names=names) + tamper_flags
    if banks.receiver_ok(r, accounts=accounts, names=names) is False:
        flags.insert(0, FRAUD_FLAG)

    photo_rel = str(path.relative_to(config.PHOTOS_DIR))
    pid = db.add_payment(
        business_id=biz_id,
        waiter_id=u.id, day=day, kind="photo", status="pending",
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
    await _submit(ctx, msg, [pid], {pid: extra}, u.full_name, biz_id, tamper=bool(tamper_flags))


async def _submit(ctx: ContextTypes.DEFAULT_TYPE, msg, pids: list[int], extras: dict, who: str, biz_id: int,
                  footer: list[str] | None = None, tamper: bool = False, title: str = "Saved",
                  alert: bool = True) -> None:
    """Sorts freshly saved / updated entries: FRAUD at once when the receipt itself proves it (other receiver,
    used before, edited screenshot, fake link), else the bank check decides VALID or WAITING.
    Replies to the waiter and tells the owner."""
    footer = footer or []
    to_check = []
    for pid in pids:
        if verify.classify_offline(pid, tamper=tamper):
            await alert_fraud(ctx.bot, pid)
            continue
        p = db.get_payment(pid)
        if p["status"] != "pending":
            continue  # an owner corrected an already reviewed entry: nothing to decide
        if verify.apply_stored_credit(pid):
            await report_outcome(ctx.bot, pid)  # the owner's bank SMS already decided it: no bank call
            continue
        if alert:
            await alert_flags(ctx.bot, pid, _flags(p), who, biz_id)
        if config.BANK_CHECK and (p["tx_ref"] or p.get("receipt_url")):
            to_check.append(pid)
        else:
            await report_outcome(ctx.bot, pid)  # WAITING: nothing the bank can be asked about

    if len(pids) == 1 and not footer:
        text = entry_text(db.get_payment(pids[0]), extras.get(pids[0], []), bool(to_check), title=title)
    else:
        text = batch_text(pids, extras, bool(to_check), footer)
    sent = await msg.reply_html(text)
    if len(pids) == 1:
        p = db.get_payment(pids[0])
        db.update_payment(pids[0], chat_id=sent.chat_id, reply_msg_id=sent.message_id)
        if p["status"] == "pending" and p["amount"] is None:
            ctx.user_data["awaiting_amount"] = pids[0]
    if to_check:
        # The message lists every entry; only the waiting ones are looked up at the bank.
        start_checks(ctx, pids, sent, extras, who, biz_id, footer)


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
    # Same rules as a new receipt: a code used before is fraud, otherwise the bank decides.
    await _submit(ctx, msg, [pid], {}, u.full_name, biz_id, title="Updated", alert=False)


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

    # 0) The store OWNER forwards / pastes their bank's "money received" SMS -> it confirms receipts.
    #    Only an owner's SMS counts (a waiter could type a fake one): a waiter's text keeps the normal flow.
    owned = db.get_owner_business(u.id) if config.SMS_CONFIRM else None
    if owned:
        credit_sms = banks.parse_credit_sms(text)
        if credit_sms:
            res = await receive_credit(ctx.bot, owned, credit_sms, source="telegram", raw=text)
            await msg.reply_html(res["text"])
            return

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
    if not any(r.ref or r.url for r, _ in entries):   # a receipt link alone is enough to check
        await msg.reply_html("❓ I couldn't find a transaction code.\n\n" + WAITER_HELP)
        return

    pids, extras, footer = [], {}, []
    for r, raw in entries:
        if not (r.ref or r.url):
            footer.append(f"⏭ Skipped (no code): <code>{H(raw[:40])}</code>")
            continue
        if not r.bank:
            r.bank = banks.guess_bank_from_ref(r.ref)

        # Same rules as a photo: another receiver, a code used before or a fake link is fraud at once.
        flags = banks.offline_flags(r, accounts=accounts, names=names)
        if banks.receiver_ok(r, accounts=accounts, names=names) is False:
            flags.insert(0, FRAUD_FLAG)

        pid = db.add_payment(
            business_id=biz_id, waiter_id=u.id, kind="text", raw_text=raw,
            tx_ref=r.ref, amount=r.amount, status="pending",
        )
        verify.save_receipt_fields(pid, r, flags)
        pids.append(pid)

    if not pids and footer:
        await msg.reply_html("\n".join(footer))
        return
    await _submit(ctx, msg, pids, extras, u.full_name, biz_id, footer=footer)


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
    s = db.summary(rows=rows, business_id=biz_id, period_type="day", period_value=day)
    lines = [f"📋 <b>Your entries — {H(biz['name'])} ({day})</b>"]
    for r in rows[-40:]:
        flag = {"verified": "✅", "rejected": "🚨"}.get(r["status"], "⏳")
        line = (f"{flag} #{r['id']} {config.local_time(r['created_at'])} "
                f"<code>{H(r['tx_ref'] or '—')}</code> {config.money(r['amount'], curr)}")
        if r["status"] == "rejected":
            line += f" — {H(verify.fraud_reason_of(r))}"
        lines.append(line)
    lines.append(f"\n✅ Valid: <b>{config.money(s['valid']['total'], curr)}</b> ({s['valid']['count']})")
    if s["fraud"]["count"]:
        lines.append(f"🚨 Not accepted: {s['fraud']['count']}")
    if s["waiting"]["count"]:
        lines.append(f"⏳ Waiting: {s['waiting']['count']}")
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


def settings_warning_html(biz: dict | None, short: bool = False) -> str:
    """'⚠️ Please fix…' lines about the store's saved accounts / names ('' when all is fine).
    short=True: one line for /start and the nightly report."""
    if not biz:
        return ""
    if short:
        probs = store_accounts.short_problems(biz)
        return f"⚠️ <b>Account settings:</b> {H('; '.join(probs))} — see /mybusiness" if probs else ""
    probs = store_accounts.settings_problems(biz)
    if not probs:
        return ""
    return "⚠️ <b>Please fix your account settings</b>\n" + "\n".join(f"• {H(p)}" for p in probs)


@owner_only
async def cmd_mybusiness(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    biz = db.get_owner_business(update.effective_user.id)
    waiters = [w for w in db.get_waiters_for_business(biz["id"]) if w["active"]]
    split = store_accounts.split_accounts(biz["accounts"])
    if split["cbe"]:
        cbe = f"<code>{split['cbe']}</code>"
    elif split["bad_cbe"]:
        cbe = (f"⚠️ <code>{split['bad_cbe']}</code> has {len(split['bad_cbe'])} digits (needs 13) – "
               f"fix it: <code>/setcbe {store_accounts.CBE_EXAMPLE}</code>")
    else:
        cbe = f"not set – <code>/setcbe {store_accounts.CBE_EXAMPLE}</code>"
    tb = (f"<code>{split['telebirr']}</code>" if split["telebirr"]
          else f"not set – <code>/settelebirr {store_accounts.PHONE_EXAMPLE}</code>")
    other = (", ".join(f"<code>{a}</code>" for a in split["other"]) if split["other"]
             else "none – add them in the dashboard (Accounts tab)")
    names = H(biz["names"]) if biz["names"] else f"not set – <code>/setnames {store_accounts.NAME_EXAMPLE}</code>"
    warn = settings_warning_html(biz)
    text = (
        f"🏢 <b>{H(biz['name'])}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Waiters: <b>{len(waiters)}</b> (see /waiters)\n\n"
        f"🏦 <b>CBE account:</b> {cbe}\n"
        f"📱 <b>telebirr:</b> {tb}\n"
        f"🏛 <b>Other bank accounts:</b> {other}\n"
        f"👤 <b>Account holder name</b> (as printed on receipts): {names}\n\n"
        + (warn + "\n\n" if warn else "")
        + "Receipts paid to any other account are rejected as fraud and you get an alert."
    )
    await update.effective_message.reply_html(text)


@owner_only
async def cmd_setcbe(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    usage = f"Usage: <code>/setcbe {store_accounts.CBE_EXAMPLE}</code>"
    if not ctx.args:
        await update.effective_message.reply_html(
            "<b>Set your Commercial Bank of Ethiopia (CBE) account</b>\n\n"
            f"{usage}\n"
            "CBE account numbers have exactly 13 digits and start with 1 (see your CBE app or passbook)."
        )
        return
    acc, error = store_accounts.clean_cbe(" ".join(ctx.args))
    if error:
        await update.effective_message.reply_html(f"⚠️ {H(error)}\n\n{usage}")
        return

    split = store_accounts.split_accounts(biz["accounts"])
    # The new CBE account replaces the old one (and a mistyped one); telebirr and other banks are kept.
    db.update_business(biz["id"], accounts=store_accounts.join_accounts(acc, split["telebirr"], split["other"]))

    await update.effective_message.reply_html(
        f"✅ <b>CBE account saved</b>\n\n"
        f"• Store: <b>{H(biz['name'])}</b>\n"
        f"• CBE account: <code>{acc}</code>\n\n"
        f"CBE receipts are now confirmed with the bank automatically. CBE receipts paid to another account "
        f"will be rejected as fraud."
    )


@owner_only
async def cmd_settelebirr(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    usage = f"Usage: <code>/settelebirr {store_accounts.PHONE_EXAMPLE}</code>"
    if not ctx.args:
        await update.effective_message.reply_html(
            "<b>Set your telebirr number</b>\n\n"
            f"{usage}\n"
            "The phone number customers send money to: 09xxxxxxxx, 07xxxxxxxx or +2519xxxxxxxx."
        )
        return
    phone, error = store_accounts.clean_phone(" ".join(ctx.args))
    if error:
        await update.effective_message.reply_html(f"⚠️ {H(error)}\n\n{usage}")
        return
    split = store_accounts.split_accounts(biz["accounts"])
    # The new number replaces the old telebirr number; CBE and other bank accounts are kept.
    db.update_business(biz["id"], accounts=store_accounts.join_accounts(
        split["cbe"] or split["bad_cbe"], phone, split["other"]))

    await update.effective_message.reply_html(
        f"✅ <b>telebirr number saved</b>\n\n"
        f"• Store: <b>{H(biz['name'])}</b>\n"
        f"• telebirr: <code>{phone}</code>\n\n"
        f"telebirr payments to other numbers will be rejected as fraud."
    )


@owner_only
async def cmd_setnames(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    biz = get_active_business(u.id)
    if not biz:
        await update.effective_message.reply_text("No business configured.")
        return
    new_names = store_accounts.clean_names(" ".join(ctx.args or []))
    if not new_names:
        await update.effective_message.reply_html(
            "<b>Account holder name exactly as printed on receipts</b> "
            f"(e.g. {store_accounts.NAME_EXAMPLE})\n\n"
            f"Now saved: <code>{H(biz['names'] or 'nothing')}</code>\n\n"
            f"Usage: <code>/setnames {store_accounts.NAME_EXAMPLE}</code>\n"
            "This is the name of the person (or company) who owns the bank account — not the store's name. "
            "Several names: separate them with commas."
        )
        return
    db.update_business(biz["id"], names=new_names)
    warnings = store_accounts.name_warnings(new_names, biz["name"])
    await update.effective_message.reply_html(
        f"✅ Account holder name saved for <b>{H(biz['name'])}</b>:\n<code>{H(new_names)}</code>\n\n"
        + "".join(f"⚠️ {H(w)}\n" for w in warnings) + ("\n" if warnings else "")
        + "Receipts with a different receiver name will be rejected as fraud."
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


# ------------------------------------------------------------------ the owner's bank SMS confirms receipts
async def tell_waiter_sms_outcome(bot, p: dict) -> None:
    """The owner's bank SMS sorted a waiter's payment: update their receipt message and tell them."""
    if p.get("chat_id") and p.get("reply_msg_id"):
        try:
            await bot.edit_message_text(entry_text(p, [], False), chat_id=p["chat_id"],
                                        message_id=p["reply_msg_id"], parse_mode="HTML")
        except TelegramError as e:
            log.debug("Could not update message for #%s: %s", p["id"], e)
    text = f"🏦 <b>#{p['id']} checked with the owner's bank SMS</b>"
    if p.get("tx_ref"):
        text += f" (<code>{H(p['tx_ref'])}</code>)"
    text += "\n" + outcome_line(p)
    kwargs = {}
    if p.get("chat_id") and p.get("reply_msg_id"):
        kwargs["reply_parameters"] = ReplyParameters(message_id=p["reply_msg_id"], allow_sending_without_reply=True)
    try:
        await bot.send_message(p.get("chat_id") or p["waiter_id"], text, parse_mode="HTML", **kwargs)
    except TelegramError as e:
        log.info("Could not tell waiter %s about #%s: %s", p["waiter_id"], p["id"], e)


def _credit_match_text(p: dict | None, outcome: str | None, credit: dict, curr: str) -> str:
    """How a bank SMS relates to the store's receipts, for the owner."""
    if not p:
        payer = f" from {H(credit['payer'])}" if credit.get("payer") else ""
        return f"no receipt yet{payer} — I'll match it when a waiter sends it"
    who = H(p.get("waiter_name") or f"waiter {p['waiter_id']}")
    rec = f"receipt #{p['id']} from {who}"
    if outcome == "ok":
        if p["status"] == "verified":
            return f"matched {rec} ✅ Valid, added to your total"
        return f"matched {rec} — the bank SMS confirms it; tap Verify in the dashboard to count it"
    if outcome == "mismatch":
        return (f"{rec} says {config.money(p['amount'], curr)} 🚨 moved to Fraud "
                f"({H(verify.fraud_reason_of(p))})")
    if p["status"] == "verified":
        text = f"{rec} was already counted ✅"
        if p["amount"] is not None and credit.get("amount") is not None and abs(p["amount"] - credit["amount"]) > 0.009:
            text += f" — ⚠️ but it says {config.money(p['amount'], curr)}, please check it"
        return text
    if p["status"] == "rejected":
        return (f"{rec} is in your Fraud list ({H(verify.fraud_reason_of(p))}). If this SMS proves it is real, "
                f"open the dashboard and tap Verify")
    return f"{rec} is waiting for your check ({H(waiting_reason(p))})"


async def receive_credit(tgbot, biz: dict, r: banks.Receipt, source: str = "telegram", raw: str | None = None,
                         sender: str | None = None) -> dict:
    """Saves the owner's bank 'money received' SMS (forwarded in Telegram or sent by the phone to /sms/<token>)
    and lets it confirm the waiter's receipt with the same reference. The waiter and owner get the outcome.

    Returns {'stored': bool, 'reason': ..., 'payment_id': ..., 'outcome': ..., 'text': owner-facing HTML}."""
    curr = biz.get("currency") or config.CURRENCY
    if not r.ref:
        return {"stored": False, "reason": "no_ref",
                "text": f"🏦 This looks like a bank SMS for money received ({config.money(r.amount, curr)}), but I "
                        f"couldn't read its reference number, so it wasn't saved."}
    accounts, _ = verify.business_accounts(biz["id"])
    if banks.account_matches(r.receiver_account, accounts) is False:
        return {"stored": False, "reason": "wrong_account",
                "text": f"⚠️ <b>Bank SMS not saved:</b> it is for account <code>{H(r.receiver_account)}</code>, "
                        f"which is not one of your saved accounts (<code>{H(', '.join(accounts))}</code>). "
                        f"If that account is yours, add it with /setcbe or /settelebirr and send the SMS again."}
    credit, new = db.add_bank_credit(
        biz["id"], r.ref, r.amount, bank=r.bank, payer=r.payer, received_at=r.time.isoformat() if r.time else None,
        source=source, raw_text=raw, receiver_account=r.receiver_account, sender=sender)
    label = f"{config.money(credit['amount'], curr)} · <code>{H(credit['ref'])}</code>"
    if not new:
        p = db.get_payment(credit["payment_id"]) if credit.get("payment_id") else None
        tail = (f"it confirmed receipt #{p['id']} from {H(p.get('waiter_name') or str(p['waiter_id']))}" if p
                else "no receipt has used it yet")
        return {"stored": False, "reason": "repeat", "payment_id": p["id"] if p else None,
                "text": f"ℹ️ This bank SMS was already saved ({label}) — {tail}."}

    p, outcome = verify.match_credit(credit)
    if p and outcome in ("ok", "mismatch"):
        try:
            await report_outcome(tgbot, p["id"])
            await tell_waiter_sms_outcome(tgbot, p)
        except Exception:  # noqa: BLE001 - the SMS is saved and matched; a failed message mustn't undo that
            log.exception("Could not report the bank SMS result of #%s", p["id"])
    return {"stored": True, "reason": None, "credit_id": credit["id"], "payment_id": p["id"] if p else None,
            "outcome": outcome, "text": f"🏦 Bank SMS saved: {label} — {_credit_match_text(p, outcome, credit, curr)}"}


@owner_only
async def cmd_smslink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The store's secret webhook link for an SMS-forwarding app; '/smslink new' replaces it."""
    biz = db.get_owner_business(update.effective_user.id)
    fresh = bool(ctx.args) and ctx.args[0].lower() in ("new", "reset", "change")
    token = db.regenerate_sms_token(biz["id"]) if fresh else db.get_sms_token(biz["id"])
    if not config.WEBAPP_URL:
        await update.effective_message.reply_html(
            "⚠️ The bot's web address (WEBAPP_URL) isn't set, so there is no link yet.\n"
            "Meanwhile, just forward your bank's 'money received' SMS to me here.")
        return
    url = f"{config.WEBAPP_URL}/sms/{token}"
    text = ("🔁 <b>New link made — the old one no longer works.</b> Put the new one in the app.\n\n" if fresh else "")
    text += (
        f"📲 <b>Automatic bank SMS for {H(biz['name'])}</b>\n\n"
        "Your phone sends each 'money received' SMS from your bank to me, and the waiter's receipt with the "
        "same reference becomes ✅ Valid at once — also for telebirr and M-Pesa.\n\n"
        f"<b>Your link</b> (keep it secret):\n<code>{H(url)}</code>\n\n"
        "<b>Setup on the Android phone that gets the bank SMS</b>\n"
        "1. Install <b>SMS to URL Forwarder</b> from F-Droid.\n"
        "2. Add a rule. <b>Sender</b> = the bank's sender name exactly as shown in your SMS app "
        "(e.g. <code>127</code> for telebirr, <code>CBE</code>), or <code>*</code> for all SMS.\n"
        "3. <b>URL</b> = the link above. Keep the default body.\n"
        "4. Tap <b>Save</b>, then press <b>Test</b>.\n\n"
        "Only 'money received' SMS are used; other messages are ignored and not kept. "
        "You can also simply forward a bank SMS to me here.\n\n"
        "⚠️ Anyone with this link could send fake SMS — don't share it. "
        "<code>/smslink new</code> makes a new link (the old one stops working).")
    await update.effective_message.reply_html(text)


@owner_only
async def cmd_credits(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Money the bank SMS says arrived today (or another day) with no waiter receipt for it."""
    biz = db.get_owner_business(update.effective_user.id)
    ptype, day = parse_period_arg(ctx.args)
    if ptype != "day":
        await update.effective_message.reply_html("Usage: <code>/credits [today | yesterday | YYYY-MM-DD]</code>")
        return
    curr = biz.get("currency") or config.CURRENCY
    rows = db.unmatched_credits(biz["id"], day)
    if not rows:
        await update.effective_message.reply_html(
            f"✅ No money received on {day} without a receipt (from the bank SMS I got).\n"
            "<i>Forward your bank's SMS here or set up /smslink so I see every payment.</i>")
        return
    lines = [f"💸 <b>Money received without a receipt — {H(biz['name'])} ({day})</b>"]
    for c in rows:
        when = config.local_time(c["received_at"] or c["created_at"])
        line = f"• {when} <b>{config.money(c['amount'], curr)}</b> · <code>{H(c['ref'])}</code>"
        if c.get("bank"):
            line += f" · {H(c['bank'])}"
        if c.get("payer"):
            line += f" · {H(c['payer'])}"
        lines.append(line)
    total = round(sum(c["amount"] or 0 for c in rows), 2)
    lines.append(f"\nTotal: <b>{config.money(total, curr)}</b> ({len(rows)})")
    lines.append("<i>The bank got this money but no waiter sent a receipt for it.</i>")
    await update.effective_message.reply_html("\n".join(lines))


# ------------------------------------------------------------------ scheduled + setup
async def daily_report(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends nightly summary to owners of each active business."""
    for biz in db.list_businesses():
        s = db.summary(business_id=biz["id"], period_type="day", period_value=config.business_day())
        if s["count"] > 0:
            text = f"🌙 <b>End of Day Report — {H(biz['name'])}</b>\n\n" + reports.format_summary(s)
            warn = settings_warning_html(biz, short=True)
            if warn:
                text += "\n\n" + warn
            await notify_business_owners(ctx.bot, biz["id"], text, dashboard_markup())


# ------------------------------------------------------------------ automatic re-checks of WAITING payments
def recheck_candidates(now: datetime | None = None) -> list[dict]:
    """WAITING payments worth asking the bank about again: sent in the last RECHECK_HOURS, the last answer
    was 'no answer' (error) or 'can't check' while a code or receipt link exists, not asked in the last
    RECHECK_MIN_AGE_MINUTES, not a copy of another payment. Longest-unchecked first, at most RECHECK_LIMIT."""
    now = now or config.now_utc()
    since = (now - timedelta(hours=config.RECHECK_HOURS)).isoformat()
    asked_before = (now - timedelta(minutes=config.RECHECK_MIN_AGE_MINUTES)).isoformat()
    return db._query(
        "SELECT id FROM payments WHERE status='pending' AND deleted_at IS NULL AND duplicate_of IS NULL "
        "AND created_at >= ? AND COALESCE(checked_at, created_at) <= ? "
        "AND (bank_check='error' OR (bank_check='unsupported' AND (COALESCE(tx_ref, '') != '' "
        "     OR COALESCE(receipt_url, '') != ''))) "
        "ORDER BY COALESCE(checked_at, created_at), id LIMIT ?",
        (since, asked_before, config.RECHECK_LIMIT))


async def tell_waiter_outcome(bot, p: dict) -> None:
    """A waiting payment was sorted later: update the waiter's receipt message and tell them."""
    if p.get("chat_id") and p.get("reply_msg_id"):
        try:
            await bot.edit_message_text(entry_text(p, [], False), chat_id=p["chat_id"],
                                        message_id=p["reply_msg_id"], parse_mode="HTML")
        except TelegramError as e:
            log.debug("Could not update message for #%s: %s", p["id"], e)
    text = f"🔄 <b>#{p['id']} checked again with the bank</b>"
    if p.get("tx_ref"):
        text += f" (<code>{H(p['tx_ref'])}</code>)"
    text += "\n" + outcome_line(p)
    kwargs = {}
    if p.get("chat_id") and p.get("reply_msg_id"):
        kwargs["reply_parameters"] = ReplyParameters(message_id=p["reply_msg_id"], allow_sending_without_reply=True)
    try:
        await bot.send_message(p.get("chat_id") or p["waiter_id"], text, parse_mode="HTML", **kwargs)
    except TelegramError as e:
        log.info("Could not tell waiter %s about #%s: %s", p["waiter_id"], p["id"], e)


async def recheck_waiting(bot) -> dict:
    """One round of automatic re-checks (see recheck_candidates). Payments that become VALID or FRAUD are
    reported to the owner and the waiter like a fresh result; unchanged ones stay quiet.
    Returns {'checked': n, 'changed': [ids]}."""
    checked, changed = 0, []
    for row in recheck_candidates():
        pid = row["id"]
        p = db.get_payment(pid)
        if not p or p["status"] != "pending" or p.get("deleted_at"):
            continue  # sorted meanwhile (e.g. by the owner)
        try:
            await verify.check_payment(pid)
        except Exception:  # noqa: BLE001 - one bad payment must not stop the round
            log.exception("Re-check crashed for #%s", pid)
            db.update_payment(pid, checked_at=config.now_utc().isoformat())  # try the others first next time
            continue
        checked += 1
        p = db.get_payment(pid)
        if p["status"] == "pending":
            continue
        changed.append(pid)
        log.info("Re-check: #%s is now %s", pid, p["status"])
        try:
            await report_outcome(bot, pid)
            await tell_waiter_outcome(bot, p)
        except Exception:  # noqa: BLE001
            log.exception("Could not report the re-check result of #%s", pid)
    if checked:
        log.info("Re-checked %d waiting payment(s); %d sorted.", checked, len(changed))
    return {"checked": checked, "changed": changed}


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
    *([BotCommand("smslink", "Bank SMS auto-forward link"),
       BotCommand("credits", "Money received without a receipt")] if config.SMS_CONFIRM else []),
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
    if config.SMS_CONFIRM:
        app.add_handler(CommandHandler("smslink", cmd_smslink, private))
        app.add_handler(CommandHandler("credits", cmd_credits, private))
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
