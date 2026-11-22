"""Runs the checks for a saved payment and sorts it into one of three lists (used by the bot and the dashboard).

    VALID   status 'verified' - bank confirmed, paid to the owner's account, not used before. Counted.
    FRAUD   status 'rejected' - with a short plain reason in fraud_reason. Not counted.
    WAITING status 'pending'  - nothing proves it real or fake yet (no code, bank unreachable…). Not counted.

Only PENDING payments are ever moved: an owner's manual Verify / Reject is never overturned by a re-check.
"""
import re
from datetime import datetime

import banks
import config
import db

REASON_NOT_FOUND = "Bank has no transaction with this reference"
REASON_TAMPER = "Code on the screen doesn't match the QR code (edited screenshot)"
REASON_BY_OWNER = "Rejected by the owner"

_TAMPER_RE = re.compile(r"tamper", re.I)
_SUSPICIOUS_LINK_RE = re.compile(r"Suspicious QR link \(([^)]*)\)", re.I)


def receipt_from_payment(p: dict) -> banks.Receipt:
    r = banks.from_url(p["receipt_url"]) if p.get("receipt_url") else None
    base = banks.Receipt(
        bank=p.get("bank"), ref=p.get("tx_ref"), amount=p.get("amount"), payer=p.get("payer"),
        receiver=p.get("receiver"), receiver_account=p.get("receiver_account"),
        time=datetime.fromisoformat(p["receipt_time"]) if p.get("receipt_time") else None,
        url=p.get("receipt_url"),
    )
    return base.merge(r)


def save_receipt_fields(pid: int, r: banks.Receipt, flags: list[str]) -> None:
    db.update_payment(
        pid, bank=r.bank, receipt_url=r.url, payer=r.payer, receiver=r.receiver,
        receiver_account=r.receiver_account, receipt_time=r.time.isoformat() if r.time else None,
        flags="; ".join(flags) or None,
    )


def _split_flags(flags: str | None) -> list[str]:
    return [f.strip() for f in (flags or "").split(";") if f.strip()]


def _merge_flags(existing: str | None, new: list[str]) -> str | None:
    """Adds flags to the stored '; '-separated flags string, without duplicates."""
    flags = _split_flags(existing)
    for f in new:
        if f and f not in flags:
            flags.append(f)
    return "; ".join(flags) or None


def business_accounts(business_id: int | None) -> tuple[list[str] | None, list[str] | None]:
    """The owner's saved accounts and account-holder names (None when the store is unknown)."""
    biz = db.get_business(business_id) if business_id else None
    if not biz:
        return None, None
    accounts = [a.strip() for a in (biz["accounts"] or "").split(",") if a.strip()]
    names = [n.strip() for n in (biz["names"] or "").split(",") if n.strip()]
    return accounts, names


# ------------------------------------------------------------------ fraud reasons (plain English)
def receiver_reason(r: banks.Receipt) -> str:
    return f"Paid to a different account: {banks.receiver_label(r)}"


def duplicate_reason(dup: dict, same_biz: bool) -> str:
    if not same_biz:
        return f"Receipt already used at another store (#{dup['id']})"
    who = dup.get("waiter_name") or "another waiter"
    try:
        when = config.local_datetime(dup["created_at"])
    except (KeyError, TypeError, ValueError):
        when = dup.get("day") or "an earlier day"
    return f"Receipt already used: #{dup['id']} by {who} on {when}"


def find_earlier_duplicate(pid: int, ref: str | None, url: str | None,
                           business_id: int | None) -> tuple[dict | None, bool]:
    """An EARLIER live (not deleted, not rejected) payment with the same reference or receipt link.

    Only earlier ones count, so the first submission always stays as it is and the later copy is the fraud
    (also when two copies arrive at the same moment)."""
    for finder, key in ((db.find_duplicate, ref), (db.find_duplicate_url, url)):
        if key:
            dup, same_biz = finder(key, pid, business_id)
            if dup and dup["id"] < pid:
                return dup, same_biz
    return None, True


def bank_reason(result: banks.BankCheck | None) -> str | None:
    """Plain reason for a bank answer that proves fraud ('not_found' / 'mismatch'), else None."""
    if not result:
        return None
    if result.status == "not_found":
        return REASON_NOT_FOUND
    if result.status != "mismatch":
        return None
    msg = result.message or ""
    body = msg.split(": ", 1)[1] if ": " in msg else msg   # drop the "CBE: " prefix
    parts = []
    for prob in (x.strip() for x in body.split(";")):
        if not prob:
            continue
        m = re.match(r"paid to (.+?),? not the business account", prob, re.I)
        if m:
            parts.insert(0, f"Paid to a different account: {m.group(1)}")
            continue
        m = re.match(r"bank amount (.+?) ≠ claimed (.+)$", prob, re.I)
        if m:
            parts.append(f"Wrong amount: bank shows {m.group(1)}, receipt says {m.group(2)}")
            continue
        m = re.match(r"status is '(.*)'", prob, re.I)
        if m:
            parts.append(f"Bank says the payment did not go through (status: {m.group(1)})")
            continue
        m = re.match(r"bank code (\S+) ≠ code on the receipt (\S+)", prob, re.I)
        if m:
            parts.append(f"Bank shows a different reference ({m.group(1)}, receipt says {m.group(2)})")
            continue
        parts.append(f"Bank details don't match: {prob}")
    return "; ".join(parts) or "Bank details don't match the receipt"


def _offline_reason(r: banks.Receipt, stored_flags: str | None, accounts, names,
                    dup: dict | None, same_biz: bool, tamper: bool = False) -> str | None:
    """Fraud visible without asking the bank: other receiver, reused receipt, edited screenshot, fake link."""
    if banks.receiver_ok(r, accounts=accounts, names=names) is False:
        return receiver_reason(r)
    if dup:
        return duplicate_reason(dup, same_biz)
    flags = _split_flags(stored_flags) + banks.offline_flags(r, accounts=[], names=[])  # link / time flags only
    if tamper or any(_TAMPER_RE.search(f) for f in flags):
        return REASON_TAMPER
    for f in flags:
        m = _SUSPICIOUS_LINK_RE.search(f)
        if m:
            return f"Fake receipt link ({m.group(1) or 'unknown site'})"
    return None


def fraud_reason_of(p: dict) -> str:
    """Why a rejected payment is in the fraud list (also for old rows saved before fraud_reason existed)."""
    if p.get("fraud_reason"):
        return p["fraud_reason"]
    flags = _split_flags(p.get("flags"))
    if banks.FRAUD_FLAG in flags or any("not the business account" in f for f in flags):
        return receiver_reason(receipt_from_payment(p))
    if p.get("bank_check") in ("not_found", "mismatch"):
        return bank_reason(banks.BankCheck(p["bank_check"], p.get("bank_check_msg") or "")) or REASON_BY_OWNER
    if p.get("duplicate_of"):
        return f"Receipt already used (#{p['duplicate_of']})"
    return REASON_BY_OWNER


def _reject_changes(reason: str) -> dict:
    return {"status": "rejected", "reviewed_at": config.now_utc().isoformat(), "fraud_reason": reason}


def classify_offline(pid: int, tamper: bool = False) -> str | None:
    """Rules that need no bank (receiver, duplicate, tamper, fake link) for a PENDING payment.

    Moves it to FRAUD and returns the reason, or returns None (it stays pending for the bank check).
    Always records duplicate_of when an earlier copy exists."""
    p = db.get_payment(pid)
    if not p or p["status"] != "pending" or p.get("deleted_at"):
        return None
    accounts, names = business_accounts(p.get("business_id"))
    dup, same_biz = find_earlier_duplicate(pid, p.get("tx_ref"), p.get("receipt_url"), p.get("business_id"))
    changes = {"duplicate_of": dup["id"]} if dup else {}
    reason = _offline_reason(receipt_from_payment(p), p.get("flags"), accounts, names, dup, same_biz, tamper)
    if reason:
        changes.update(_reject_changes(reason))
    if changes:
        db.update_payment(pid, **changes)
    return reason


async def check_payment(pid: int) -> banks.BankCheck | None:
    """Looks the payment up at the bank, stores the result and sorts a PENDING payment into
    VALID (verified), FRAUD (rejected + fraud_reason) or leaves it WAITING (pending)."""
    p = db.get_payment(pid)
    if not p:
        return None
    r = receipt_from_payment(p)
    accounts, names = business_accounts(p.get("business_id"))

    # Was the bank named on the receipt (text or official link), or only guessed from the code's shape?
    named = banks.detect_bank(" ".join(x for x in (p.get("ocr_text"), p.get("raw_text"), p.get("qr_data")) if x))
    bank_guessed = not (r.url and banks.from_url(r.url)) and named != r.bank
    result = await banks.check_online(r, p["amount"], accounts=accounts, names=names, bank_guessed=bank_guessed)
    changes = {"bank_check": result.status, "bank_check_msg": result.message,
               "checked_at": config.now_utc().isoformat()}
    found = result.receipt
    new_flags = list(result.warnings)
    if found and banks.receiver_ok(found, accounts=accounts, names=names) is False:
        new_flags.insert(0, banks.FRAUD_FLAG)
    merged = r
    if found:
        # The bank's own data is better than what we read from the screenshot.
        r_bank = banks.Receipt(bank=found.bank, ref=found.ref, payer=found.payer, receiver=found.receiver,
                               receiver_account=found.receiver_account, time=found.time, url=found.url)
        merged = r_bank.merge(r)
        changes.update(bank=merged.bank, payer=merged.payer, receiver=merged.receiver,
                       receiver_account=merged.receiver_account, receipt_url=merged.url,
                       receipt_time=merged.time.isoformat() if merged.time else None)
        if p["amount"] is None and found.amount is not None:
            changes["amount"] = found.amount
        if not p["tx_ref"] and found.ref:
            changes["tx_ref"] = found.ref
    flags = _merge_flags(p.get("flags"), new_flags)
    if flags != (p.get("flags") or None):
        changes["flags"] = flags

    # Only a pending payment changes status: an owner's manual verify/reject is never overturned by a re-check.
    if p["status"] == "pending" and not p.get("deleted_at"):
        ref = changes.get("tx_ref") or p.get("tx_ref")
        url = changes.get("receipt_url") or p.get("receipt_url")
        dup, same_biz = find_earlier_duplicate(pid, ref, url, p.get("business_id"))
        if dup:
            changes["duplicate_of"] = dup["id"]
        reason = None
        if found and banks.receiver_ok(found, accounts=accounts, names=names) is False:
            reason = receiver_reason(found)                                   # rule 1 (bank's receiver)
        reason = reason or _offline_reason(merged, flags, accounts, names, dup, same_biz)  # 1, 2, 5, 6
        reason = reason or bank_reason(result)                                # rules 3, 4
        if reason:
            changes.update(_reject_changes(reason))
        elif (result.status == "ok" and config.AUTO_VERIFY
              and not dup and not p["duplicate_of"] and not flags and not result.warnings):
            # Money is only registered when we can see it reached the owner's saved account.
            if banks.receiver_ok(found or r, accounts=accounts, names=names) is True:
                changes["status"] = "verified"
                changes["reviewed_at"] = config.now_utc().isoformat()
            else:
                changes["bank_check_msg"] = (result.message + " — but the receiver could not be matched to your "
                                             "saved account; check it and tap Verify")
    db.update_payment(pid, **changes)
    return result
