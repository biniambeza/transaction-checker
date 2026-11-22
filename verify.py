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


# ------------------------------------------------------------------ the owner's bank SMS ("credits")
def sms_confirmed_msg(credit: dict, currency: str | None = None) -> str:
    msg = f"Confirmed by the owner's bank SMS: {config.money(credit.get('amount'), currency)}"
    return msg + (f" from {credit['payer']}" if credit.get("payer") else "")


def sms_amount_reason(sms_amount: float, claimed: float, currency: str | None = None) -> str:
    return (f"Wrong amount: bank SMS shows {config.money(sms_amount, currency)}, "
            f"receipt says {config.money(claimed, currency)}")


def _payment_ref(p: dict) -> str | None:
    return p.get("tx_ref") or receipt_from_payment(p).ref


def apply_credit(pid: int, credit: dict) -> banks.BankCheck | None:
    """The owner's bank SMS for the same reference decides a PENDING payment: same amount (or none on the
    receipt) -> VALID, other amount -> FRAUD. The SMS is linked to the payment, so it can confirm only one.

    Returns None (nothing changed) when the payment isn't pending, the SMS is already used, or the receipt
    itself shows fraud (other receiver, used before, edited) - then the normal rules decide."""
    p = db.get_payment(pid)
    if (not p or p["status"] != "pending" or p.get("deleted_at") or credit.get("payment_id")
            or p.get("business_id") != credit.get("business_id")):
        return None
    ref = _payment_ref(p)
    if not banks.same_ref(ref, credit.get("ref")):
        return None
    accounts, names = business_accounts(p.get("business_id"))
    dup, same_biz = find_earlier_duplicate(pid, p.get("tx_ref"), p.get("receipt_url"), p.get("business_id"))
    if dup or _offline_reason(receipt_from_payment(p), p.get("flags"), accounts, names, dup, same_biz):
        return None
    if not db.link_credit(credit["id"], pid):
        return None      # another receipt took this SMS a moment ago

    curr = p.get("business_currency")
    now = config.now_utc().isoformat()
    sms_amount, claimed = credit.get("amount"), p.get("amount")
    changes = {"checked_at": now, "tx_ref": credit["ref"]}   # the bank's spelling of the code
    if not p.get("bank") and credit.get("bank"):
        changes["bank"] = credit["bank"]
    if not p.get("payer") and credit.get("payer"):
        changes["payer"] = credit["payer"]
    if not p.get("receipt_time") and credit.get("received_at"):
        changes["receipt_time"] = credit["received_at"]
    if claimed is None and sms_amount is not None:
        changes["amount"] = claimed = sms_amount

    if sms_amount is not None and claimed is not None and abs(sms_amount - claimed) > 0.009:
        reason = sms_amount_reason(sms_amount, claimed, curr)
        changes.update(bank_check="mismatch", bank_check_msg=f"Bank SMS: {reason}", **_reject_changes(reason))
        result = banks.BankCheck("mismatch", f"Bank SMS: {reason}")
    else:
        msg = sms_confirmed_msg(credit, curr)
        changes.update(bank_check="ok", bank_check_msg=msg)
        if config.AUTO_VERIFY:
            changes.update(status="verified", reviewed_at=now, fraud_reason=None)
        result = banks.BankCheck("ok", msg)
    db.update_payment(pid, **changes)
    return result


def apply_stored_credit(pid: int) -> banks.BankCheck | None:
    """A waiter's PENDING payment: is there an unused bank SMS with the same code in this store? Apply it."""
    p = db.get_payment(pid)
    if not p or p["status"] != "pending" or p.get("deleted_at"):
        return None
    credit = db.find_unmatched_credit(p.get("business_id"), _payment_ref(p))
    return apply_credit(pid, credit) if credit else None


def match_credit(credit: dict) -> tuple[dict | None, str | None]:
    """A new bank SMS: find the store's receipt with the same code.

    Returns (payment, outcome): 'ok' (confirmed, VALID - or bank-confirmed waiting when AUTO_VERIFY is off),
    'mismatch' (FRAUD: wrong amount), 'already' (an already VALID receipt - the SMS is linked to it),
    'other' (a receipt that stays as it is, e.g. in the fraud list - the owner decides), or (None, None)."""
    if credit.get("payment_id"):
        return db.get_payment(credit["payment_id"]), "linked"
    bid, ref = credit["business_id"], credit["ref"]
    for p in db.payments_for_ref(bid, ref, status="pending"):
        res = apply_credit(p["id"], credit)
        if res:
            return db.get_payment(p["id"]), res.status
    others = db.payments_for_ref(bid, ref)
    for p in others:
        if p["status"] == "verified" and db.link_credit(credit["id"], p["id"]):
            return db.get_payment(p["id"]), "already"
    if others:
        return others[0], "other"
    return None, None


async def check_payment(pid: int) -> banks.BankCheck | None:
    """Looks the payment up at the bank, stores the result and sorts a PENDING payment into
    VALID (verified), FRAUD (rejected + fraud_reason) or leaves it WAITING (pending).

    The owner's bank SMS comes first: when one with the same code is stored, the bank isn't asked."""
    p = db.get_payment(pid)
    if not p:
        return None
    if p["status"] == "pending" and not p.get("deleted_at"):
        sms = apply_stored_credit(pid)
        if sms:
            return sms
    if db.credit_for_payment(pid):    # already decided by the owner's bank SMS
        return banks.BankCheck(p.get("bank_check") or "ok", p.get("bank_check_msg") or "Confirmed by the owner's bank SMS")
    r = receipt_from_payment(p)
    accounts, names = business_accounts(p.get("business_id"))

    # Was the bank named on the receipt (text or official link), or only guessed from the code's shape?
    named = banks.detect_bank(" ".join(x for x in (p.get("ocr_text"), p.get("raw_text"), p.get("qr_data")) if x))
    bank_guessed = not (r.url and banks.from_url(r.url)) and named != r.bank
    result = await banks.check_online(r, p["amount"], accounts=accounts, names=names, bank_guessed=bank_guessed)
    if db.credit_for_payment(pid):
        return result     # the owner's bank SMS decided it while the bank was being asked: keep that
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
