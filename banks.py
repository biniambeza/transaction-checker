"""Ethiopian banks & wallets: recognise receipts, read their text, and check them on the bank's own receipt site.

Online checks (the receipt is fetched from the bank itself, so a fake screenshot can't pass):
  * CBE       https://apps.cbe.com.et:100/?id=<FT reference><last 8 digits of an account>  (PDF)
  * telebirr  https://transactioninfo.ethiotelecom.et/receipt/<transaction number>     (HTML)
Other banks (Dashen, Abyssinia, Awash, Zemen, M-Pesa, ...) are recognised from their QR links, and the
owner gets the official receipt link to open from the dashboard.
"""
from __future__ import annotations

import asyncio
import difflib
import html as htmlmod
import io
import logging
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlparse

import aiohttp

import config

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

log = logging.getLogger(__name__)

NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
FT_RE = re.compile(r"^(FT[A-Z0-9]{10})(\d{5,8})?$")
# A code as OCR may print it (pieces split by a space or dash); extract_ref() validates and joins it.
LOOSE_REF = r"[A-Z0-9|](?:[ \-]?[A-Z0-9|]){5,24}"

HOSTS = {  # most specific first: the first matching entry decides the bank
    "cbepay1.cbe.com.et": "CBE Birr",
    "mb.cbe.com.et": "CBE",
    "apps.cbe.com.et": "CBE",
    "mbreciept.cbe.com.et": "CBE",   # new CBE mobile banking receipt QR (spelling is CBE's)
    "mbreceipt.cbe.com.et": "CBE",
    "cbe.com.et": "CBE",
    "transactioninfo.ethiotelecom.et": "telebirr",
    "telebirr.ethiotelecom.et": "telebirr",
    "receipt.dashensuperapp.com": "Dashen",
    "dashensuperapp.com": "Dashen",
    "dashenbanksc.com": "Dashen",
    "cs.bankofabyssinia.com": "Abyssinia",
    "bankofabyssinia.com": "Abyssinia",
    "awashpay.awashbank.com": "Awash",
    "awashbank.com": "Awash",
    "share.zemenbank.com": "Zemen",
    "zemenbank.com": "Zemen",
    "m-pesabusiness.safaricom.et": "M-Pesa",
    "safaricom.et": "M-Pesa",
    "coopbankoromia.com.et": "Coop",
    "ebirr.com": "eBirr",
    "hibretbank.com.et": "Hibret",
    "nibbanksc.com": "Nib",
    "wegagenbanksc.com.et": "Wegagen",
    "wegagen.com": "Wegagen",
    "berhanbank.com": "Berhan",
    "siinqeebank.com": "Siinqee",
    "siinqeebank.com.et": "Siinqee",
    "amharabank.com.et": "Amhara",
    "oromiabank.com": "Oromia",
    "bunnabanksc.com": "Bunna",
    "zamzambank.com.et": "ZamZam",
    "ahadubank.com": "Ahadu",
}
KEYWORDS = [  # most specific first
    ("CBE Birr", r"cbe\s?birr"),
    ("telebirr", r"tele\s?birr|ethio\s?telecom"),
    ("CBE", r"commercial bank of ethiopia|\bcbe\b"),
    ("Abyssinia", r"abyssinia|\bboa\b"),
    ("Awash", r"\bawash\b"),
    ("Dashen", r"\bdashen\b"),
    ("Zemen", r"\bzemen\b"),
    ("M-Pesa", r"m-?pesa|safaricom"),
    ("Amhara", r"amhara bank"),
    ("Coop", r"cooperative bank|\bcoop\s?bank|\bcoopay"),
    ("Oromia", r"oromia (?:international )?bank"),
    ("Wegagen", r"\bwegagen\b"),
    ("Hibret", r"\bhibret\b"),
    ("Nib", r"\bnib (?:international )?bank"),
    ("Bunna", r"\bbunna\b"),
    ("Berhan", r"\bberhan bank"),
    ("Enat", r"\benat bank"),
    ("Siinqee", r"\bsiinqee\b"),
    ("ZamZam", r"\bzam\s?zam\b"),
    ("eBirr", r"\be-?birr\b"),
    ("Ahadu", r"\bahadu\b"),
    ("Global", r"global bank"),
]

# Wording of common receipts/SMS (whitespace is collapsed before matching).
# If your bank's wording differs, add a pattern here.
TEXT_PATTERNS = [
    ("CBE", re.compile(  # CBE app receipt: "ETB 100.00 has been debited from A ETB-0302 for B ETB-6076 on ..."
        r"ETB\s?(?P<amount>" + NUM + r") has been debited from (?P<payer>.+?)\s+(?:ETB-?\d+|[\d*]{4,})\s+"
        r"for (?P<receiver>.+?)\s+(?P<racct>ETB-?\d{3,}|[\d*]{4,})\s+on (?P<time>.+?)\s+"
        r"with transaction ID:?\s*(?P<ref>" + LOOSE_REF + r")", re.I)),
    ("CBE", re.compile(  # CBE SMS to the receiver: "Account 1****6076 has been Credited with ETB 100.00 from ..."
        r"Account (?P<racct>[\d*]{4,}) has been Credited with ETB\s?(?P<amount>" + NUM + r")\s+from (?P<payer>.+?),?\s+"
        r"on (?P<time>\d{1,2}/\d{1,2}/\d{4}(?: at)? \d{1,2}:\d{2}(?::\d{2})?).*?Ref No\.?:?\s*(?P<ref>" + LOOSE_REF + r")",
        re.I)),
    ("telebirr", re.compile(  # telebirr SMS to the sender
        r"You have transferred ETB\s?(?P<amount>" + NUM + r")\s+to (?P<receiver>.+?)\s?\((?P<racct>[\d*]+)\)\s+"
        r"on (?P<time>\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}(?::\d{2})?).*?transaction number is (?P<ref>" + LOOSE_REF + r")",
        re.I)),
    ("telebirr", re.compile(  # telebirr SMS to the receiver
        r"You have received ETB\s?(?P<amount>" + NUM + r")\s+.*?from (?P<payer>.+?)\s?\([\d*]+\)\s+"
        r"on (?P<time>\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}(?::\d{2})?).*?transaction number is (?P<ref>" + LOOSE_REF + r")",
        re.I)),
    ("Abyssinia", re.compile(  # Bank of Abyssinia SMS / receipt
        r"(?:transferred|credited|received)\s+(?:with\s+)?ETB\s?(?P<amount>" + NUM + r").*?"
        r"(?:to|from)\s+(?P<receiver>[^,\n]+?)\s*(?:\((?P<racct>[\d*]+)\))?.*?"
        r"(?:Txn|Trx|Ref|ID|Code)[\s.:#]*(?P<ref>FT[A-Z0-9]{10}|[A-Z0-9]{10,16})", re.I)),
    ("Dashen", re.compile(  # Dashen / Amole
        r"(?:transferred|received|credited)\s+(?:with\s+)?ETB\s?(?P<amount>" + NUM + r").*?"
        r"(?:to|from)\s+(?P<receiver>[^,\n]+?).*?"
        r"(?:Txn|Trx|Ref|ID|Code)[\s.:#]*(?P<ref>\d{3}[A-Z0-9]{13}|[A-Z0-9]{10,18})", re.I)),
    ("Awash", re.compile(  # Awash Bank / AwashBirr
        r"(?:transferred|received|credited)\s+(?:with\s+)?ETB\s?(?P<amount>" + NUM + r").*?"
        r"(?:to|from)\s+(?P<receiver>[^,\n]+?).*?"
        r"(?:Txn|Trx|Ref|ID|Code)[\s.:#]*(?P<ref>[A-Z0-9]{8,18})", re.I)),
    ("M-Pesa", re.compile(  # Safaricom M-Pesa Ethiopia
        r"(?:confirmed|sent|received)\.?\s*ETB\s?(?P<amount>" + NUM + r").*?"
        r"(?:to|from)\s+(?P<receiver>[^,\n]+?).*?"
        r"(?:Transaction ID|Txn|Ref)[\s.:#]*(?P<ref>[A-Z0-9]{10,16})", re.I)),
]

TIME_FORMATS = ["%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
                "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y, %I:%M:%S %p", "%d/%m/%Y"]


@dataclass
class Receipt:
    bank: str | None = None
    ref: str | None = None
    amount: float | None = None
    payer: str | None = None
    receiver: str | None = None
    receiver_account: str | None = None
    time: datetime | None = None
    url: str | None = None
    suffix: str | None = None       # account digits that came with the reference in a QR link
    status: str | None = None       # transaction status reported by the bank

    def merge(self, other: "Receipt | None") -> "Receipt":
        """Fill empty fields from another receipt."""
        if other:
            for f in fields(self):
                if getattr(self, f.name) in (None, "") and getattr(other, f.name) not in (None, ""):
                    setattr(self, f.name, getattr(other, f.name))
        return self


@dataclass
class BankCheck:
    status: str        # ok | mismatch | not_found | error | unsupported
    message: str
    receipt: Receipt | None = None
    warnings: list[str] = field(default_factory=list)  # needs an owner's eye, but not a reason to reject


class BankUnavailable(Exception):
    """The bank site gave no clear answer (down, blocked, rate-limited, odd page) — not the same as 'not found'."""


# Wording a bank uses when it clearly says the transaction doesn't exist.
NOT_FOUND_RE = re.compile(r"not\s*found|does\s*not\s*exist|doesn't\s*exist|no\s+(?:such\s+)?(?:record|transaction|receipt)s?"
                          r"(?:\s+(?:was\s+)?found)?|invalid\s+(?:transaction|reference|receipt|id|request)|"
                          r"not\s+correct|incorrect\s+(?:transaction|reference|id)", re.I)


def _unavailable_reason(status: int) -> str:
    if status == 403:
        return "HTTP 403 — blocked from this network (bank sites often block non-Ethiopian IPs)"
    if status == 429:
        return "HTTP 429 — too many requests"
    if status >= 500:
        return f"HTTP {status} — bank site is down"
    return f"HTTP {status} — unexpected answer"


# ------------------------------------------------------------------ recognising receipts
def _to_amount(s: str | None) -> float | None:
    m = re.search(NUM, s or "")
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return round(v, 2) if v > 0 else None


def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", str(s).replace(" at ", " ")).strip(" .,")
    try:  # ISO format from JSON, e.g. 2026-11-07T13:31:00
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=config.TZ)
    except ValueError:
        pass
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=config.TZ)
        except ValueError:
            continue
    return None


def detect_bank(text: str) -> str | None:
    for bank, rx in KEYWORDS:
        if re.search(rx, text or "", re.I):
            return bank
    return None


def guess_bank_from_ref(ref: str | None) -> str | None:
    ref = (ref or "").upper()
    if re.fullmatch(r"FT[A-Z0-9]{10}", ref):
        return "CBE"            # Abyssinia also uses FT…; the caption/QR decides when present
    if re.fullmatch(r"\d{3}[A-Z0-9]{13}", ref):
        return "Dashen"
    if re.fullmatch(r"[A-Z]{2,3}[A-Z0-9]{7,8}", ref) and any(c.isdigit() for c in ref):
        return "telebirr"
    return None


# ------------------------------------------------------------------ transaction reference rules
# Shape of each bank's transaction reference. In the OCR templates L = letter, D = digit,
# X = letter or digit, anything else = that exact character. OCR mix-ups (O/0, I/1, S/5, B/8, Z/2, G/6)
# are corrected ONLY in L and D positions; X positions are kept exactly as read (a real code can
# contain both 'I' and '1', so guessing there would corrupt valid codes).
REF_RULES = {
    # CBE / Abyssinia (Temenos T24): "FT" + YYDDD (Julian date) + 5 letters/digits, e.g. FT263113HT19
    "CBE": re.compile(r"FT\d{5}[A-Z0-9]{5}"),
    "Abyssinia": re.compile(r"FT\d{5}[A-Z0-9]{5}|[A-Z0-9]{10,16}"),
    # telebirr: 10 characters, starting with letters, e.g. DK81V78TW9
    # (year letter, month letter A-L, day 1-9/A-V — 'DK8' = 2026, November, 8th — then 7 more)
    "telebirr": re.compile(r"[A-Z]{2}[A-Z0-9]{8}"),
    "Dashen": re.compile(r"\d{3}[A-Z0-9]{13}|[A-Z0-9]{10,18}"),
    "Awash": re.compile(r"[A-Z0-9]{8,18}"),
    "M-Pesa": re.compile(r"[A-Z0-9]{10,16}"),
}
REF_TEMPLATES = {
    "CBE": "FTDDDDDXXXXX",
    "Abyssinia": "FTDDDDDXXXXX",
    "telebirr": "LLXXXXXXXX",
    "Dashen": "DDDXXXXXXXXXXXXX",
}
# telebirr with the month/day letters checked — used to spot a telebirr code without a label
TELEBIRR_STRICT_RE = re.compile(r"[A-Z][A-L][1-9A-V][A-Z0-9]{7}")
_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "U": "0", "I": "1", "L": "1", "|": "1", "!": "1", "S": "5",
             "B": "8", "Z": "2", "G": "6", "T": "7", "A": "4"}
_TO_LETTER = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G", "4": "A", "7": "T"}
_CONFUSABLE = [set("0ODQU"), set("1IL"), set("5S"), set("8B"), set("2Z"), set("6G"), set("4A"), set("7T")]


def _confusable(a: str, b: str) -> bool:
    return a == b or any(a in g and b in g for g in _CONFUSABLE)


def same_ref(a: str | None, b: str | None) -> bool:
    """True when two codes are equal apart from OCR look-alike characters (0/O, 1/I, 8/B, ...)."""
    a, b = (a or "").upper(), (b or "").upper()
    return bool(a) and len(a) == len(b) and all(_confusable(x, y) for x, y in zip(a, b))


def _apply_template(s: str, template: str) -> str | None:
    if len(s) != len(template):
        return None
    out = []
    for ch, t in zip(s, template):
        if t == "D":
            ch = ch if ch.isdigit() else _TO_DIGIT.get(ch, ch)
        elif t == "L":
            ch = ch if ch.isalpha() else _TO_LETTER.get(ch, ch)
        elif t != "X" and ch != t:
            ch = t if _confusable(ch, t) else ch
        out.append(ch)
    return "".join(out)


def _telebirr_date_fix(s: str, when: datetime | None) -> str:
    """telebirr codes carry the month (2nd char, A-L) and day (3rd char, 1-9 then A-V): use the receipt
    time to settle a look-alike (e.g. 'DKB…' on the 8th -> 'DK8…')."""
    if not when or len(s) < 3:
        return s
    month = chr(ord("A") + when.month - 1)
    day = str(when.day) if when.day <= 9 else chr(ord("A") + when.day - 10)
    chars = list(s)
    if chars[1] != month and _confusable(chars[1], month):
        chars[1] = month
    if chars[2] != day and _confusable(chars[2], day):
        chars[2] = day
    return "".join(chars)


def normalize_ref(ref: str | None, bank: str | None = None, when: datetime | None = None) -> str | None:
    """Clean an OCR'd/typed code: drop spaces & punctuation, upper-case, and fix OCR look-alikes where the
    bank's format says a position must be a digit or a letter. Returns the cleaned code (maybe still invalid)."""
    if not ref:
        return None
    s = re.sub(r"[^A-Za-z0-9|!]", "", str(ref))
    s = s.replace("l", "I").replace("o", "O").upper()   # lower-case l/o inside an all-caps code
    if not s:
        return None
    if len(s) == 12 and s[0] == "F" and s[1] in "1I7|" and bank in (None, "CBE", "Abyssinia"):
        s = "FT" + s[2:] if REF_RULES["CBE"].fullmatch(_apply_template("FT" + s[2:], "FTDDDDDXXXXX")) else s
    candidates = [bank] if bank in REF_TEMPLATES else []
    if bank is None and s[:2] == "FT":
        candidates = ["CBE"]          # only a distinctive prefix is enough to coerce without a known bank
    for b in candidates:
        fixed = _apply_template(s, REF_TEMPLATES[b])
        if fixed and REF_RULES[b].fullmatch(fixed):
            s = fixed
            break
    if bank == "telebirr" and len(s) == 10:
        s = _telebirr_date_fix(s, when)
    return s.replace("|", "1").replace("!", "1")


PHONE_RE = re.compile(r"(?:251|0)?[79]\d{8}")
CBE_ACCOUNT_RE = re.compile(r"1000\d{9}")
CURRENCY_PREFIX_RE = re.compile(r"(?:ETB|BIRR|BR|USD)\d", re.I)


def ref_problem(ref: str | None) -> str | None:
    """Why a code-looking string is NOT a transaction code (phone, account, date, amount...), else None."""
    s = (ref or "").upper()
    digits_only = s.isdigit()
    if digits_only and PHONE_RE.fullmatch(s):
        return "phone number"
    if digits_only and CBE_ACCOUNT_RE.fullmatch(s):
        return "account number"
    if CURRENCY_PREFIX_RE.match(s):
        return "amount/account"
    if digits_only and len(s) == 8:
        for fmt in ("%Y%m%d", "%d%m%Y"):
            try:
                if 2000 <= datetime.strptime(s, fmt).year <= 2100:
                    return "date"
            except ValueError:
                pass
    if digits_only and len(s) == 14 and s.startswith("20"):
        try:
            datetime.strptime(s, "%Y%m%d%H%M%S")
            return "date/time"
        except ValueError:
            pass
    return None


def valid_ref(ref: str | None, bank: str | None = None) -> bool:
    """Is this (already normalised, upper-case) string a plausible transaction code for `bank`?
    bank=None accepts any known bank format or a generic code (letters+digits, 6-25 chars, or 8-20 digits)."""
    s = ref or ""
    if not re.fullmatch(r"[A-Z0-9]{6,25}", s) or ref_problem(s):
        return False
    has_digit, has_letter = any(c.isdigit() for c in s), any(c.isalpha() for c in s)
    if bank == "CBE":
        return bool(REF_RULES["CBE"].fullmatch(s))
    if bank == "telebirr":
        # labelled telebirr code: letters-only is possible but then the month/day letters must fit
        return bool(REF_RULES["telebirr"].fullmatch(s)) and (has_digit or bool(TELEBIRR_STRICT_RE.fullmatch(s)))
    if bank in REF_RULES and REF_RULES[bank].fullmatch(s):
        return has_digit
    if s.startswith("FT") and s[2:4].isdigit():
        return bool(REF_RULES["CBE"].fullmatch(s))   # looks like a T24 'FT' code: must be one exactly
    if not has_digit:
        return False
    return has_letter or 8 <= len(s) <= 20


def extract_ref(raw: str | None, bank: str | None = None, when: datetime | None = None) -> str | None:
    """The valid code at the start of `raw` (text read after a 'transaction ID' label), joining pieces that
    OCR split with spaces/dashes ('FT2631 13HT19'). None if no valid code is there."""
    tokens = [t for t in re.split(r"[\s\-.:,;/]+", raw or "") if t]
    acc = ""
    for tok in tokens[:4]:
        acc += tok
        if len(re.sub(r"[^A-Za-z0-9]", "", acc)) > 25:
            break
        cand = normalize_ref(acc, bank, when)
        if cand and valid_ref(cand, bank):
            return cand
    return None


def from_url(url: str) -> Receipt | None:
    """Receipt info from an official bank receipt link (usually what the receipt's QR code contains)."""
    u = urlparse(url.strip())
    host = (u.hostname or "").lower()
    bank = next((b for h, b in HOSTS.items() if host == h or host.endswith("." + h)), None)
    if not bank:
        return None
    query = {k.lower(): v for k, v in parse_qsl(u.query)}
    segs = [s for s in u.path.split("/") if s]
    r = Receipt(bank=bank, url=url.strip())
    if bank in ("CBE", "Abyssinia"):
        m = FT_RE.match((query.get("id") or query.get("trx") or "").upper())
        if m:
            r.ref, r.suffix = m.group(1), m.group(2)
    elif bank == "Zemen":
        r.ref = segs[-2] if len(segs) >= 2 and segs[-1].lower() == "pdf" else (segs[-1] if segs else None)
    elif segs:
        r.ref = segs[-1].lstrip("-")
    if r.ref:
        r.ref = r.ref.upper()
    return r


TB_REF_RE = re.compile(r"(?:Trans)?action\s*(?:Number|No\.?|ID)\s*[:#]?\s*(?P<ref>" + LOOSE_REF + r")", re.I)
TB_AMOUNT_RE = re.compile(r"-?\s?(?P<amount>" + NUM + r")\s*\(?\s*ETB\s*\)?", re.I)
TB_TO_RE = re.compile(r"(?:action\s+To\b\s*:?|\bTo\s*:)\s*(?P<receiver>[A-Za-z][A-Za-z .'-]{1,60}?)\s*"
                      r"(?:\((?P<racct>[\d*]{4,})\))?\s*$", re.I | re.M)
TB_TIME_RE = re.compile(r"(?:Transaction\s*)?Time\s*:?\s*(?P<time>\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)", re.I)
GENERIC_PATTERN_BANKS = {"Abyssinia", "Dashen", "Awash", "M-Pesa"}   # wording shared by several banks


def parse_telebirr_screen(text: str) -> Receipt | None:
    """telebirr app 'Transfer Money' success screen: '-71.00 (ETB)', 'To: NAME', 'Transaction Number XX…'."""
    text = re.sub(r"(\d)\s*[.,]\s*(\d{2})\b", r"\1.\2", text or "")  # OCR: '71 . 00' -> '71.00'
    label = TB_REF_RE.search(text)
    if not label:
        return None
    t = TB_TIME_RE.search(text)
    when = parse_time(t.group("time").replace("/", "-")) if t else None
    ref = extract_ref(label.group("ref"), "telebirr", when)
    if not ref and not re.search(r"\(\s*ETB\s*\)", text, re.I):
        return None     # e.g. a CBE 'transaction ID: FT…' line, not a telebirr screen
    r = Receipt(bank="telebirr", ref=ref, time=when)
    # the amount is the big '-71.00 (ETB)' line, before any fee/charge lines
    for m in TB_AMOUNT_RE.finditer(text):
        before = text[max(0, m.start() - 30):m.start()]
        if not re.search(r"fee|charge|vat|balance|commission", before, re.I):
            r.amount = _to_amount(m.group("amount"))
            break
    to = TB_TO_RE.search(text)
    if to:
        r.receiver = to.group("receiver").strip(" .") or None
        r.receiver_account = to.group("racct")
    return r


def parse_text(text: str) -> Receipt:
    """Bank/wallet receipt text (OCR of a screenshot or a forwarded SMS) -> Receipt.
    The reference is cleaned (normalize_ref) and only kept when valid_ref() accepts it."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    keyword_bank = detect_bank(flat)
    r = Receipt(bank=keyword_bank)
    screen = parse_telebirr_screen(text or "")
    if screen and screen.amount is not None and screen.ref:
        return screen
    fallback = None     # a wording match whose code couldn't be read
    for bank, rx in TEXT_PATTERNS:
        m = rx.search(flat)
        if not m:
            continue
        g = m.groupdict()
        found = Receipt(bank=bank)
        if bank in GENERIC_PATTERN_BANKS and keyword_bank:
            found.bank = keyword_bank
        found.time = parse_time(g.get("time"))
        found.ref = extract_ref(g["ref"], found.bank if found.bank in REF_RULES else None, found.time)
        if not found.ref and bank in GENERIC_PATTERN_BANKS:
            found.ref = extract_ref(g["ref"])       # shared wording: any plausible code will do
        found.amount = _to_amount(g.get("amount"))
        found.payer = (g.get("payer") or "").strip() or None
        found.receiver = (g.get("receiver") or "").strip() or None
        found.receiver_account = g.get("racct")
        if found.ref:
            return found
        fallback = fallback or found
    if screen and (screen.ref or screen.amount is not None):
        return screen.merge(fallback)
    return fallback or r


# ------------------------------------------------------------------ the owner's own "money received" SMS
# Only money coming IN confirms a receipt. Any outgoing wording makes the SMS a debit, never a credit.
CREDIT_WORDS_RE = re.compile(
    r"\byou have (?:just )?received\b|\b(?:has|have) been credited\b|\b(?:is|was|got) credited\b|"
    r"\bcredited (?:with|to|by|from|into)\b|\breceived (?:ETB|birr|br\b)|\bdeposited (?:to|into|in) your\b|"
    r"\bincoming (?:transfer|payment)\b", re.I)
DEBIT_WORDS_RE = re.compile(
    r"\byou have (?:just )?(?:transferred|sent|paid|withdrawn|bought|purchased)\b|\b(?:has|have) been debited\b|"
    r"\b(?:is|was) debited\b|\bdebited (?:with|from|by)\b|\byou paid\b|\bwithdrawn\b|\bwithdrawal\b|"
    r"ETB\s?" + NUM + r"\s+(?:was\s+|has been\s+)?sent to\b", re.I)
_CREDIT_AMOUNT_RE = re.compile(r"(?:ETB|Birr|Br)\.?\s?(?P<a>" + NUM + r")|(?P<b>" + NUM + r")\s?(?:ETB|Birr|Br)\b", re.I)
_CREDIT_REF_RE = re.compile(
    r"(?:\bRef(?:erence)?\.?(?:\s*(?:No|Number|ID|Code)\b)?\.?|\bTxn\.?(?:\s*(?:ID|No|Ref)\b)?\.?|"
    r"\bTrx\.?(?:\s*(?:ID|No|Ref)\b)?\.?|\bTransaction\s*(?:ID|No|Number|Ref(?:erence)?|Code)\b\.?|\bFT\s*No\b\.?)"
    r"\s*(?:is\b)?\s*[:#=]?\s*(?P<ref>" + LOOSE_REF + r")", re.I)
_CREDIT_FT_RE = re.compile(r"\bFT\d{5}[A-Z0-9]{5}\b")
_CREDIT_LEAD_REF_RE = re.compile(r"^\s*(?P<ref>[A-Z0-9]{8,16})\s+Confirmed\b")   # M-Pesa: "SKL1ABC2DE Confirmed."
_CREDIT_PAYER_RE = re.compile(
    r"\b(?:from|by)\s+(?P<payer>[A-Za-z][A-Za-z .'&-]{1,60}?)\s*"
    r"(?=\(|,|;|\.\s|\.$|\s(?:on|with|at|to|for|via|ref|txn|trx|transaction|your|account|acc|a/c)\b|\s?\d|$)", re.I)
_CREDIT_ACCOUNT_RE = re.compile(
    r"\byour\s+(?:account|acc(?:t)?\.?|a/c)(?:\s+(?:no\.?|number))?\s*[:#]?\s*(?P<acct>[\d*xX]{4,})|"
    r"\b(?:account|a/c)\s+(?:no\.?\s*)?(?P<acct2>[\d*xX]{4,})\s+(?:has been|is|was) credited", re.I)
_CREDIT_TIME_RE = re.compile(
    r"(?P<t>\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?:,?\s*(?:at\s+)?\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?|"
    r"\d{1,2}[- ][A-Za-z]{3}[- ]\d{4}(?:,?\s*(?:at\s+)?\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)?|"
    r"\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2})?)", re.I)
_CREDIT_TIME_FORMATS = ["%d-%m-%Y %H:%M", "%d/%m/%y %H:%M:%S", "%d/%m/%y %H:%M", "%d/%m/%Y %I:%M %p",
                        "%d/%m/%y %I:%M %p", "%d/%m/%Y %I:%M:%S %p", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M",
                        "%d %b %Y %H:%M", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%y"]


def _credit_time(s: str | None) -> datetime | None:
    t = parse_time(s)
    if t or not s:
        return t
    s = re.sub(r"\s+", " ", s.replace(",", " ").replace(" at ", " ")).strip(" .")
    for fmt in _CREDIT_TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=config.TZ)
        except ValueError:
            continue
    return None


def parse_credit_sms(text: str | None) -> Receipt | None:
    """The store owner's bank / wallet SMS for money RECEIVED (CBE 'has been Credited with', telebirr
    'You have received', '… credited with ETB … Ref/Txn …' of Abyssinia, Awash, Dashen, Coop and others).

    Returns a Receipt (bank, ref, amount, payer, time, receiver_account when shown), or None when the
    text is not a credit SMS — debit / sent / paid messages always give None. The reference is checked
    with valid_ref(); ref is None when it can't be read."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    flat = re.sub(r"(\d)\s*([.,])\s*(\d{2})\b(?!\d)", r"\1\2\3", flat)    # OCR / copy: '450 . 00' -> '450.00'
    credit = CREDIT_WORDS_RE.search(flat)
    if not credit or DEBIT_WORDS_RE.search(flat):
        return None

    # The credited amount: the one written closest to the 'credited' / 'received' words (not the balance).
    amount, best = None, None
    for m in _CREDIT_AMOUNT_RE.finditer(flat):
        before = flat[max(0, m.start() - 30):m.start()]
        if re.search(r"balance|fee|charge|vat|commission", before, re.I):
            continue
        dist = m.start() - credit.end() if m.start() >= credit.end() else (credit.start() - m.end()) * 2
        if dist > 120:
            continue
        if best is None or dist < best:
            best, amount = dist, _to_amount(m.group("a") or m.group("b"))
    if amount is None:
        return None

    r = Receipt(amount=amount)
    if re.search(r"has been Credited with ETB", flat, re.I) and re.search(r"\bCBE\b|commercial bank", flat, re.I):
        r.bank = "CBE"
    elif re.search(r"You have received ETB", flat, re.I) and re.search(r"tele\s?birr|ethio\s?telecom|transaction number is", flat, re.I):
        r.bank = "telebirr"
    else:
        r.bank = detect_bank(flat)

    t = _CREDIT_TIME_RE.search(flat, credit.start()) or _CREDIT_TIME_RE.search(flat)
    r.time = _credit_time(t.group("t")) if t else None

    bank_rules = r.bank if r.bank in REF_RULES else None
    for m in _CREDIT_REF_RE.finditer(flat):
        ref = extract_ref(m.group("ref"), bank_rules, r.time) or extract_ref(m.group("ref"))
        if ref:
            r.ref = ref
            break
    if not r.ref:
        lead = _CREDIT_LEAD_REF_RE.match(flat)
        ft = _CREDIT_FT_RE.search(flat.upper())
        url = re.search(r"https?://\S+", flat)
        link = from_url(url.group(0).rstrip(".,)")) if url else None
        if lead and valid_ref(lead.group("ref")):
            r.ref = lead.group("ref")
        elif ft:
            r.ref = ft.group(0)
        elif link and link.ref and valid_ref(link.ref):
            r.ref = link.ref
    if not r.bank:
        r.bank = guess_bank_from_ref(r.ref)

    p = _CREDIT_PAYER_RE.search(flat, max(0, credit.start() - 10)) or _CREDIT_PAYER_RE.search(flat)
    if p:
        payer = p.group("payer").strip(" .-")
        if payer and not re.match(r"(?:your|the|a|an|account|acc|bank)\b", payer, re.I):
            r.payer = payer
    a = _CREDIT_ACCOUNT_RE.search(flat)
    if a:
        r.receiver_account = re.sub(r"[xX]", "*", a.group("acct") or a.group("acct2"))
    return r


# ------------------------------------------------------------------ is it really the owner's money?
def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def account_matches(shown: str | None, accounts: list[str] | None = None) -> bool | None:
    """Compares a (usually masked) account like 'ETB-6076', '1*********6076' or '2519****3344'."""
    acc_list = accounts if accounts is not None else config.MY_ACCOUNTS
    if not acc_list or not shown:
        return None
    groups = re.findall(r"\d+", shown)
    tail = groups[-1] if groups else ""
    if len(tail) < 3:
        return None
    for acc in acc_list:
        clean_acc = re.sub(r"\D", "", acc)
        n = min(len(tail), len(clean_acc), 9)
        if clean_acc and tail[-n:] == clean_acc[-n:]:
            return True
    return False


def name_matches(name: str | None, names: list[str] | None = None) -> bool | None:
    name_list = names if names is not None else config.MY_NAMES
    if not name_list or not name:
        return None
    words = set(re.findall(r"[a-z]+", name.lower()))
    if len(words) == 1:
        # Only a first name on the receipt (common on telebirr). A match can't prove the money is
        # ours (leave it to the bank check); a name that is none of the owner's names is a mismatch.
        mine_words = {w for n in name_list for w in re.findall(r"[a-z]+", n.lower())}
        if words & mine_words:
            return None
        # A name the photo reader garbled slightly ("TILAHUM" for "Tilahun") isn't proof of fraud.
        (word,) = words
        if any(difflib.SequenceMatcher(None, word, w).ratio() >= 0.8 for w in mine_words):
            return None
        return False
    for mine in name_list:
        my_words = set(re.findall(r"[a-z]+", mine.lower()))
        if my_words and len(words & my_words) >= min(2, len(my_words)):
            return True
    return False


def receiver_ok(r: Receipt, accounts: list[str] | None = None, names: list[str] | None = None) -> bool | None:
    acc = account_matches(r.receiver_account, accounts)
    nm = name_matches(r.receiver, names)
    if acc is False:
        return False
    if nm is False and acc is None:
        return False
    if acc is True:
        if nm is False:
            return False
        return True
    if nm is True:
        return True
    return None


FRAUD_FLAG = "FRAUD: paid to a different account, not the store's"


def receiver_label(r: Receipt) -> str:
    return " ".join(x for x in (r.receiver, f"({r.receiver_account})" if r.receiver_account else None) if x) or "?"


def offline_flags(r: Receipt, accounts: list[str] | None = None, names: list[str] | None = None) -> list[str]:
    """Problems visible on the receipt itself."""
    flags = []
    if receiver_ok(r, accounts, names) is False:
        flags.append(f"Paid to {receiver_label(r)} — not the business account!")
    if r.time:
        now = config.now_utc()
        if now - r.time > timedelta(hours=config.MAX_RECEIPT_AGE_HOURS):
            flags.append(f"Old receipt: dated {r.time.astimezone(config.TZ):%Y-%m-%d %H:%M}")
        elif r.time - now > timedelta(minutes=15):
            flags.append(f"Receipt time is in the future ({r.time:%Y-%m-%d %H:%M})")
    if r.url and r.url.lower().startswith(("http://", "https://")):
        u = urlparse(r.url)
        host = (u.hostname or "").lower()
        is_known = any(host == h or host.endswith("." + h) for h in HOSTS)
        if not is_known:
            flags.append(f"Suspicious QR link ({host}) — not from an authorized Ethiopian bank!")
    return flags


# ------------------------------------------------------------------ online checks
async def _get(url: str, insecure_fallback: bool = False) -> tuple[int, bytes]:
    timeout = aiohttp.ClientTimeout(total=config.BANK_TIMEOUT)
    headers = {"User-Agent": "Mozilla/5.0 (receipt-checker)"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as s:
        try:
            async with s.get(url) as resp:
                return resp.status, await resp.read()
        except aiohttp.ClientSSLError:
            if not insecure_fallback:
                raise
            # Some bank receipt sites have broken certificate chains; it's a read-only public receipt.
            async with s.get(url, ssl=False) as resp:
                return resp.status, await resp.read()


def _pdf_text(data: bytes) -> str:
    if PdfReader is None:
        return ""
    try:
        return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    except Exception:  # noqa: BLE001
        return ""


def parse_cbe_pdf(text: str, ref: str) -> Receipt:
    flat = re.sub(r"[ \t]+", " ", text)

    def grab(label: str) -> str | None:
        m = re.search(label + r"\s*:?\s*([^\n]+)", flat, re.I)
        return m.group(1).strip() if m else None

    r = Receipt(bank="CBE", ref=ref)
    r.payer = grab(r"\bPayer\b")
    r.receiver = grab(r"\bReceiver\b")
    accounts = re.findall(r"\bAccount\b\s*:?\s*([\d*][\d* ]{3,})", flat, re.I)
    if len(accounts) >= 2:
        r.receiver_account = accounts[1].strip()
    r.amount = _to_amount(grab(r"Transferred Amount"))
    r.time = parse_time(grab(r"Payment Date\s*&\s*Time"))
    return r


async def _check_cbe(r: Receipt, cbe_accounts: list[str] | None = None) -> Receipt | None:
    """The bank's receipt, None if CBE clearly says it doesn't exist (for every account tried),
    BankUnavailable if any attempt got no clear answer."""
    cbe_accs = cbe_accounts if cbe_accounts is not None else config.CBE_ACCOUNTS
    suffixes = [r.suffix] if r.suffix else []
    suffixes += [acc[-8:] for acc in cbe_accs if len(acc) >= 8]
    unclear = None   # why an attempt gave no definite answer
    for suffix in dict.fromkeys(suffixes):
        url = f"https://apps.cbe.com.et:100/?id={r.ref}{suffix}"
        try:
            status, body = await _get(url, insecure_fallback=True)
        except asyncio.TimeoutError:
            unclear = "no answer (timeout)"
            continue
        except aiohttp.ClientError as e:
            log.warning("CBE check failed for %s: %r", r.ref, e)
            unclear = f"could not connect ({e.__class__.__name__})"
            continue
        if status == 200 and body.startswith(b"%PDF"):
            found = parse_cbe_pdf(_pdf_text(body), r.ref)
            found.url = url
            return found
        if status == 404 or (status == 200 and NOT_FOUND_RE.search(body[:20000].decode("utf-8", "ignore"))):
            continue     # CBE says: no such transaction for this account
        unclear = _unavailable_reason(status) if status != 200 else "unexpected page instead of the receipt PDF"
        log.warning("CBE check for %s%s: %s", r.ref, suffix, unclear)
    if unclear:
        raise BankUnavailable(unclear)
    return None


TELEBIRR_LABELS = ["payer name", "credited party name", "credited party account no", "transaction status",
                   "settled amount", "payment date", "invoice no", "receipt no", "total paid"]


def parse_telebirr_html(page: str, ref: str) -> Receipt | None:
    def clean(cell: str) -> str:
        return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", cell))).strip()

    rows = [[clean(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I)]

    def is_label(s: str) -> bool:
        return any(lbl in s.lower() for lbl in TELEBIRR_LABELS)

    def find(label: str) -> str | None:
        for ri, row in enumerate(rows):
            for ci, cell in enumerate(row):
                if label in cell.lower():
                    if ci + 1 < len(row) and row[ci + 1] and not is_label(row[ci + 1]):
                        return row[ci + 1]          # value to the right
                    if ri + 1 < len(rows) and ci < len(rows[ri + 1]) and not is_label(rows[ri + 1][ci]):
                        return rows[ri + 1][ci]     # value in the row below
        return None

    amount = _to_amount(find("settled amount"))
    if amount is None and ref.lower() not in page.lower():
        return None
    return Receipt(bank="telebirr", ref=ref, amount=amount, payer=find("payer name"),
                   receiver=find("credited party name"), receiver_account=find("credited party account no"),
                   time=parse_time(find("payment date")), status=find("transaction status"))


async def _check_telebirr(r: Receipt) -> Receipt | None:
    """The bank's receipt, None if telebirr clearly says it doesn't exist, BankUnavailable otherwise."""
    url = f"https://transactioninfo.ethiotelecom.et/receipt/{r.ref}"
    status, body = await _get(url)
    if status not in (200, 404):
        log.warning("telebirr check for %s: HTTP %s", r.ref, status)
        raise BankUnavailable(_unavailable_reason(status))
    page = body.decode("utf-8", "ignore")
    if status == 200:
        found = parse_telebirr_html(page, r.ref)
        if found:
            found.url = url
            return found
    if status == 404 or NOT_FOUND_RE.search(page):
        return None
    # 200 but neither a receipt nor a clear "not found": maintenance page, captcha, changed layout...
    log.warning("telebirr check for %s: unreadable page (%d bytes)", r.ref, len(body))
    raise BankUnavailable("unexpected page instead of the receipt")


# ------------------------------------------------------------------ receipt links opened in a browser
BROWSER_HOSTS = {"mbreciept.cbe.com.et", "mbreceipt.cbe.com.et"}
JSON_KEYS = {
    "ref": {"transactionid", "txnid", "reference", "referenceno", "referencenumber", "refno", "ftnumber",
            "transactionreference", "transactionref", "trxref", "trxid", "ftreference"},
    "amount": {"amount", "transferredamount", "transactionamount", "txnamount", "debitamount", "creditamount",
               "transferamount"},
    "receiver": {"receivername", "creditaccountname", "beneficiaryname", "creditedpartyname", "receiver",
                 "beneficiary", "creditorname", "toaccountname", "toname"},
    "receiver_account": {"receiveraccount", "creditaccount", "creditaccountnumber", "beneficiaryaccount",
                         "toaccount", "toaccountnumber", "creditedaccount", "receiveraccountnumber"},
    "payer": {"payername", "debitaccountname", "sendername", "payer", "debtorname", "fromaccountname", "fromname"},
    "time": {"transactiondate", "paymentdate", "transactiontime", "datetime", "valuedate", "date", "createdat"},
}


def is_browser_link(url: str | None) -> bool:
    return bool(url) and (urlparse(url).hostname or "").lower() in BROWSER_HOSTS


def parse_json_payloads(payloads: list) -> Receipt:
    """Receipt fields from JSON the receipt page downloaded (field names vary, so match loosely)."""
    values: dict[str, object] = {}

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                key = re.sub(r"[^a-z]", "", str(k).lower())
                if isinstance(v, (dict, list)):
                    walk(v)
                elif v not in (None, ""):
                    for name, keys in JSON_KEYS.items():
                        if key in keys and name not in values:
                            values[name] = v
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    for p in payloads:
        walk(p.get("data"))
    ref = str(values.get("ref") or "").strip().upper() or None
    return Receipt(ref=ref, amount=_to_amount(str(values.get("amount") or "")),
                   receiver=str(values["receiver"]).strip() if values.get("receiver") else None,
                   receiver_account=str(values["receiver_account"]) if values.get("receiver_account") else None,
                   payer=str(values["payer"]).strip() if values.get("payer") else None,
                   time=parse_time(values.get("time")))


async def _check_receipt_page(r: Receipt) -> tuple[Receipt | None, str]:
    """Opens the receipt link like a phone would and reads it. Returns (receipt or None, page text)."""
    import parsing  # local import: parsing imports this module
    import receipt_browser

    page = await receipt_browser.open_page(r.url)
    text = page.all_text()
    found = parse_text(page.text)                       # "ETB 100.00 has been debited from … for …"
    found.merge(parse_json_payloads(page.json_payloads))
    found.merge(parse_cbe_pdf(page.text, None))         # "Receiver … Transferred Amount …" style labels
    for pdf in page.pdfs:
        pdf_text = _pdf_text(pdf)
        found.merge(parse_text(pdf_text)).merge(parse_cbe_pdf(pdf_text, None))
        text += "\n" + pdf_text
    if not found.ref:
        m = re.search(r"\bFT[A-Z0-9]{10}\b", text)
        found.ref = m.group(0) if m else None
    if found.amount is None:
        found.amount = parsing.find_amount(page.text)
    if not found.ref and found.amount is None:
        return None, text
    found.bank, found.url = "CBE", r.url
    return found, text


def _compare(bank: str, found: Receipt, claimed: float | None, expected_ref: str | None = None,
             accounts: list[str] | None = None, names: list[str] | None = None) -> BankCheck:
    m = config.money
    problems = []
    if found.status and found.status.lower() not in ("completed", "success", "successful"):
        problems.append(f"status is '{found.status}'")
    if expected_ref and found.ref and not same_ref(expected_ref, found.ref):
        problems.append(f"bank code {found.ref} ≠ code on the receipt {expected_ref}")
    if found.amount is not None and claimed is not None and abs(found.amount - claimed) > 0.009:
        problems.append(f"bank amount {m(found.amount)} ≠ claimed {m(claimed)}")
    if receiver_ok(found, accounts, names) is False:
        problems.append(f"paid to {receiver_label(found)}, not the business account")
    warnings = []    # a genuine receipt submitted late is not fraud — the owner decides
    if found.time and config.now_utc() - found.time > timedelta(hours=config.MAX_RECEIPT_AGE_HOURS):
        warnings.append(f"Old receipt: dated {found.time.astimezone(config.TZ):%Y-%m-%d %H:%M}")
    if problems:
        return BankCheck("mismatch", f"{bank}: " + "; ".join(problems), found, warnings)
    msg = f"{bank} confirmed"
    msg += f": {m(found.amount)}" if found.amount is not None else " (amount not readable)"
    if found.receiver:
        msg += f" to {found.receiver}"
    if warnings:
        msg += " — " + "; ".join(warnings)
    return BankCheck("ok", msg, found, warnings)


async def check_online(r: Receipt, claimed: float | None, accounts: list[str] | None = None,
                       names: list[str] | None = None, bank_guessed: bool | None = None) -> BankCheck:
    """Looks the transaction up with the bank and compares amount, receiver and date.

    First the bot's own direct check (CBE, telebirr, CBE receipt links). When that has no clear answer
    (bank not supported, site down or blocking this server), cheki is asked — it covers many more
    payment systems. A clear answer (confirmed / mismatch / not found) from either one is final.
    """
    if not config.BANK_CHECK:
        return BankCheck("unsupported", "Automatic bank check is turned off")
    if bank_guessed is None:
        bank_guessed = not r.bank
    if not r.bank:
        r.bank = guess_bank_from_ref(r.ref)
    direct = await _check_direct(r, claimed, accounts, names)
    if direct.status in ("ok", "mismatch", "not_found"):
        return direct
    import cheki  # local import: cheki imports this module
    if not cheki.enabled():
        return direct
    try:
        via = await cheki.check(r, claimed, accounts, names, bank_guessed=bank_guessed)
    except Exception as e:  # noqa: BLE001 - never let the second opinion break the first
        log.warning("cheki check crashed: %r", e)
        return direct
    if via is None:
        return direct
    if via.status in ("ok", "mismatch", "not_found"):
        return via
    # Neither gave a clear answer: show the direct reason unless the bank simply isn't supported directly.
    return via if direct.status == "unsupported" else direct


async def _check_direct(r: Receipt, claimed: float | None, accounts: list[str] | None = None,
                        names: list[str] | None = None) -> BankCheck:
    """The bot's own check on the bank's public receipt pages (CBE, telebirr, CBE receipt links)."""
    bank = r.bank or guess_bank_from_ref(r.ref)

    if is_browser_link(r.url):
        import receipt_browser
        if not receipt_browser.AVAILABLE:
            return BankCheck("unsupported", f"{bank}: receipt browser not installed — run start.bat again")
        try:
            found, text = await _check_receipt_page(r)
        except Exception as e:  # noqa: BLE001 - browser/network problems
            log.warning("Opening receipt link %s failed: %r", r.url, e)
            return BankCheck("error", f"{bank}: could not open the receipt link ({e.__class__.__name__}) — try again")
        if found is None:
            if re.search(r"not found|invalid|expired|does not exist", text, re.I):
                return BankCheck("not_found", f"{bank}: the bank says this receipt does not exist")
            return BankCheck("error", f"{bank}: receipt page opened but couldn't be read (saved for review)")
        return _compare(bank, found, claimed, r.ref, accounts=accounts, names=names)

    if not r.ref:
        if r.url:
            return BankCheck("unsupported", f"{bank or 'Bank'}: transaction code not read — open the bank receipt link "
                                            "to check, or have the waiter type the code")
        return BankCheck("unsupported", "No transaction code to check")

    cbe_accs = [re.sub(r"\D", "", a) for a in (accounts or config.CBE_ACCOUNTS) if len(re.sub(r"\D", "", a)) == 13 and re.sub(r"\D", "", a).startswith("1")]
    if bank == "CBE" and not (r.suffix or cbe_accs):
        return BankCheck("unsupported", "CBE: add your 13-digit CBE account to enable automatic bank checks")
    
    if bank == "CBE":
        checker_func = lambda rec: _check_cbe(rec, cbe_accounts=cbe_accs)
    elif bank == "telebirr":
        checker_func = _check_telebirr
    else:
        checker_func = None

    if checker_func is None:
        return BankCheck("unsupported", f"{bank or 'This bank'}: no automatic check — owner checks manually")
    try:
        found = await checker_func(r)
    except BankUnavailable as e:
        return BankCheck("error", f"{bank}: no clear answer from the bank site ({e}) — "
                                  "this is NOT a 'not found'; check again later")
    except asyncio.TimeoutError:
        return BankCheck("error", f"{bank}: bank site did not answer (try again later)")
    except aiohttp.ClientError as e:
        log.warning("%s check failed for %s: %r", bank, r.ref, e)
        return BankCheck("error", f"{bank}: could not reach the bank site ({e.__class__.__name__})")
    if found is None:
        return BankCheck("not_found", f"{bank}: transaction {r.ref} NOT FOUND at the bank")
    return _compare(bank, found, claimed, r.ref, accounts=accounts, names=names)
