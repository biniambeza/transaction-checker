"""Dashboard and management server for the Telegram Mini App (authenticated with Telegram initData)."""
import hashlib
import hmac
import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from aiohttp import web

import banks
import config
import db
import pdf_report
import reports
import store_accounts
import verify

log = logging.getLogger(__name__)
WEBAPP_DIR = config.BASE_DIR / "webapp"
BOT_KEY = web.AppKey("bot", object)
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_AUTH_AGE = 24 * 3600


def check_init_data(init_data: str) -> dict | None:
    """Validates Telegram Mini App initData (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)."""
    if not init_data:
        return None
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = data.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None
    if time.time() - int(data.get("auth_date", "0")) > MAX_AUTH_AGE:
        return None
    try:
        return json.loads(data.get("user", "{}"))
    except ValueError:
        return None


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path.startswith("/api/"):
        init_data = request.headers.get("X-Telegram-Init-Data") or request.query.get("auth", "")
        user = check_init_data(init_data)
        if not user:
            raise web.HTTPUnauthorized(text="Open this dashboard from the Telegram bot (invalid authentication).")
        uid = user.get("id")
        is_admin = db.is_superadmin(uid)
        owned_biz = db.get_user_owned_businesses(uid)
        waiter_biz = db.get_waiter_businesses(uid)
        if is_admin:
            role = "superadmin"
        elif owned_biz:
            role = "owner"
        elif waiter_biz:
            role = "waiter"
        else:
            role = "guest"

        request["user"] = user
        request["role"] = role
    return await handler(request)


def get_req_business(request: web.Request, required_owner: bool = False) -> dict:
    uid = request["user"]["id"]
    is_admin = db.is_superadmin(uid)

    bid_str = request.query.get("business_id") or request.match_info.get("id")
    if bid_str and str(bid_str).isdigit():
        # Explicit business requested: grant access to it or refuse, never fall back to another store
        bid = int(bid_str)
        biz = db.get_business(bid)
        if not biz:
            raise web.HTTPNotFound(text="Business not found")
        if is_admin or db.is_business_owner(bid, uid):
            return biz
        if not required_owner and any(wb["id"] == bid for wb in db.get_waiter_businesses(uid)):
            return biz
        raise web.HTTPForbidden(text="You do not have access to this store.")

    owned = db.get_user_owned_businesses(uid)
    if owned:
        return owned[0]
    if is_admin:
        all_b = db.list_businesses()
        if all_b:
            return all_b[0]
    if not required_owner:
        waiter_b = db.get_waiter_businesses(uid)
        if waiter_b:
            return waiter_b[0]
    raise web.HTTPForbidden(text="No accessible store found for your account.")


def _str(body: dict, key: str) -> str:
    """Stripped string value from a JSON body; numbers are stringified, other non-strings become ''."""
    val = body.get(key) if isinstance(body, dict) else None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        val = str(val)
    return val.strip() if isinstance(val, str) else ""


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid request payload")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Invalid request payload")
    return body


def _day(request: web.Request) -> str:
    day = request.match_info["day"]
    if not DAY_RE.fullmatch(day):
        raise web.HTTPBadRequest(text="Bad date")
    return day


def _split_accounts(accounts_str: str) -> dict:
    """{'cbe', 'telebirr', 'other': [...], 'bad_cbe', 'raw'} for the dashboard's Accounts form."""
    return store_accounts.split_accounts(accounts_str)


def _settings_error(message: str, field: str) -> web.HTTPBadRequest:
    """400 whose JSON names the form field that is wrong (the dashboard shows the message under it)."""
    return web.HTTPBadRequest(text=json.dumps({"error": message, "field": field}), content_type="application/json")


def _serialize(p: dict) -> dict:
    return {
        "id": p["id"],
        "business_id": p.get("business_id"),
        "business_name": p.get("business_name"),
        "day": p["day"],
        "time": config.local_time(p["created_at"]),
        "waiter": p.get("waiter_name") or f"Cashier {p['waiter_id']}",
        "waiter_id": p["waiter_id"],
        "kind": p["kind"],
        "has_photo": bool(p["photo_path"]),
        "qr_data": p["qr_data"],
        "raw_text": p["raw_text"],
        "ocr_text": (p["ocr_text"] or "")[:1500] or None,
        "tx_ref": p["tx_ref"],
        "amount": p["amount"],
        "status": p["status"],
        # Why it is in the fraud list (only for rejected payments); older rows fall back to flags / bank message.
        "fraud_reason": reports.fraud_reason(p) if p["status"] == "rejected" else None,
        "duplicate_of": p["duplicate_of"],
        "note": p["note"],
        "bank": p.get("bank"),
        "receipt_url": p.get("receipt_url"),
        "payer": p.get("payer"),
        "receiver": p.get("receiver"),
        "receiver_account": p.get("receiver_account"),
        "receipt_time": config.local_datetime(p["receipt_time"]) if p.get("receipt_time") else None,
        "flags": [f for f in (p.get("flags") or "").split("; ") if f],
        "bank_check": p.get("bank_check"),
        "bank_check_msg": p.get("bank_check_msg"),
        "problem": db.has_problem(p),
    }


# ------------------------------------------------------------------ views & endpoints
async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEBAPP_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def api_me(request: web.Request) -> web.Response:
    uid = request["user"]["id"]
    is_admin = db.is_superadmin(uid)
    user_row = db.get_user(uid)
    return web.json_response({
        "user_id": uid,
        "name": user_row["name"] if user_row else request["user"].get("first_name", "User"),
        "role": request["role"],
        "is_superadmin": is_admin,
        # Admin can view every store; an owner has one store; a waiter works at one store.
        "owned_businesses": db.list_businesses() if is_admin else db.get_user_owned_businesses(uid),
        "waiter_businesses": db.get_waiter_businesses(uid),
    })


def _resolve_tg_id(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    if value.startswith("@"):
        u = db.get_user_by_username(value)
        if u:
            return u["tg_id"]
    return None


def _owner_conflict(tg_id: int, business_id: int | None = None) -> str | None:
    """Why this person can't own a store (each owner has exactly one store), or None."""
    owned = db.get_owner_business(tg_id)
    if owned and owned["id"] != business_id:
        return f"That person already owns {owned['name']}."
    waiter_at = db.get_waiter_business(tg_id)
    if waiter_at:
        return f"That person is a waiter at {waiter_at['name']}. Their owner must remove them first."
    return None


async def _send(request: web.Request, chat_id: int, text: str) -> None:
    bot = request.app.get(BOT_KEY)
    if not bot:
        return
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception:
        pass


async def api_businesses(request: web.Request) -> web.Response:
    uid = request["user"]["id"]
    is_admin = db.is_superadmin(uid)
    businesses = db.list_all_businesses_with_details() if is_admin else db.get_user_owned_businesses(uid)
    return web.json_response({
        "businesses": businesses,
        "is_superadmin": is_admin
    })


async def api_platform_stats(request: web.Request) -> web.Response:
    uid = request["user"]["id"]
    if not db.is_superadmin(uid):
        raise web.HTTPForbidden(text="Only bot owner can view platform stats")
    return web.json_response(db.get_platform_stats())


async def api_update_business(request: web.Request) -> web.Response:
    """Admin renames a store, opens/closes it, or changes its owner."""
    uid = request["user"]["id"]
    if not db.is_superadmin(uid):
        raise web.HTTPForbidden(text="Only the admin can change stores")

    bid = int(request.match_info["id"])
    biz = db.get_business(bid)
    if not biz:
        raise web.HTTPNotFound(text="Business not found")
    body = await _json_body(request)

    owner_str = _str(body, "owner_id")
    new_owner = None
    if owner_str:
        new_owner = _resolve_tg_id(owner_str)
        if not new_owner:
            raise web.HTTPBadRequest(text="Enter the owner's numeric Telegram ID.")
        conflict = _owner_conflict(new_owner, bid)
        if conflict:
            raise web.HTTPBadRequest(text=conflict)

    updates = {}
    if _str(body, "name"):
        updates["name"] = _str(body, "name")
    if "active" in body:
        updates["active"] = 1 if body["active"] else 0
    if updates:
        db.update_business(bid, **updates)

    if new_owner and not db.is_business_owner_strict(bid, new_owner):
        db.set_business_owner(bid, new_owner)
        await _send(request, new_owner, f"🎉 <b>You are now the owner of {html.escape(biz['name'])}!</b>\n"
                                        f"Send /start to the bot to see what you can do.")

    return web.json_response({"ok": True, "business": db.get_business(bid)})


async def api_delete_business(request: web.Request) -> web.Response:
    """Admin closes a store (records are kept)."""
    uid = request["user"]["id"]
    if not db.is_superadmin(uid):
        raise web.HTTPForbidden(text="Only the admin can remove stores")
    bid = int(request.match_info["id"])
    db.delete_business(bid)
    return web.json_response({"ok": True, "message": "Business deactivated"})


async def api_create_business(request: web.Request) -> web.Response:
    """Admin registers a business owner and their store."""
    uid = request["user"]["id"]
    if not db.is_superadmin(uid):
        raise web.HTTPForbidden(text="Only the admin can register business owners")

    body = await _json_body(request)
    name = _str(body, "name")
    if not name:
        raise web.HTTPBadRequest(text="Business name is required")
    owner_id = _resolve_tg_id(_str(body, "owner_id"))
    if not owner_id:
        raise web.HTTPBadRequest(text="Enter the owner's numeric Telegram ID (they get it by sending /start to the bot).")
    conflict = _owner_conflict(owner_id)
    if conflict:
        raise web.HTTPBadRequest(text=conflict)

    accounts, names = _accounts_from_form(body, {})

    bid = db.create_business(name=name, accounts=accounts, names=names or "")
    db.add_business_owner(bid, owner_id)
    known = db.get_user(owner_id)
    db.upsert_user(owner_id, known["name"] if known else f"Owner {owner_id}",
                   known["username"] if known else None, "owner")
    await _send(request, owner_id,
                f"🎉 <b>You are now the owner of {html.escape(name)}!</b>\n\n"
                f"Send /start to the bot to see how to set your payment accounts and add your waiters.")
    return web.json_response({"ok": True, "business": db.get_business(bid)})


def _accounts_from_form(body: dict, current: dict) -> tuple[str, str | None]:
    """Validated (accounts list, names) from the Accounts form; raises a 400 naming the wrong field.

    cbe / telebirr replace the saved ones (empty = remove). 'other' (other banks' accounts, comma separated)
    replaces the saved ones when sent; older dashboards that don't send it keep them. names is None when
    the form didn't send it."""
    cbe = telebirr = ""
    if _str(body, "cbe"):
        cbe, err = store_accounts.clean_cbe(_str(body, "cbe"))
        if err:
            raise _settings_error(err, "cbe")
    if _str(body, "telebirr"):
        telebirr, err = store_accounts.clean_phone(_str(body, "telebirr"))
        if err:
            raise _settings_error(err, "telebirr")
    if "other" in body:
        raw = body["other"]
        raw = ",".join(str(x) for x in raw) if isinstance(raw, list) else _str(body, "other")
        other, err = store_accounts.clean_other(raw)
        if err:
            raise _settings_error(err, "other")
    else:
        other = list(current.get("other") or [])
    names = store_accounts.clean_names(_str(body, "names")) if "names" in body else None
    return store_accounts.join_accounts(cbe, telebirr, other), names


def _accounts_info(biz: dict) -> dict:
    """The Accounts form's saved values plus plain-words problems with them (bad CBE number, no name…)."""
    info = _split_accounts(biz.get("accounts"))
    info["problems"] = store_accounts.settings_problems(biz)
    return info


async def api_business_settings(request: web.Request) -> web.Response:
    """Store owner saves their CBE, telebirr, other bank accounts and account holder names (WebApp form).
    Wrong numbers are refused with a 400 {'error', 'field'}; doubtful names are saved with a warning."""
    biz = get_req_business(request, required_owner=True)
    body = await _json_body(request)
    accounts, names = _accounts_from_form(body, _split_accounts(biz["accounts"]))

    updates = {"accounts": accounts}
    if names is not None:
        updates["names"] = names
    db.update_business(biz["id"], **updates)

    updated_biz = db.get_business(biz["id"])
    return web.json_response({
        "ok": True,
        "business": updated_biz,
        "accounts_split": _accounts_info(updated_biz),
        "warnings": store_accounts.name_warnings(updated_biz["names"], updated_biz["name"]),
    })


async def api_business_waiters(request: web.Request) -> web.Response:
    """Lists registered and pending cashiers for the business."""
    biz = get_req_business(request, required_owner=True)
    waiters = db.get_waiters_for_business(biz["id"])
    return web.json_response({
        "waiters": waiters,
        "business": biz
    })


async def api_add_waiter(request: web.Request) -> web.Response:
    """Store owner registers a waiter by Telegram ID."""
    biz = get_req_business(request, required_owner=True)
    body = await _json_body(request)

    target_id = _resolve_tg_id(_str(body, "tg_id"))
    if not target_id:
        raise web.HTTPBadRequest(text="Enter the waiter's numeric Telegram ID (they get it by sending /start to the bot).")
    if db.is_superadmin(target_id) or db.get_owner_business(target_id):
        raise web.HTTPBadRequest(text="That person is a business owner or the admin, so they can't be a waiter.")
    other = db.get_waiter_business(target_id)
    if other and other["id"] != biz["id"]:
        raise web.HTTPBadRequest(text="That person is already a waiter at another store. They must be removed there first.")

    known = db.get_user(target_id)
    name = _str(body, "counter_name") or (known["name"] if known else f"Waiter {target_id}")
    db.upsert_user(target_id, known["name"] if known else name, known["username"] if known else None, "waiter")
    db.add_waiter_to_business(biz["id"], target_id, name, active=1)
    await _send(request, target_id,
                f"🎉 <b>You are now a waiter at {html.escape(biz['name'])}!</b>\n\n"
                f"Send customer payment photos here. Send /help for details.")
    return web.json_response({"ok": True, "waiters": db.get_waiters_for_business(biz["id"])})


async def api_delete_waiter(request: web.Request) -> web.Response:
    biz = get_req_business(request, required_owner=True)
    wid = int(request.match_info["wid"])
    if db.remove_waiter_from_business(biz["id"], wid):
        await _send(request, wid, f"ℹ️ You are no longer a waiter at {html.escape(biz['name'])}.")
    return web.json_response({"ok": True, "waiters": db.get_waiters_for_business(biz["id"])})


async def api_report_data(request: web.Request) -> web.Response:
    biz = get_req_business(request)
    uid = request["user"]["id"]
    is_owner = db.is_business_owner(biz["id"], uid)
    period_type = request.query.get("period_type", "day").lower()
    if period_type not in ("day", "month", "year"):
        period_type = "day"

    period_val = request.query.get("period_value", "").strip()
    if not period_val:
        today = config.business_day()
        if period_type == "day":
            period_val = today
        elif period_type == "month":
            period_val = today[:7]
        else:
            period_val = today[:4]

    rows = db.payments_for_period(biz["id"], period_type, period_val)

    # Cashier of this store: strictly show ONLY this cashier's sent money amounts
    if not is_owner:
        rows = [r for r in rows if r.get("waiter_id") == uid]
        summary = db.summary(business_id=biz["id"], period_type=period_type, period_value=period_val, rows=rows)
        summary["by_waiter"] = []
        summary["by_bank"] = []
        summary["by_customer"] = []
        summary["bank_total"] = None
        summary["difference"] = None
    else:
        summary = db.summary(business_id=biz["id"], period_type=period_type, period_value=period_val, rows=rows)

    return web.json_response({
        "business": biz,
        "accounts_split": _accounts_info(biz) if is_owner else {},
        "currency": biz.get("currency") or config.CURRENCY,
        "period_type": period_type,
        "period_value": period_val,
        "summary": summary,
        "payments": [_serialize(p) for p in rows],
        "recent_periods": {
            "days": db.recent_days(biz["id"]),
            "months": db.recent_months(biz["id"]),
            "years": db.recent_years(biz["id"]),
        } if is_owner else {"days": [], "months": [], "years": []}
    })


async def api_pdf(request: web.Request) -> web.Response:
    biz = get_req_business(request, required_owner=True)
    period_type = request.query.get("period_type", "day").lower()
    if period_type not in ("day", "month", "year"):
        period_type = "day"

    period_val = request.query.get("period_value", "").strip()
    if not period_val:
        today = config.business_day()
        period_val = today if period_type == "day" else (today[:7] if period_type == "month" else today[:4])

    rows = db.payments_for_period(biz["id"], period_type, period_val)
    summary = db.summary(business_id=biz["id"], period_type=period_type, period_value=period_val, rows=rows)
    title = f"{period_type.capitalize()} Report — {period_val}"

    pdf_bytes = await pdf_report.generate_pdf(biz, summary, rows, title)
    filename = f"report_{biz['code']}_{period_val}.pdf"
    return web.Response(
        body=pdf_bytes,
        content_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


async def api_days(request: web.Request) -> web.Response:
    biz = get_req_business(request)
    return web.json_response({
        "today": config.business_day(),
        "days": db.recent_days(biz["id"]),
        "currency": biz.get("currency") or config.CURRENCY
    })


async def api_day(request: web.Request) -> web.Response:
    biz = get_req_business(request)
    uid = request["user"]["id"]
    day = _day(request)
    rows = db.payments_for_period(biz["id"], "day", day)
    if db.is_business_owner(biz["id"], uid):
        summary = db.summary(business_id=biz["id"], period_type="day", period_value=day, rows=rows)
    else:
        # Cashier: only their own submissions, no store-wide breakdowns
        rows = [r for r in rows if r.get("waiter_id") == uid]
        summary = db.summary(business_id=biz["id"], period_type="day", period_value=day, rows=rows)
        summary["by_waiter"] = []
        summary["by_bank"] = []
        summary["by_customer"] = []
        summary["bank_total"] = None
        summary["difference"] = None
    return web.json_response({
        "summary": summary,
        "payments": [_serialize(p) for p in rows]
    })


async def api_update_payment(request: web.Request) -> web.Response:
    pid = int(request.match_info["pid"])
    p = db.get_payment(pid)
    if not p or p.get("deleted_at"):
        raise web.HTTPNotFound(text="No such entry")

    uid = request["user"]["id"]
    bid = p.get("business_id")
    if not (db.is_superadmin(uid) or (bid is not None and db.is_business_owner(bid, uid))):
        raise web.HTTPForbidden(text="Not authorized to edit this payment")

    body = await _json_body(request)
    changes = {}
    if "status" in body:
        if body["status"] not in ("pending", "verified", "rejected"):
            raise web.HTTPBadRequest(text="Bad status")
        changes["status"] = body["status"]
        changes["reviewed_at"] = config.now_utc().isoformat()
        if body["status"] == "rejected":
            # Owner's own words if given; otherwise keep a reason already stored (e.g. by the bot).
            reason = (_str(body, "reason") or _str(body, "fraud_reason"))[:300]
            if reason or not p.get("fraud_reason") or p["status"] != "rejected":
                changes["fraud_reason"] = reason or "Rejected by owner"
        else:
            changes["fraud_reason"] = None  # valid or back to waiting: no longer in the fraud list
    if "amount" in body:
        amount = body["amount"]
        if amount in (None, ""):
            changes["amount"] = None
        else:
            try:
                changes["amount"] = round(float(amount), 2)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="Bad amount")
    if "tx_ref" in body:
        ref = str(body["tx_ref"] or "").strip().upper() or None
        if ref != p["tx_ref"]:
            changes.update(bank_check=None, bank_check_msg=None)
            if not p.get("bank"):
                changes["bank"] = banks.guess_bank_from_ref(ref)
        changes["tx_ref"] = ref
        dup, _ = db.find_duplicate(ref, pid, p.get("business_id")) if ref else (None, True)
        changes["duplicate_of"] = dup["id"] if dup else None
    if body.get("clear_duplicate"):
        changes["duplicate_of"] = None
    db.update_payment(pid, **changes)
    return web.json_response(_serialize(db.get_payment(pid)))


async def api_bank_check(request: web.Request) -> web.Response:
    pid = int(request.match_info["pid"])
    p = db.get_payment(pid)
    if not p or p.get("deleted_at"):
        raise web.HTTPNotFound(text="No such entry")
    uid = request["user"]["id"]
    bid = p.get("business_id")
    if not (db.is_superadmin(uid) or (bid is not None and db.is_business_owner(bid, uid))):
        raise web.HTTPForbidden(text="Not authorized")
    await verify.check_payment(pid)
    return web.json_response(_serialize(db.get_payment(pid)))


async def api_verify_all(request: web.Request) -> web.Response:
    biz = get_req_business(request, required_owner=True)
    day = _day(request)
    return web.json_response({"updated": db.verify_all_pending(day, business_id=biz["id"])})


async def api_bank_total(request: web.Request) -> web.Response:
    biz = get_req_business(request, required_owner=True)
    day = _day(request)
    body = await _json_body(request)
    value = body.get("bank_total")
    try:
        total = None if value in (None, "") else round(float(value), 2)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Bad amount")
    db.set_bank_total(biz["id"], day, total)
    return web.json_response(db.summary(business_id=biz["id"], period_type="day", period_value=day))


async def api_export(request: web.Request) -> web.Response:
    biz = get_req_business(request, required_owner=True)
    day = _day(request)
    bot = request.app[BOT_KEY]
    csv_bytes = reports.csv_bytes(day, business_id=biz["id"], period_type="day")
    await bot.send_document(
        request["user"]["id"],
        document=csv_bytes,
        filename=f"payments_{biz['code']}_{day}.csv",
        caption=f"Payments {biz['name']} ({day})"
    )
    return web.json_response({"ok": True})


async def api_photo(request: web.Request) -> web.FileResponse:
    p = db.get_payment(int(request.match_info["pid"]))
    if not p or not p["photo_path"]:
        raise web.HTTPNotFound()
    uid = request["user"]["id"]
    bid = p.get("business_id")
    if not (db.is_superadmin(uid) or p["waiter_id"] == uid
            or (bid is not None and db.is_business_owner(bid, uid))):
        raise web.HTTPNotFound()
    path = (config.PHOTOS_DIR / p["photo_path"]).resolve()
    if config.PHOTOS_DIR.resolve() not in path.parents:
        raise web.HTTPNotFound()
    if not path.exists() and p.get("photo_file_id"):
        # Disk was wiped (e.g. Render free restart): fetch the photo from Telegram again.
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tg_file = await request.app[BOT_KEY].get_file(p["photo_file_id"])
            await tg_file.download_to_drive(path)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not re-download photo for #%s: %s", p["id"], e)
    if not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------------ bank SMS webhook (/sms/<store secret>)
# An SMS-forwarding app on the owner's phone (e.g. "SMS to URL Forwarder") posts each SMS here. Not under
# /api/, so no Telegram login: the secret in the link is the password. Apps differ, so the body may be JSON,
# form fields or plain text. Anything but a bad link gets HTTP 200, or the app retries the same SMS forever.
SMS_MAX_BYTES = 8 * 1024
SMS_RATE_LIMIT = 30            # SMS per store per SMS_RATE_WINDOW seconds
SMS_RATE_WINDOW = 60.0
SMS_TEXT_KEYS = ("text", "message", "body", "msg", "content", "sms")
SMS_SENDER_KEYS = ("from", "sender", "phone", "address", "number")
SMS_TIME_KEYS = ("receivedstamp", "sentstamp", "timestamp", "received_at", "receivedat", "sent_at", "sentat",
                 "time", "date")
_FORM_BODY_RE = re.compile(r"[^\s=&]+=[^&\s]*(?:&[^\s=&]+=[^&\s]*)*")
_sms_hits: dict[int, list[float]] = {}


def _sms_rate_ok(business_id: int) -> bool:
    now = time.monotonic()
    hits = [t for t in _sms_hits.get(business_id, []) if now - t < SMS_RATE_WINDOW]
    ok = len(hits) < SMS_RATE_LIMIT
    if ok:
        hits.append(now)
    _sms_hits[business_id] = hits
    return ok


def _sms_pick(fields: dict, keys: tuple) -> str:
    low = {str(k).lower(): v for k, v in fields.items()}
    for k in keys:
        v = low.get(k)
        if v is None or isinstance(v, (dict, list, bool)):
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def sms_fields(raw: bytes, content_type: str = "", extra: dict | None = None) -> tuple[str, str, str]:
    """(text, sender, timestamp) from a forwarded-SMS request body: JSON (also one level nested, or a list),
    form-encoded, or the plain SMS text. `extra` (query string / multipart fields) fills what the body lacks."""
    body = raw.decode("utf-8", "replace").strip()
    ct = (content_type or "").lower()
    fields: dict = {}
    structured = False
    if "json" in ct or body[:1] in ("{", "["):
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, list):
            data = next((x for x in data if isinstance(x, dict)), None)
        if isinstance(data, dict):
            structured = True
            fields = dict(data)
            for v in data.values():          # e.g. {"data": {"from": …, "text": …}}
                if isinstance(v, dict):
                    for k2, v2 in v.items():
                        fields.setdefault(k2, v2)
    if not structured and body and ("form-urlencoded" in ct or _FORM_BODY_RE.fullmatch(body)):
        fields = dict(parse_qsl(body, keep_blank_values=True))
        structured = bool(fields)
    for k, v in (extra or {}).items():
        fields.setdefault(k, v)
    text = _sms_pick(fields, SMS_TEXT_KEYS)
    if not text and not structured:
        text = body
    return text, _sms_pick(fields, SMS_SENDER_KEYS), _sms_pick(fields, SMS_TIME_KEYS)


def sms_stamp(value: str | None):
    """Phone timestamp -> aware datetime: epoch milliseconds / seconds (as text or number) or an ISO date."""
    s = (value or "").strip()
    if re.fullmatch(r"\d{9,13}(?:\.\d+)?", s):
        n = float(s)
        if n > 1e11:
            n /= 1000.0
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return banks.parse_time(s) if s else None


async def sms_webhook(request: web.Request) -> web.Response:
    if not config.SMS_CONFIRM:
        raise web.HTTPNotFound(text="Bank SMS confirmation is turned off")
    biz = db.business_by_sms_token(request.match_info.get("token"))
    if not biz:
        raise web.HTTPNotFound(text="Unknown link")
    if not _sms_rate_ok(biz["id"]):
        # The app retries later, so nothing is lost.
        return web.json_response({"ok": False, "error": "too many requests"}, status=429)
    skipped = {"ok": True, "stored": False}
    if request.content_length is not None and request.content_length > SMS_MAX_BYTES:
        return web.json_response({**skipped, "reason": "too_large"})
    extra = {k: v for k, v in request.query.items()}
    raw = b""
    if request.content_type.startswith("multipart/"):
        if request.content_length is None:
            return web.json_response({**skipped, "reason": "too_large"})
        form = await request.post()
        extra.update({k: v for k, v in form.items() if isinstance(v, str)})
    else:
        raw = await request.content.read(SMS_MAX_BYTES + 1)
        if len(raw) > SMS_MAX_BYTES:
            return web.json_response({**skipped, "reason": "too_large"})
    text, sender, stamp = sms_fields(raw, request.content_type, extra)
    r = banks.parse_credit_sms(text) if text else None
    if not r:
        return web.json_response({**skipped, "reason": "not_a_credit"})   # other SMS are not kept
    when = sms_stamp(stamp)
    if when:
        r.time = when       # the phone's own receive time
    import bot as botmod    # local import: bot.py doesn't need the web server
    tgbot = request.app.get(BOT_KEY)
    res = await botmod.receive_credit(tgbot, biz, r, source="webhook", raw=text[:2000], sender=sender[:64] or None)
    log.info("Bank SMS webhook for store %s: stored=%s reason=%s payment=%s", biz["id"], res["stored"],
             res.get("reason"), res.get("payment_id"))
    if res.get("reason") == "wrong_account" and tgbot:
        await botmod.notify_business_owners(tgbot, biz["id"], "📲 From your phone's SMS forwarding:\n" + res["text"])
    return web.json_response({"ok": True, "stored": res["stored"], "reason": res.get("reason"),
                              "payment_id": res.get("payment_id"), "outcome": res.get("outcome")})


async def start_web(bot) -> web.AppRunner:
    app = web.Application(middlewares=[auth_middleware])
    app[BOT_KEY] = bot
    app.add_routes([
        web.get("/", index),
        web.post("/sms/{token}", sms_webhook),
        web.get("/api/me", api_me),
        web.get("/api/businesses", api_businesses),
        web.post("/api/businesses", api_create_business),
        web.put("/api/business/{id:\\d+}", api_update_business),
        web.delete("/api/business/{id:\\d+}", api_delete_business),
        web.get("/api/platform/stats", api_platform_stats),
        web.put("/api/business/{id}/settings", api_business_settings),
        web.get("/api/business/{id}/waiters", api_business_waiters),
        web.post("/api/business/{id}/waiters", api_add_waiter),
        web.delete("/api/business/{id}/waiters/{wid:\\d+}", api_delete_waiter),
        web.get("/api/report-data", api_report_data),
        web.get("/api/pdf", api_pdf),
        web.get("/api/days", api_days),
        web.get("/api/day/{day}", api_day),
        web.post("/api/day/{day}/verify-all", api_verify_all),
        web.put("/api/day/{day}/bank", api_bank_total),
        web.post("/api/day/{day}/export", api_export),
        web.patch("/api/payments/{pid:\\d+}", api_update_payment),
        web.post("/api/payments/{pid:\\d+}/check", api_bank_check),
        web.get("/api/photo/{pid:\\d+}", api_photo),
    ])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, config.WEB_HOST, config.WEB_PORT).start()
    log.info("Dashboard listening on http://%s:%s (public URL: %s)", config.WEB_HOST, config.WEB_PORT,
             config.WEBAPP_URL or "not set")
    return runner
