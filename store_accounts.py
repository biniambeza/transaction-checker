"""Checks the payment accounts and account holder names a store owner saves (bot commands and dashboard).

A store's accounts are kept as one comma list (businesses.accounts): the CBE account (13 digits starting
with 1), the telebirr number (stored as 09xxxxxxxx / 07xxxxxxxx) and any other bank accounts (6-20 digits).
"""
import re

CBE_EXAMPLE = "1000123456789"
PHONE_EXAMPLE = "0911223344"
NAME_EXAMPLE = "Abebe Kebede"


def digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _compact(raw: str | None) -> str:
    """'1000 1234-56789' -> '1000123456789' (spaces, dashes, dots and slashes removed)."""
    return re.sub(r"[\s\-./]", "", raw or "")


def is_cbe(d: str) -> bool:
    return len(d) == 13 and d.startswith("1") and d.isdigit()


def is_phone(d: str) -> bool:
    return bool(re.fullmatch(r"0[79]\d{8}|251[79]\d{8}|[79]\d{8}", d or ""))


def looks_like_bad_cbe(d: str) -> bool:
    """A number that is probably a mistyped CBE account: starts with 1 and has one digit too many/few."""
    return d.isdigit() and d.startswith("1") and len(d) in (12, 14)


# ------------------------------------------------------------------ one field at a time: (clean value, error)
def clean_cbe(raw: str | None) -> tuple[str | None, str | None]:
    s = _compact(raw)
    if not s:
        return None, f"Enter your CBE account number, e.g. {CBE_EXAMPLE}."
    if not s.isdigit():
        return None, f"A CBE account number has only digits, e.g. {CBE_EXAMPLE}."
    if len(s) != 13:
        return None, f"CBE account numbers have 13 digits, e.g. {CBE_EXAMPLE} — yours has {len(s)}."
    if not s.startswith("1"):
        return None, (f"CBE account numbers start with 1, e.g. {CBE_EXAMPLE} — please check the number "
                      "in your CBE app or passbook.")
    return s, None


def clean_phone(raw: str | None) -> tuple[str | None, str | None]:
    """telebirr number in any common form -> '09xxxxxxxx' / '07xxxxxxxx'."""
    s = re.sub(r"[\s\-().]", "", raw or "")
    if not s:
        return None, f"Enter your telebirr phone number, e.g. {PHONE_EXAMPLE}."
    s = s[1:] if s.startswith("+") else s
    if s.isdigit():
        if len(s) == 12 and s.startswith("251"):
            s = "0" + s[3:]
        elif len(s) == 9:
            s = "0" + s
        if re.fullmatch(r"0[79]\d{8}", s):
            return s, None
    return None, (f"telebirr numbers look like {PHONE_EXAMPLE} (10 digits starting with 09 or 07) "
                  "or +251911223344.")


def clean_other(raw: str | None) -> tuple[list[str], str | None]:
    """Other bank accounts (Abyssinia, Dashen, Awash…): any 6-20 digit numbers, separated by commas."""
    out: list[str] = []
    for part in re.split(r"[,;\n]+", raw or ""):
        if not part.strip():
            continue
        s = _compact(part)
        if not s.isdigit() or not 6 <= len(s) <= 20:
            return [], (f"'{part.strip()[:30]}' is not a bank account number. Use 6 to 20 digits and separate "
                        "several accounts with commas.")
        if s not in out:
            out.append(s)
    return out, None


def split_names(names: str | None) -> list[str]:
    return [n.strip() for n in (names or "").split(",") if n.strip()]


def clean_names(raw: str | None) -> str:
    return ", ".join(dict.fromkeys(re.sub(r"\s+", " ", n) for n in split_names(raw)))


def _words(s: str | None) -> set[str]:
    return set(re.findall(r"[^\W_]+", (s or "").lower()))


def looks_like_store_name(name: str, store_name: str | None) -> bool:
    """'Future works' for the store 'Future Works Cafe' (one name's words all inside the other's)."""
    a, b = _words(name), _words(store_name)
    return bool(a and b) and (a <= b or b <= a)


def name_warnings(names: str | None, store_name: str | None) -> list[str]:
    """Advice (never a block) about the account holder names: the store name or a single word are
    usually not what banks print as the receiver."""
    out = []
    for n in split_names(names):
        if len(re.findall(r"[^\W\d_]+", n)) < 2:
            out.append(f"“{n}” is only one word. Use the full name exactly as printed on receipts "
                       f"(e.g. {NAME_EXAMPLE}).")
        elif looks_like_store_name(n, store_name):
            out.append(f"“{n}” looks like your store's name. Receipts show the account holder's name "
                       f"(e.g. {NAME_EXAMPLE}) — use that name, or genuine receipts may be rejected.")
    return out


# ------------------------------------------------------------------ the saved comma list
def split_accounts(accounts: str | None) -> dict:
    """{'cbe': str, 'telebirr': str, 'other': [..], 'bad_cbe': str, 'raw': str} from businesses.accounts."""
    cbe = telebirr = bad_cbe = ""
    other: list[str] = []
    seen = set()
    for a in (accounts or "").split(","):
        d = digits(a)
        if not d or d in seen:
            continue
        seen.add(d)
        if is_cbe(d) and not cbe:
            cbe = d
        elif is_phone(d) and not telebirr:
            telebirr = clean_phone(d)[0] or d
        elif looks_like_bad_cbe(d) and not bad_cbe:
            bad_cbe = d
        else:
            other.append(d)
    return {"cbe": cbe, "telebirr": telebirr, "other": other, "bad_cbe": bad_cbe, "raw": accounts or ""}


def join_accounts(cbe: str | None, telebirr: str | None, other: list[str] | None) -> str:
    return ",".join(dict.fromkeys(x for x in [cbe, telebirr, *(other or [])] if x))


def settings_problems(biz: dict) -> list[str]:
    """Problems with what a store has saved (shown to the owner in /start, /mybusiness and the dashboard)."""
    split = split_accounts(biz.get("accounts"))
    out = []
    if split["bad_cbe"] and not split["cbe"]:
        out.append(f"Your saved CBE account {split['bad_cbe']} has {len(split['bad_cbe'])} digits — CBE accounts "
                   f"have 13 (e.g. {CBE_EXAMPLE}). CBE receipts can't be checked with the bank until it is fixed.")
    if not (split["cbe"] or split["bad_cbe"] or split["telebirr"] or split["other"]):
        out.append("No payment account saved yet, so the bot can't see whether money reached you.")
    if not split_names(biz.get("names")):
        out.append(f"No account holder name saved. Add the name exactly as printed on receipts "
                   f"(e.g. {NAME_EXAMPLE}).")
    out += name_warnings(biz.get("names"), biz.get("name"))
    return out


def short_problems(biz: dict) -> list[str]:
    """The same problems in a few words (for /start and the nightly report)."""
    split = split_accounts(biz.get("accounts"))
    out = []
    if split["bad_cbe"] and not split["cbe"]:
        out.append(f"CBE account has {len(split['bad_cbe'])} digits (needs 13)")
    if not (split["cbe"] or split["bad_cbe"] or split["telebirr"] or split["other"]):
        out.append("no payment account saved")
    names = split_names(biz.get("names"))
    if not names:
        out.append("no account holder name")
    elif name_warnings(biz.get("names"), biz.get("name")):
        out.append("account holder name looks wrong")
    return out
