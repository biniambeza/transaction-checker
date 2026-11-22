"""Receipt checks through cheki (https://cheki.et) — a free, open-source Ethiopian receipt verifier.

cheki asks the bank's own system and answers in one JSON format for many payment systems: CBE, telebirr,
Abyssinia, Dashen, Awash, CBE Birr, M-Pesa, Siinqee, eBirr, Wegagen, Bunna, ZamZam. No API key needed.

The bot uses it for every system it can't check directly, and as a second try when a direct bank check
gets no clear answer. Set CHEKI_URL to your own copy of cheki (it's open source) to keep receipts on your
own server; a copy running on an Ethiopian network can also reach telebirr and M-Pesa, which block
servers abroad.
"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import aiohttp

import banks
import config

log = logging.getLogger(__name__)

# The bot's bank names -> cheki bank ids (GET /api/banks)
BANK_IDS = {
    "CBE": "cbe",
    "telebirr": "telebirr",
    "Abyssinia": "boa",
    "M-Pesa": "mpesa",
    "Dashen": "dashen",
    "Awash": "awash",
    "CBE Birr": "cbebirr",
    "Siinqee": "siinqee",
    "eBirr": "ebirr",
    "Wegagen": "wegagen",
    "Bunna": "bunna",
    "ZamZam": "zamzam",
}


def enabled() -> bool:
    return config.CHEKI_ENABLED and bool(config.CHEKI_URL)


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _official_link(url: str | None) -> bool:
    if not url or not url.lower().startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in banks.HOSTS)


def build_request(r: banks.Receipt, accounts: list[str] | None = None) -> dict | None:
    """The JSON body for POST /api/verify, or None when cheki can't check this receipt."""
    bank_id = BANK_IDS.get(r.bank or "")
    body: dict = {}
    if _official_link(r.url):
        body["reference"] = r.url          # cheki reads the bank's receipt link itself
    elif r.ref:
        body["reference"] = r.ref
    else:
        return None
    if bank_id:
        body["bank"] = bank_id
    elif "bank" not in body and not _official_link(r.url):
        return None                        # a bare code from an unknown bank: nothing to ask

    if bank_id == "cbe" and body["reference"] == r.ref and r.ref and r.ref.startswith("FT"):
        # Older CBE references need the account's last 8 digits (the QR link usually carries them).
        acct = r.suffix or next((a for a in (_digits(x) for x in (accounts or config.CBE_ACCOUNTS))
                                 if len(a) == 13 and a.startswith("1")), None)
        if acct:
            body["accountNumber"] = acct
    elif bank_id == "boa" and body["reference"] == r.ref:
        acct = _digits(r.receiver_account)  # last 5 digits of the account printed on the slip
        if len(acct) >= 5:
            body["accountNumber"] = acct[-5:]
    return body


def _receipt_from(data: dict, fallback_bank: str | None) -> banks.Receipt:
    return banks.Receipt(
        bank=fallback_bank or data.get("bank"),
        ref=(str(data.get("reference") or "").strip().upper() or None),
        amount=data.get("amount") if isinstance(data.get("amount"), (int, float)) else banks._to_amount(str(data.get("amount") or "")),
        payer=(data.get("senderName") or None),
        receiver=(data.get("receiverName") or data.get("bankAccountName") or None),
        receiver_account=(data.get("receiverAccount") or data.get("bankAccountNumber") or None),
        time=banks.parse_time(data.get("date")),
        url=data.get("sourceUrl") or None,
        status=data.get("transactionStatus") or None,
    )


async def check(r: banks.Receipt, claimed: float | None, accounts: list[str] | None = None,
                names: list[str] | None = None, bank_guessed: bool = False) -> banks.BankCheck | None:
    """Asks cheki. Returns None when cheki can't check this kind of receipt at all.

    bank_guessed: the bank was only guessed from the code's shape. Then "not found" may just mean we
    asked the wrong bank, so it is reported as unconfirmed (waiting), never as fraud.
    """
    body = build_request(r, accounts)
    if body is None:
        return None
    label = r.bank or "Bank"
    url = config.CHEKI_URL.rstrip("/") + "/api/verify"
    timeout = aiohttp.ClientTimeout(total=config.CHEKI_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(url, json=body, headers={"User-Agent": "transaction-checker-bot"}) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = {}
    except asyncio.TimeoutError:
        return banks.BankCheck("error", f"{label}: the checking service (cheki) did not answer — try again later")
    except aiohttp.ClientError as e:
        log.warning("cheki request failed for %s: %r", body.get("reference"), e)
        return banks.BankCheck("error", f"{label}: could not reach the checking service (cheki)")
    if not isinstance(data, dict):
        data = {}
    error = str(data.get("error") or "").strip()

    if status == 200 and data.get("success") and data.get("verified"):
        found = _receipt_from(data, r.bank)
        result = banks._compare(f"{label} (via cheki)", found, claimed, r.ref, accounts=accounts, names=names)
        return result
    if status == 200:   # e.g. a QR that could only be decoded, not confirmed with the bank
        return banks.BankCheck("error", f"{label}: the receipt could not be confirmed with the bank (via cheki)")
    if status == 422:
        if bank_guessed and not _official_link(r.url):
            return banks.BankCheck("error", f"{label}: no transaction found under this code — the bank couldn't "
                                            "be identified for sure, so please check it by hand (via cheki)")
        return banks.BankCheck("not_found", f"{label}: bank has no transaction with this reference (via cheki)")
    if status == 502:
        why = ("this bank only answers servers inside Ethiopia" if data.get("fallbackUrl")
               else "the bank site did not answer")
        return banks.BankCheck("error", f"{label}: {why} — not a 'not found'; check again later (via cheki)")
    if status == 429:
        return banks.BankCheck("error", f"{label}: the checking service is busy — try again in a minute (via cheki)")
    if status in (400, 404, 413):
        log.info("cheki can't check %s (%s): %s", body, status, error)
        return None
    log.warning("cheki answered %s for %s: %s", status, body.get("reference"), error)
    return banks.BankCheck("error", f"{label}: the checking service had a problem (via cheki)")
