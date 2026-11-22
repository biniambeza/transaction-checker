"""Read QR codes / screenshot text and pull out transaction references and amounts."""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, urlparse

import cv2
import numpy as np

import banks

try:  # optional: OCR of receipt screenshots (needs the Tesseract program installed)
    import os
    import shutil

    import pytesseract

    if not shutil.which("tesseract"):  # Windows installer doesn't add itself to PATH
        for candidate in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                          os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe")):
            if os.path.exists(candidate):
                pytesseract.pytesseract.tesseract_cmd = candidate
                break
    pytesseract.get_tesseract_version()
    OCR_AVAILABLE = True
except Exception:  # noqa: BLE001
    OCR_AVAILABLE = False

CURRENCIES = r"ETB|BIRR|BR|USD|KES|KSH|NGN|GHS|UGX|TZS|RWF|ZAR|INR|PKR|EUR|GBP|AED|SAR"
SYMBOLS = r"[$€£₦₹]"
NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"

AMOUNT_LABEL_RE = re.compile(rf"\b(?:amount|total|paid|debited|credited)\b[^\d\n]{{0,15}}?{NUM}", re.I)
CURRENCY_AMOUNT_RE = re.compile(
    rf"(?<![A-Za-z])(?:{CURRENCIES})\.?:?\s?{NUM}|{SYMBOLS}\s?{NUM}|{NUM}\s?(?:{CURRENCIES})(?![A-Za-z])", re.I
)
PLAIN_AMOUNT_RE = re.compile(
    rf"\s*(?:(?:{CURRENCIES})\.?\s?|{SYMBOLS}\s?)?{NUM}\s*(?:{CURRENCIES})?\.?\s*", re.I
)
REF_LABEL_RE = re.compile(
    r"\b(?:transaction|trans|txn|trx|tx|reference|ref|receipt|confirmation|invoice|tid)\b\.?\s*"
    r"(?:id|no|number|code|#)?\.?\s*[:#=\-]?\s*([A-Z0-9][A-Z0-9\-]{3,39})",
    re.I,
)
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z0-9][A-Z0-9\-]{5,39}(?![A-Za-z0-9])", re.I)
DATE_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4}")

REF_KEYS = {"id", "ref", "reference", "tx", "txn", "trx", "txid", "tid", "trxid", "transaction",
            "transactionid", "transaction_id", "receipt", "receiptno", "refno", "reference_no"}
AMOUNT_KEYS = {"amount", "amt", "total", "value"}


# ------------------------------------------------------------------ helpers
def _first_group(m: re.Match) -> str | None:
    return next((g for g in m.groups() if g), None)


def to_amount(s: str | None) -> float | None:
    if not s:
        return None
    try:
        v = float(str(s).replace(",", ""))
    except ValueError:
        return None
    return round(v, 2) if 0 < v < 1e10 else None


def looks_like_ref(token: str, strict: bool = False) -> bool:
    t = token.strip("-")
    if not 6 <= len(t) <= 40 or not any(c.isdigit() for c in t) or DATE_RE.fullmatch(t):
        return False
    if banks.ref_problem(t.replace("-", "").upper()):   # phone / account / date / 'ETB100' ...
        return False
    if not any(c.isalpha() for c in t):
        # digits-only references must be long when we're guessing without a label
        return len(t.replace("-", "")) >= (10 if strict else 6)
    return True


def normalize_ref(ref: str) -> str:
    return ref.strip("-").upper()


def find_ref(text: str, fallback: bool = True) -> str | None:
    for m in REF_LABEL_RE.finditer(text or ""):
        if looks_like_ref(m.group(1)):
            return normalize_ref(m.group(1))
    if fallback:
        for m in TOKEN_RE.finditer(text or ""):
            if looks_like_ref(m.group(0), strict=True):
                return normalize_ref(m.group(0))
    return None


NOT_THE_PAYMENT_RE = re.compile(
    r"balance|charge|fee|vat|commission|disaster|levy|total amount debited|total paid|debited:", re.I)


def find_amount(text: str) -> float | None:
    """The transferred amount — skips fees, VAT, balances and 'total debited' (which includes fees).
    Amounts written with cents ('100.00') are preferred over bare numbers (often account digits)."""
    text = text or ""
    for need_cents in (True, False):
        for rx in (AMOUNT_LABEL_RE, CURRENCY_AMOUNT_RE):
            for m in rx.finditer(text):
                number_start = next(m.start(i) for i in range(1, len(m.groups()) + 1) if m.group(i))
                # look back on the same line only ('Amount: ETB 800' under 'Total Amount Debited: ...'),
                # or the previous line too when a bare 'ETB 0.08' starts the line (wrapped 'VAT (15%) of')
                line_start = text.rfind("\n", 0, m.start()) + 1
                if rx is CURRENCY_AMOUNT_RE and not text[line_start:m.start()].strip():
                    line_start = 0
                if NOT_THE_PAYMENT_RE.search(text[max(line_start, m.start() - 30):number_start]):
                    continue
                number = _first_group(m)
                if need_cents and "." not in number:
                    continue
                value = to_amount(number)
                if value:
                    return value
    return None


def plain_amount(text: str) -> float | None:
    """'450', '1,250.50', 'ETB 300' -> number. Long digit strings are treated as codes, not amounts."""
    m = PLAIN_AMOUNT_RE.fullmatch(text or "")
    if not m:
        return None
    digits = m.group(1).replace(",", "").split(".")[0]
    return to_amount(m.group(1)) if len(digits) <= 8 else None


# ------------------------------------------------------------------ typed messages
def _complete_ref(text: str, ref: str | None) -> str | None:
    """A code typed with a space inside ('FT2631 13HT19') -> the whole code, when the piece alone isn't valid."""
    if not ref or banks.valid_ref(banks.normalize_ref(ref)):
        return ref
    pos = text.upper().find(ref.upper())
    return (banks.extract_ref(text[pos:]) if pos >= 0 else None) or ref


def parse_text_entry(text: str) -> tuple[str | None, float | None]:
    """'FT25123ABC 450' / '450 FT25123ABC' / a forwarded bank SMS -> (ref, amount)."""
    text = (text or "").strip()
    ref, amount = find_ref(text, fallback=False), find_amount(text)
    if ref or amount:
        return _complete_ref(text, ref or find_ref(text, fallback=True)), amount

    tokens = [t.strip(".;:") for t in text.split()]
    ref_tok = next((t for t in tokens if looks_like_ref(t)), None)
    for t in tokens:
        if t is ref_tok or banks.ref_problem(t) or len(t.replace(",", "").split(".")[0]) > 8:
            continue        # phone numbers / long codes are not amounts
        if re.fullmatch(NUM, t):
            amount = to_amount(t)
            break
    return _complete_ref(text, normalize_ref(ref_tok) if ref_tok else None), amount


URL_RE = re.compile(r"\bhttps?://[^\s<>\"'`]+", re.I)
# Bank links written without 'https://' (some SMS do that); only official bank hosts, and only with a path.
BARE_LINK_RE = re.compile(
    r"(?<![\w./@-])(?:[a-z0-9-]+\.)*(?:" + "|".join(re.escape(h) for h in banks.HOSTS) + r")(?::\d+)?/[^\s<>\"'`]+",
    re.I)


def _is_receipt_link(url: str) -> bool:
    """A link to one particular receipt (not a bank's home page like https://www.cbe.com.et/)."""
    u = urlparse(url)
    return bool(u.hostname) and bool(u.path.strip("/") or u.query)


def find_links(text: str) -> list[tuple[str, int, int]]:
    """Receipt links in typed / forwarded text: [(url, start, end)], in order."""
    text = text or ""
    found: list[tuple[str, int, int]] = []
    for rx, prefix in ((URL_RE, ""), (BARE_LINK_RE, "https://")):
        for m in rx.finditer(text):
            if any(s <= m.start() < e for _, s, e in found):
                continue        # part of a link found already
            raw = m.group(0).rstrip(".,;:!?)]}>'\"")
            url = prefix + raw
            if _is_receipt_link(url):
                found.append((url, m.start(), m.start() + len(raw)))
    return sorted(found, key=lambda f: f[1])


def text_receipt(text: str) -> banks.Receipt:
    """Receipt info from typed/forwarded text: bank SMS wording first, then 'CODE AMOUNT'.

    An official bank receipt link in the text (pasted, or inside a forwarded bank SMS) is kept in receipt.url
    and gives the bank (and the code, when the link carries one); links to other websites are ignored."""
    text = text or ""
    links = find_links(text)
    rest = text
    for url, start, end in reversed(links):        # read the code / amount from the words, not the link
        rest = rest[:start] + " " + rest[end:]
    r = banks.parse_text(rest)
    if not r.ref or r.amount is None:
        ref, amount = parse_text_entry(rest)
        r.merge(banks.Receipt(ref=ref, amount=amount))
    if not links:
        return r

    official = next((o for o in (banks.from_url(u) for u, _, _ in links) if o), None)
    if official:
        # The bank's own link decides the bank and the code (a path word like 'aureceipt' is not a code).
        if official.ref and not any(c.isdigit() for c in official.ref):
            official.ref = None
        return official.merge(r)    # what the words add: amount, receiver, time, or the code if the link has none
    # A link to any other website in TEXT is ignored (bank SMS can contain short links or adverts), so it
    # can't turn a genuine forwarded SMS into "fake receipt link" fraud. Unknown links inside a QR code on
    # a screenshot are still flagged (see analyze_image).
    return r


def split_entries(text: str) -> list[tuple[banks.Receipt, str]]:
    """One bank SMS / labelled message / message with a receipt link = one entry; otherwise every line
    is an entry."""
    text = (text or "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if (len(lines) <= 1 or find_links(text) or banks.parse_text(text).ref
            or find_ref(text, fallback=False)):
        return [(text_receipt(text), text)]
    return [(text_receipt(ln), ln) for ln in lines]


# ------------------------------------------------------------------ QR codes
def _read_image(path: str):
    data = np.fromfile(path, dtype=np.uint8)  # works with non-ASCII Windows paths
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def decode_qr(path: str) -> list[str]:
    img = _read_image(path)
    if img is None:
        return []
    det = cv2.QRCodeDetector()
    found: list[str] = []
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    tries = [gray]
    if max(gray.shape[:2]) <= 2000:     # small QR codes read better enlarged
        tries.append(cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))
    for candidate in tries:
        try:
            ok, decoded, _, _ = det.detectAndDecodeMulti(candidate)
            if ok:
                found += [d for d in decoded if d]
        except cv2.error:
            pass
        if not found:
            try:
                d, _, _ = det.detectAndDecode(candidate)
                if d:
                    found.append(d)
            except cv2.error:
                pass
        if found:
            break
    return list(dict.fromkeys(found))


def _parse_tlv(s: str) -> dict[str, str]:
    out, i = {}, 0
    while i + 4 <= len(s):
        tag, length = s[i:i + 2], s[i + 2:i + 4]
        if not length.isdigit():
            break
        n = int(length)
        value = s[i + 4:i + 4 + n]
        if len(value) < n:
            break
        out[tag] = value
        i += 4 + n
    return out


def analyze_qr(data: str) -> tuple[str | None, float | None, str | None]:
    """Returns (ref, amount, note) for one decoded QR string."""
    s = data.strip()

    if s.startswith("000201"):  # EMVCo payment QR (merchant / bank QR standard)
        tlv = _parse_tlv(s)
        extra = _parse_tlv(tlv.get("62", ""))
        ref = extra.get("05") or extra.get("01") or extra.get("07")
        amount = to_amount(tlv.get("54"))
        note = None if (ref or amount) else "This is a merchant payment QR, not a payment receipt."
        return (normalize_ref(ref) if ref and looks_like_ref(ref) else None), amount, note

    if s.lower().startswith(("http://", "https://")):
        official = banks.from_url(s)
        if official:
            return official.ref, official.amount, None
        url = urlparse(s)
        params = parse_qsl(url.query)
        ref = next((v for k, v in params if k.lower() in REF_KEYS and looks_like_ref(v)), None)
        amount = next((to_amount(v) for k, v in params if k.lower() in AMOUNT_KEYS and to_amount(v)), None)
        if not ref:
            ref = next((seg for seg in reversed(url.path.split("/")) if seg and looks_like_ref(seg)), None)
        return (normalize_ref(ref) if ref else None), amount, None

    try:
        obj = json.loads(s)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        flat = {str(k).lower(): str(v) for k, v in obj.items() if not isinstance(v, (dict, list))}
        ref = next((v for k, v in flat.items() if k in REF_KEYS and looks_like_ref(v)), None)
        amount = next((to_amount(v) for k, v in flat.items() if k in AMOUNT_KEYS and to_amount(v)), None)
        return (normalize_ref(ref) if ref else None), amount, None

    return find_ref(s), find_amount(s), None


# ------------------------------------------------------------------ OCR
OCR_MAX_SIDE = 2000          # bigger photos are shrunk first (the server has very little CPU)


def _gray(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    h, w = gray.shape[:2]
    if max(h, w) > OCR_MAX_SIDE:
        f = OCR_MAX_SIDE / max(h, w)
        gray = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    if gray.mean() < 110:      # dark-mode screenshot: Tesseract wants dark text on light paper
        gray = 255 - gray
    return gray


def _deskew(binary):
    """Straighten a slightly rotated photo (cheap: one minAreaRect over the ink pixels)."""
    f = min(1.0, 800 / binary.shape[1])
    small = binary if f == 1.0 else cv2.resize(binary, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    ink = np.column_stack(np.where(small < 128))
    if len(ink) < 200:
        return binary
    angle = cv2.minAreaRect(ink[:, ::-1].astype(np.float32))[-1]
    if angle > 45:
        angle -= 90
    elif angle < -45:
        angle += 90
    if not 0.7 <= abs(angle) <= 15:
        return binary
    h, w = binary.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(binary, m, (w, h), flags=cv2.INTER_LINEAR, borderValue=255)


def _ocr_pass(img, n: int):
    """Pass 1: plain grayscale (small images enlarged). Pass 2 (only when pass 1 missed the code or the
    amount): enlarged, contrast-boosted, binarised and straightened, read as one block of text."""
    gray = _gray(img)
    w = gray.shape[1]
    if n == 1:
        if w < 450:
            gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        return gray, "--psm 3"
    if w < 1000:
        f = min(2.0, 1300 / w)
        gray = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if (binary < 128).mean() > 0.5:   # mostly 'ink' = light text on a dark area
        binary = 255 - binary
    return _deskew(binary), "--psm 6"


def _tesseract(img, n: int) -> str:
    try:
        prepared, config = _ocr_pass(img, n)
        return pytesseract.image_to_string(prepared, config=config)
    except Exception:  # noqa: BLE001
        return ""


def ocr_text(path: str) -> str:
    """Text of the image (first OCR pass only)."""
    if not OCR_AVAILABLE:
        return ""
    img = _read_image(path)
    return "" if img is None else _tesseract(img, 1)


def clean_ocr(text: str) -> str:
    """Undo common OCR slips in money: 'ETBO.08' -> 'ETB0.08', '71 . 00' -> '71.00'."""
    text = re.sub(r"(ETB\s?)[Oo](?=[.,]\d)", r"\g<1>0", text or "", flags=re.I)
    return re.sub(r"(\d)\s+\.\s*(\d{2})\b", r"\1.\2", text)


# ------------------------------------------------------------------ choosing the transaction code
REF_LABEL_RAW_RE = re.compile(
    r"\b(?:transaction|trans|txn|trx|tx|reference|ref|receipt|confirmation|invoice|tid)\b\.?[ \t]*"
    r"(?:id|no|number|code|#)?\.?[ \t]*(?:is[ \t]+)?[:#=\-]?[ \t]*(?P<raw>[A-Za-z0-9|][A-Za-z0-9| \t\-]{3,32})",
    re.I)
NOT_A_REF_CONTEXT_RE = re.compile(
    r"\b(?:tin|vat|reg(?:istration)?|phone|tel|mobile|account|acc|a/c|acct|branch|iban|swift|card)\b\.?\s*"
    r"(?:no|number|#)?\.?\s*:?\s*$", re.I)
TOKEN_SPLIT_RE = re.compile(r"[A-Za-z0-9|]+")


def _ref_bank(ref: str) -> str | None:
    """The bank whose strict format this code has (CBE 'FT…', telebirr, Dashen), else None."""
    if banks.REF_RULES["CBE"].fullmatch(ref):
        return "CBE"
    if banks.TELEBIRR_STRICT_RE.fullmatch(ref) and any(c.isdigit() for c in ref):
        return "telebirr"
    if re.fullmatch(r"\d{3}[A-Z0-9]{13}", ref) and any(c.isalpha() for c in ref):
        return "Dashen"
    return None


def _near_format(ref: str, bank: str | None) -> bool:
    """A code that almost has `bank`'s shape but not quite (OCR added/lost a character)."""
    if bank == "telebirr":
        return 8 <= len(ref) <= 12 and ref[:2].isalpha()
    if bank in ("CBE", "Abyssinia"):
        return ref.startswith("FT")
    return False


def ref_candidates(text: str, bank: str | None = None, when=None) -> tuple[list[tuple[str, int]], list[str]]:
    """All plausible transaction codes in OCR text, best first, plus notes about rejected look-alikes.

    Candidates: codes after a 'Transaction ID / Ref No / Transaction Number' label, and codes that have a
    bank's exact shape anywhere (CBE 'FT' + 10, joined when OCR split it; telebirr). Phone numbers,
    accounts, dates, amounts and numbers labelled TIN/VAT/account/branch are rejected."""
    text = text or ""
    found: list[tuple[str, int, int]] = []          # (ref, score, position)
    rejected: list[str] = []
    unclear: list[str] = []

    def bad_context(pos: int) -> bool:
        line_start = text.rfind("\n", 0, pos) + 1
        return bool(NOT_A_REF_CONTEXT_RE.search(text[max(line_start, pos - 30):pos]))

    def add(ref: str | None, score: int, pos: int) -> None:
        if ref and not any(ref == f[0] for f in found):
            found.append((ref, score + (2 if bank and _ref_bank(ref) == bank else 0), pos))

    # 1) codes after a label
    for m in REF_LABEL_RAW_RE.finditer(text):
        raw = m.group("raw")
        if bad_context(m.start()):
            continue
        ref = banks.extract_ref(raw, bank, when) if bank in banks.REF_RULES else None
        if not ref:
            ref = banks.extract_ref(raw)
            if ref and _near_format(ref, bank):
                unclear.append(f"Transaction code not read clearly ('{ref}') — please type it.")
                continue
        if ref:
            add(ref, 3 if _ref_bank(ref) else 2, m.start())
            continue
        first = re.split(r"[\s\-]+", raw.strip())[0]
        if len(first) >= 5 and any(c.isdigit() for c in first):
            why = banks.ref_problem(re.sub(r"[^A-Za-z0-9]", "", first).upper())
            label = text[m.start():m.start("raw")].strip(" \t:#=-")
            rejected.append(f"Ignored '{first}' after '{label}'"
                            + (f" — looks like a {why}, not a transaction code." if why else
                               " — not a valid transaction code."))

    # 2) codes with a bank's exact shape anywhere on a line
    for line_m in re.finditer(r"[^\n]+", text):
        line, base = line_m.group(0), line_m.start()
        toks = list(TOKEN_SPLIT_RE.finditer(line))
        for i, t in enumerate(toks):
            if bad_context(base + t.start()):
                continue
            tok = t.group(0)
            if re.match(r"F[T1I7|l]", tok, re.I):   # CBE / Abyssinia 'FT…': join pieces split by OCR
                joined, cand = tok, None
                for j in range(i, min(i + 3, len(toks))):
                    if j > i:
                        gap = line[toks[j - 1].end():toks[j].start()]
                        if not re.fullmatch(r"[ \-]{1,2}", gap):
                            break
                        joined += toks[j].group(0)
                    norm = banks.normalize_ref(joined, "CBE")
                    if len(norm) == 12:
                        cand = norm if banks.valid_ref(norm, "CBE") else None
                        break
                    if len(norm) > 12:
                        break
                if cand:
                    add(cand, 2, base + t.start())
                elif 9 <= len(tok) <= 15:
                    unclear.append(f"Transaction code not read clearly ('{tok}') — please type it.")
            elif tok.upper() == tok and 10 == len(tok):   # telebirr codes are upper-case
                cand = banks.normalize_ref(tok, "telebirr", when)
                if (banks.TELEBIRR_STRICT_RE.fullmatch(cand) and sum(c.isalpha() for c in cand) >= 3
                        and any(c.isdigit() for c in cand) and not banks.ref_problem(cand)):
                    add(cand, 1, base + t.start())

    found.sort(key=lambda f: (-f[1], f[2]))
    notes = rejected + ([] if found else unclear)
    return [(f[0], f[1]) for f in found], list(dict.fromkeys(notes))


def _receipt_from_ocr(text: str) -> tuple[banks.Receipt, list[str]]:
    """Receipt fields from one OCR text; the reference is only kept when valid. Returns (receipt, notes)."""
    text = clean_ocr(text)
    r = banks.parse_text(text)
    notes: list[str] = []
    if r.ref and not banks.valid_ref(r.ref):
        r.ref = None
    if not r.ref:
        cands, notes = ref_candidates(text, r.bank, r.time)
        if cands:
            r.ref = cands[0][0]
            if not r.bank:
                r.bank = _ref_bank(r.ref)
    if r.amount is None:
        r.amount = find_amount(text)
    return r, notes


def analyze_image(path: str, caption: str = "") -> dict:
    """Everything we can learn from one receipt photo + the waiter's caption.

    Returns {"receipt": banks.Receipt, "qr_data": [...], "ocr_text": str, "notes": [...], "tamper_flags": [...]}
    The receipt's ref is always None or a code banks.valid_ref() accepts; rejected look-alikes are explained
    in notes. A QR link to an unknown website is kept in receipt.url (so offline_flags can flag it), unless
    an official bank link was found too.
    """
    result = {"qr_data": [], "ocr_text": "", "notes": [], "tamper_flags": []}
    from_image = banks.Receipt()
    other_url = None
    for q in decode_qr(path):
        result["qr_data"].append(q)
        is_link = q.strip().lower().startswith(("http://", "https://"))
        official = banks.from_url(q) if is_link else None
        if official:
            from_image.merge(official)
            continue
        if is_link and not other_url:
            other_url = q.strip()
        ref, amount, note = analyze_qr(q)
        ref = banks.normalize_ref(ref) if ref else None
        if ref and not banks.valid_ref(ref):
            result["notes"].append(f"Ignored '{ref}' from the QR code — not a valid transaction code.")
            ref = None
        from_image.merge(banks.Receipt(ref=ref, amount=amount))
        if note:
            result["notes"].append(note)
    if not from_image.url and other_url:
        from_image.url = other_url      # unknown website: offline_flags reports it as suspicious

    # Screenshot text: amount, receiver and date are usually only written there, not in the QR.
    if OCR_AVAILABLE:
        img = _read_image(path)
        texts, ocr, ocr_notes = [], banks.Receipt(), []
        for n in (1, 2):           # at most 2 OCR passes; the 2nd only if the 1st missed code or amount
            if img is None:
                break
            text = _tesseract(img, n)
            texts.append(text)
            got, notes = _receipt_from_ocr(text)
            ocr.merge(got)
            ocr_notes = ocr_notes or notes
            if (ocr.ref or from_image.ref) and (ocr.amount is not None or from_image.amount is not None):
                break
        result["ocr_text"] = "\n---- 2nd reading ----\n".join(texts)
        if not (ocr.ref or from_image.ref):
            result["notes"] += ocr_notes
        if ocr.ref and from_image.ref and ocr.ref != from_image.ref:
            if banks.same_ref(ocr.ref, from_image.ref):
                ocr.ref = from_image.ref      # only OCR look-alikes (0/O, 1/I...) differ: trust the QR
            else:
                alert = f"Tamper Alert: Code on screen ({ocr.ref}) differs from the QR code ({from_image.ref})!"
                result["notes"].append(alert)
                result["tamper_flags"].append(alert)
        from_image.merge(ocr)

    caption_r = text_receipt(caption) if caption else banks.Receipt()
    if caption_r.ref:
        clean = banks.normalize_ref(caption_r.ref, caption_r.bank)
        if banks.valid_ref(clean):
            caption_r.ref = clean
        else:
            result["notes"].append(f"Ignored '{caption_r.ref}' in the caption — not a valid transaction code.")
            caption_r.ref = None
    if caption_r.amount and from_image.amount and abs(caption_r.amount - from_image.amount) > 0.009:
        result["notes"].append(
            f"Waiter wrote {caption_r.amount:,.2f} but the receipt shows {from_image.amount:,.2f} "
            f"— using {from_image.amount:,.2f} from the receipt.")
    # The amount on the receipt image is what counts; the caption only fills in what the image lacks.
    receipt = from_image.merge(caption_r)
    if not receipt.bank:
        receipt.bank = banks.guess_bank_from_ref(receipt.ref)
    result["receipt"] = receipt
    return result
