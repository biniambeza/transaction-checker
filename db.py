"""SQLite storage for businesses, waiters, submitted payments and multi-period reconciliation."""
import hmac
import re
import secrets
import sqlite3
import threading
from datetime import datetime

import banks
import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    code        TEXT UNIQUE NOT NULL,
    accounts    TEXT,
    names       TEXT,
    currency    TEXT NOT NULL DEFAULT 'ETB',
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS business_owners (
    business_id INTEGER NOT NULL,
    tg_id       INTEGER NOT NULL,
    role        TEXT NOT NULL DEFAULT 'owner',
    joined_at   TEXT NOT NULL,
    PRIMARY KEY (business_id, tg_id)
);
CREATE TABLE IF NOT EXISTS business_waiters (
    business_id  INTEGER NOT NULL,
    tg_id        INTEGER NOT NULL,
    counter_name TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    joined_at    TEXT NOT NULL,
    PRIMARY KEY (business_id, tg_id)
);
CREATE TABLE IF NOT EXISTS users (
    tg_id               INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,
    username            TEXT,
    role                TEXT NOT NULL DEFAULT 'waiter',
    active              INTEGER NOT NULL DEFAULT 1,
    active_business_id  INTEGER,
    is_superadmin       INTEGER NOT NULL DEFAULT 0,
    joined_at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id   INTEGER,
    waiter_id     INTEGER NOT NULL,
    day           TEXT NOT NULL,
    month         TEXT,
    year          TEXT,
    created_at    TEXT NOT NULL,
    kind          TEXT NOT NULL,              -- photo | text
    photo_path    TEXT,
    qr_data       TEXT,
    ocr_text      TEXT,
    raw_text      TEXT,
    tx_ref        TEXT,
    amount        REAL,
    status        TEXT NOT NULL DEFAULT 'pending',   -- pending | verified | rejected
    duplicate_of  INTEGER,
    note          TEXT,
    chat_id       INTEGER,
    reply_msg_id  INTEGER,
    reviewed_at   TEXT
);
CREATE TABLE IF NOT EXISTS days (
    business_id INTEGER NOT NULL DEFAULT 1,
    day         TEXT NOT NULL,
    bank_total  REAL,
    updated_at  TEXT,
    PRIMARY KEY (business_id, day)
);
CREATE TABLE IF NOT EXISTS business_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id         INTEGER NOT NULL,
    user_name     TEXT,
    username      TEXT,
    business_name TEXT NOT NULL,
    category      TEXT,
    phone         TEXT,
    code          TEXT,
    cbe           TEXT,
    telebirr      TEXT,
    names         TEXT,
    status        TEXT NOT NULL DEFAULT 'pending', -- pending | approved | rejected
    created_at    TEXT NOT NULL,
    reviewed_at   TEXT,
    reviewed_by   INTEGER
);
CREATE TABLE IF NOT EXISTS bank_credits (      -- the owner's own bank SMS: "money received" (confirms receipts)
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id      INTEGER NOT NULL,
    bank             TEXT,
    ref              TEXT NOT NULL,
    amount           REAL,
    payer            TEXT,
    receiver_account TEXT,
    received_at      TEXT,                     -- time written in the SMS (or the phone's receive time)
    day              TEXT,                     -- business day the money arrived
    created_at       TEXT NOT NULL,
    source           TEXT NOT NULL DEFAULT 'telegram',   -- telegram | webhook
    sender           TEXT,                     -- SMS sender (webhook only)
    raw_text         TEXT,
    payment_id       INTEGER                   -- the receipt it confirmed; NULL until matched
);
"""
INDEXES = """
CREATE INDEX IF NOT EXISTS ix_payments_biz_day ON payments(business_id, day);
CREATE INDEX IF NOT EXISTS ix_payments_biz_month ON payments(business_id, month);
CREATE INDEX IF NOT EXISTS ix_payments_biz_year ON payments(business_id, year);
CREATE INDEX IF NOT EXISTS ix_payments_biz_ref ON payments(business_id, tx_ref);
CREATE INDEX IF NOT EXISTS ix_payments_ref ON payments(tx_ref);
CREATE INDEX IF NOT EXISTS ix_biz_code ON businesses(code);
CREATE INDEX IF NOT EXISTS ix_biz_waiters_user ON business_waiters(tg_id);
CREATE INDEX IF NOT EXISTS ix_biz_owners_user ON business_owners(tg_id);
CREATE INDEX IF NOT EXISTS ix_biz_req_status ON business_requests(status);
CREATE INDEX IF NOT EXISTS ix_biz_req_user ON business_requests(tg_id);
CREATE INDEX IF NOT EXISTS ix_bank_credits_biz_ref ON bank_credits(business_id, ref);
CREATE INDEX IF NOT EXISTS ix_bank_credits_payment ON bank_credits(payment_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_biz_sms_token ON businesses(sms_token);
"""


NEW_PAYMENT_COLUMNS = {
    "bank": "TEXT", "receipt_url": "TEXT", "payer": "TEXT", "receiver": "TEXT", "receiver_account": "TEXT",
    "receipt_time": "TEXT", "flags": "TEXT", "bank_check": "TEXT", "bank_check_msg": "TEXT", "checked_at": "TEXT",
    "business_id": "INTEGER", "month": "TEXT", "year": "TEXT", "deleted_at": "TEXT",
    "photo_file_id": "TEXT",  # Telegram's id for the photo: lets us fetch it again if the disk was wiped
    "fraud_reason": "TEXT",   # why a payment is in the fraud list (status='rejected'), in plain words
}
NEW_USER_COLUMNS = {
    "active_business_id": "INTEGER", "is_superadmin": "INTEGER NOT NULL DEFAULT 0",
}
NEW_BUSINESS_COLUMNS = {
    "sms_token": "TEXT",   # secret in the store's bank-SMS webhook link (/sms/<token>)
}
PAYMENT_COLUMNS = {
    "waiter_id", "day", "month", "year", "business_id", "created_at", "kind", "photo_path", "qr_data", "ocr_text", "raw_text",
    "tx_ref", "amount", "status", "duplicate_of", "note", "chat_id", "reply_msg_id", "reviewed_at",
} | set(NEW_PAYMENT_COLUMNS)

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def init() -> None:
    global _conn
    _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.executescript(SCHEMA)

    # Migrate columns if existing database
    existing_p = {r[1] for r in _conn.execute("PRAGMA table_info(payments)")}
    for col, typ in NEW_PAYMENT_COLUMNS.items():
        if col not in existing_p:
            _conn.execute(f"ALTER TABLE payments ADD COLUMN {col} {typ}")

    existing_u = {r[1] for r in _conn.execute("PRAGMA table_info(users)")}
    for col, typ in NEW_USER_COLUMNS.items():
        if col not in existing_u:
            _conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")

    existing_b = {r[1] for r in _conn.execute("PRAGMA table_info(businesses)")}
    for col, typ in NEW_BUSINESS_COLUMNS.items():
        if col not in existing_b:
            _conn.execute(f"ALTER TABLE businesses ADD COLUMN {col} {typ}")

    existing_d = {r[1] for r in _conn.execute("PRAGMA table_info(days)")}
    if existing_d and "business_id" not in existing_d:
        _conn.executescript("""
            CREATE TABLE IF NOT EXISTS days_new (
                business_id INTEGER NOT NULL DEFAULT 1,
                day         TEXT NOT NULL,
                bank_total  REAL,
                updated_at  TEXT,
                PRIMARY KEY (business_id, day)
            );
            INSERT OR IGNORE INTO days_new (business_id, day, bank_total, updated_at)
                SELECT 1, day, bank_total, updated_at FROM days;
            DROP TABLE days;
            ALTER TABLE days_new RENAME TO days;
        """)

    _conn.commit()
    _conn.executescript(INDEXES)
    _conn.commit()
    ensure_default_business()


def snapshot_bytes() -> bytes:
    """A consistent copy of the whole database as bytes (safe while the bot is running)."""
    dst = sqlite3.connect(":memory:")
    try:
        with _lock:
            _conn.backup(dst)
        return dst.serialize()
    finally:
        dst.close()


def close() -> None:
    global _conn
    if _conn is not None:
        with _lock:
            _conn.close()
            _conn = None


def photo_file_id(photo_path: str) -> str | None:
    row = _one("SELECT photo_file_id FROM payments WHERE photo_path=? AND photo_file_id IS NOT NULL LIMIT 1",
               (photo_path,))
    return row["photo_file_id"] if row else None


SECRET_COLUMNS = ("sms_token",)   # never handed out with store rows (they reach the dashboard / waiters)


def _raw_query(sql: str, params=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _conn.execute(sql, params).fetchall()]


def _query(sql: str, params=()) -> list[dict]:
    rows = _raw_query(sql, params)
    for r in rows:
        for col in SECRET_COLUMNS:
            r.pop(col, None)
    return rows


def _one(sql: str, params=()) -> dict | None:
    rows = _query(sql, params)
    return rows[0] if rows else None


def _exec(sql: str, params=()) -> int:
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur.lastrowid


def _exec_count(sql: str, params=()) -> int:
    """Like _exec but returns the number of affected rows."""
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur.rowcount


# ---------------------------------------------------------------- superadmin & businesses
def is_superadmin(tg_id: int) -> bool:
    """The admin (platform owner) is whoever is listed in OWNER_IDS in .env."""
    return tg_id in config.OWNER_IDS


def create_business(name: str, code: str | None = None, accounts: str = "", names: str = "",
                    currency: str = "ETB") -> int:
    name = name.strip()
    if not code:
        code = re.sub(r"[^a-z0-9]", "", name.lower())[:16] or "biz"
    code = re.sub(r"[^a-zA-Z0-9_-]", "", code).lower()
    # Ensure code is unique
    base_code = code
    idx = 1
    while _one("SELECT 1 FROM businesses WHERE lower(code)=?", (code,)):
        code = f"{base_code}{idx}"
        idx += 1
    return _exec(
        "INSERT INTO businesses (name, code, accounts, names, currency, active, created_at) VALUES (?,?,?,?,?,1,?)",
        (name, code, accounts.strip(), names.strip(), currency.strip(), config.now_utc().isoformat()),
    )


def get_business(business_id: int | None) -> dict | None:
    if business_id is None:
        return None
    return _one("SELECT * FROM businesses WHERE id=?", (business_id,))


def get_business_by_code(code: str) -> dict | None:
    return _one("SELECT * FROM businesses WHERE lower(code)=?", (code.strip().lower(),))


def list_businesses() -> list[dict]:
    return _query("SELECT * FROM businesses WHERE active=1 ORDER BY id")


def list_all_businesses() -> list[dict]:
    return _query("SELECT * FROM businesses ORDER BY id")


def update_business(business_id: int, **fields) -> None:
    allowed = {"name", "code", "accounts", "names", "currency", "active"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    _exec(f"UPDATE businesses SET {sets} WHERE id=?", (*fields.values(), business_id))


def add_business_owner(business_id: int, tg_id: int, role: str = "owner") -> None:
    _exec("INSERT OR REPLACE INTO business_owners (business_id, tg_id, role, joined_at) VALUES (?,?,?,?)",
          (business_id, tg_id, role, config.now_utc().isoformat()))
    # Set as active business if not set
    u = get_user(tg_id)
    if u and not u.get("active_business_id"):
        set_user_active_business(tg_id, business_id)


def remove_business_owner(business_id: int, tg_id: int) -> None:
    _exec("DELETE FROM business_owners WHERE business_id=? AND tg_id=?", (business_id, tg_id))


def get_business_owners(business_id: int) -> list[dict]:
    return _query("""SELECT bo.*, COALESCE(u.name, CAST(bo.tg_id AS TEXT)) as name, u.username
                     FROM business_owners bo LEFT JOIN users u ON u.tg_id = bo.tg_id
                     WHERE bo.business_id=?""", (business_id,))


def is_business_owner_strict(business_id: int, tg_id: int) -> bool:
    """Strictly checks if user is an assigned owner of this business."""
    return bool(_one("SELECT 1 FROM business_owners WHERE business_id=? AND tg_id=?", (business_id, tg_id)))


def is_business_owner(business_id: int, tg_id: int) -> bool:
    if is_superadmin(tg_id):
        return True
    return is_business_owner_strict(business_id, tg_id)


def set_business_owner(business_id: int, tg_id: int) -> None:
    """Replaces current owners with the specified tg_id."""
    _exec("DELETE FROM business_owners WHERE business_id=?", (business_id,))
    add_business_owner(business_id, tg_id)


def delete_business(business_id: int) -> None:
    """Deactivates a business."""
    _exec("UPDATE businesses SET active=0 WHERE id=?", (business_id,))


def list_all_businesses_with_details() -> list[dict]:
    """Returns all businesses enriched with owners, cashiers count, and transaction stats."""
    businesses = _query("SELECT * FROM businesses ORDER BY id DESC")
    for b in businesses:
        b["owners"] = get_business_owners(b["id"])
        w_cnt = _one("SELECT count(*) as c FROM business_waiters WHERE business_id=? AND active=1", (b["id"],))
        b["waiters_count"] = w_cnt["c"] if w_cnt else 0
        tx_stat = _one("SELECT count(*) as cnt, coalesce(sum(amount), 0) as tot FROM payments "
                         "WHERE business_id=? AND deleted_at IS NULL", (b["id"],))
        b["payments_count"] = tx_stat["cnt"] if tx_stat else 0
        b["payments_total"] = tx_stat["tot"] if tx_stat else 0.0
    return businesses


def get_platform_stats() -> dict:
    """Aggregates platform-wide stats for the bot owner."""
    total_biz = _one("SELECT count(*) as c FROM businesses")["c"]
    active_biz = _one("SELECT count(*) as c FROM businesses WHERE active=1")["c"]
    total_waiters = _one("SELECT count(DISTINCT tg_id) as c FROM business_waiters WHERE active=1")["c"]
    total_tx = _one("SELECT count(*) as c, coalesce(sum(amount), 0) as s FROM payments "
                    "WHERE status='verified' AND deleted_at IS NULL")
    return {
        "total_businesses": total_biz,
        "active_businesses": active_biz,
        "total_cashiers": total_waiters,
        "total_verified_tx": total_tx["c"] if total_tx else 0,
        "total_verified_amount": total_tx["s"] if total_tx else 0.0
    }


def get_user_owned_businesses(tg_id: int) -> list[dict]:
    return _query("""SELECT b.* FROM businesses b
                     JOIN business_owners bo ON bo.business_id = b.id
                     WHERE bo.tg_id=? AND b.active=1 ORDER BY b.name""", (tg_id,))


# ---------------------------------------------------------------- waiters per business
def add_waiter_to_business(business_id: int, tg_id: int, counter_name: str | None = None, active: int = 1) -> None:
    _exec("""INSERT INTO business_waiters (business_id, tg_id, counter_name, active, joined_at)
             VALUES (?,?,?,?,?)
             ON CONFLICT(business_id, tg_id) DO UPDATE SET active=excluded.active,
             counter_name=COALESCE(excluded.counter_name, business_waiters.counter_name)""",
          (business_id, tg_id, counter_name, active, config.now_utc().isoformat()))
    if active:
        set_user_active_business(tg_id, business_id)


def is_waiter_active_in_business(business_id: int, tg_id: int) -> bool:
    row = _one("SELECT active FROM business_waiters WHERE business_id=? AND tg_id=?", (business_id, tg_id))
    return bool(row and row["active"] == 1)


def set_user_active_business(tg_id: int, business_id: int) -> None:
    _exec("UPDATE users SET active_business_id=? WHERE tg_id=?", (business_id, tg_id))


def get_waiter_businesses(tg_id: int) -> list[dict]:
    return _query("""SELECT b.*, bw.counter_name, bw.active as waiter_active
                     FROM business_waiters bw
                     JOIN businesses b ON b.id = bw.business_id
                     WHERE bw.tg_id=? AND bw.active=1 AND b.active=1
                     ORDER BY b.name""", (tg_id,))


def get_waiters_for_business(business_id: int) -> list[dict]:
    return _query("""SELECT bw.*, COALESCE(u.name, CAST(bw.tg_id AS TEXT)) AS user_name, u.username
                     FROM business_waiters bw
                     LEFT JOIN users u ON u.tg_id = bw.tg_id
                     WHERE bw.business_id=? ORDER BY bw.active DESC, bw.counter_name, u.name""", (business_id,))


def set_business_waiter_active(business_id: int, tg_id: int, active: bool) -> bool:
    n = _exec_count("UPDATE business_waiters SET active=? WHERE business_id=? AND tg_id=?",
                    (1 if active else 0, business_id, tg_id))
    return n > 0


def remove_waiter_from_business(business_id: int, tg_id: int) -> bool:
    return _exec_count("DELETE FROM business_waiters WHERE business_id=? AND tg_id=?", (business_id, tg_id)) > 0


def get_owner_business(tg_id: int) -> dict | None:
    """The one active store this person owns, or None."""
    rows = get_user_owned_businesses(tg_id)
    return rows[0] if rows else None


def get_waiter_business(tg_id: int) -> dict | None:
    """The one active store this person is a waiter at, or None."""
    rows = get_waiter_businesses(tg_id)
    return rows[0] if rows else None


# ---------------------------------------------------------------- default business migration
def ensure_default_business() -> None:
    """Upgrades a pre-multi-store database. A fresh, empty database gets no store."""
    row = _one("SELECT id FROM businesses LIMIT 1")
    legacy = _one("SELECT 1 FROM payments WHERE business_id IS NULL LIMIT 1") or \
        _one("SELECT 1 FROM users WHERE role='waiter' LIMIT 1")
    if not row and legacy:
        accounts = ",".join(config.MY_ACCOUNTS)
        names = ",".join(config.MY_NAMES)
        bid = _exec(
            "INSERT INTO businesses (name, code, accounts, names, currency, active, created_at) VALUES (?,?,?,?,?,1,?)",
            ("Main Store", config.JOIN_CODE or "shop2026", accounts, names, config.CURRENCY, config.now_utc().isoformat()),
        )
        for oid in config.OWNER_IDS:
            _exec("INSERT OR IGNORE INTO business_owners (business_id, tg_id, role, joined_at) VALUES (?,?,?,?)",
                  (bid, oid, "owner", config.now_utc().isoformat()))
            _exec("UPDATE users SET is_superadmin=1, active_business_id=? WHERE tg_id=?", (bid, oid))

        _exec("UPDATE payments SET business_id=? WHERE business_id IS NULL", (bid,))
        for p in _query("SELECT id, day FROM payments WHERE month IS NULL OR year IS NULL"):
            day = p["day"]
            _exec("UPDATE payments SET month=?, year=? WHERE id=?", (day[:7], day[:4], p["id"]))

        for w in _query("SELECT tg_id, name FROM users WHERE role='waiter'"):
            _exec("INSERT OR IGNORE INTO business_waiters (business_id, tg_id, counter_name, active, joined_at) VALUES (?,?,?,1,?)",
                  (bid, w["tg_id"], w["name"], config.now_utc().isoformat()))
            _exec("UPDATE users SET active_business_id=? WHERE tg_id=? AND active_business_id IS NULL", (bid, w["tg_id"]))


# ---------------------------------------------------------------- users
def upsert_user(tg_id: int, name: str, username: str | None, role: str) -> None:
    is_admin = 1 if tg_id in config.OWNER_IDS else 0
    _exec(
        """INSERT INTO users (tg_id, name, username, role, active, is_superadmin, joined_at) VALUES (?,?,?,?,1,?,?)
           ON CONFLICT(tg_id) DO UPDATE SET name=excluded.name, username=excluded.username,
                                            role=CASE WHEN users.role='owner' THEN 'owner' ELSE excluded.role END,
                                            active=1""",
        (tg_id, name, username, role, is_admin, config.now_utc().isoformat()),
    )


def get_user(tg_id: int) -> dict | None:
    return _one("SELECT * FROM users WHERE tg_id=?", (tg_id,))


def get_user_by_username(username: str) -> dict | None:
    uname = username.lstrip("@").strip().lower()
    return _one("SELECT * FROM users WHERE lower(username)=?", (uname,))


def set_user_active(tg_id: int, active: bool) -> bool:
    _exec("UPDATE users SET active=? WHERE tg_id=?", (1 if active else 0, tg_id))
    return get_user(tg_id) is not None


# ---------------------------------------------------------------- payments
_PAYMENT_SELECT = """SELECT p.*, COALESCE(bw.counter_name, u.name, CAST(p.waiter_id AS TEXT)) AS waiter_name,
                            b.name AS business_name, b.currency AS business_currency
                     FROM payments p
                     LEFT JOIN users u ON u.tg_id = p.waiter_id
                     LEFT JOIN businesses b ON b.id = p.business_id
                     LEFT JOIN business_waiters bw ON bw.business_id = p.business_id AND bw.tg_id = p.waiter_id"""


def add_payment(**fields) -> int:
    fields = {k: v for k, v in fields.items() if k in PAYMENT_COLUMNS}
    fields.setdefault("created_at", config.now_utc().isoformat())
    day = fields.setdefault("day", config.business_day())
    fields.setdefault("month", day[:7])
    fields.setdefault("year", day[:4])
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    return _exec(f"INSERT INTO payments ({cols}) VALUES ({marks})", tuple(fields.values()))


def update_payment(pid: int, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in PAYMENT_COLUMNS}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    _exec(f"UPDATE payments SET {sets} WHERE id=?", (*fields.values(), pid))


def get_payment(pid: int) -> dict | None:
    return _one(f"{_PAYMENT_SELECT} WHERE p.id=?", (pid,))


def payment_by_reply(chat_id: int, msg_id: int) -> dict | None:
    return _one(f"{_PAYMENT_SELECT} WHERE p.chat_id=? AND p.reply_msg_id=? AND p.deleted_at IS NULL", (chat_id, msg_id))


def last_payment(waiter_id: int, business_id: int | None = None) -> dict | None:
    if business_id is not None:
        return _one(f"{_PAYMENT_SELECT} WHERE p.waiter_id=? AND p.business_id=? AND p.deleted_at IS NULL "
                    "ORDER BY p.id DESC LIMIT 1", (waiter_id, business_id))
    return _one(f"{_PAYMENT_SELECT} WHERE p.waiter_id=? AND p.deleted_at IS NULL ORDER BY p.id DESC LIMIT 1",
                (waiter_id,))


def delete_payment(pid: int) -> None:
    """HARD delete. Not used by any user-facing flow (destroys evidence) - prefer soft_delete_payment."""
    _exec("DELETE FROM payments WHERE id=?", (pid,))
    _exec("UPDATE payments SET duplicate_of=NULL WHERE duplicate_of=?", (pid,))


def soft_delete_payment(pid: int) -> bool:
    """Marks a payment deleted (kept for audit, photo kept). Excluded from all listings/totals."""
    n = _exec_count("UPDATE payments SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                    (config.now_utc().isoformat(), pid))
    return n > 0


def has_duplicates_pointing_to(pid: int) -> bool:
    return bool(_one("SELECT 1 FROM payments WHERE duplicate_of=? AND deleted_at IS NULL LIMIT 1", (pid,)))


def find_duplicate(tx_ref: str, exclude_id: int, business_id: int | None = None) -> tuple[dict | None, bool]:
    """Finds existing payment with tx_ref. Returns (dup_payment, is_same_business)."""
    if not tx_ref:
        return None, False
    row = _one(
        f"{_PAYMENT_SELECT} WHERE p.tx_ref=? AND p.id<>? AND p.status<>'rejected' AND p.deleted_at IS NULL ORDER BY p.id LIMIT 1",
        (tx_ref, exclude_id),
    )
    if not row:
        return None, False
    same_biz = (business_id is None or row.get("business_id") == business_id)
    return row, same_biz


def find_duplicate_url(url: str, exclude_id: int, business_id: int | None = None) -> tuple[dict | None, bool]:
    """Same official receipt link submitted before."""
    if not url:
        return None, False
    row = _one(
        f"{_PAYMENT_SELECT} WHERE p.receipt_url=? AND p.id<>? AND p.status<>'rejected' AND p.deleted_at IS NULL ORDER BY p.id LIMIT 1",
        (url, exclude_id),
    )
    if not row:
        return None, False
    same_biz = (business_id is None or row.get("business_id") == business_id)
    return row, same_biz


def payments_for_period(business_id: int | None, period_type: str = "day", period_value: str = "",
                        waiter_id: int | None = None) -> list[dict]:
    where = ["p.deleted_at IS NULL"]
    params = []
    if business_id is not None:
        where.append("p.business_id = ?")
        params.append(business_id)
    if period_type == "day":
        where.append("p.day = ?")
        params.append(period_value or config.business_day())
    elif period_type == "month":
        where.append("p.month = ?")
        params.append(period_value)
    elif period_type == "year":
        where.append("p.year = ?")
        params.append(period_value)
    if waiter_id is not None:
        where.append("p.waiter_id = ?")
        params.append(waiter_id)

    w_str = "WHERE " + " AND ".join(where)
    return _query(f"{_PAYMENT_SELECT} {w_str} ORDER BY p.id", tuple(params))


def payments_for_day(day: str, waiter_id: int | None = None, business_id: int | None = None) -> list[dict]:
    return payments_for_period(business_id, "day", day, waiter_id)


def verify_all_pending(day: str, business_id: int | None = None) -> int:
    with _lock:
        where = ["day=?", "status='pending'", "deleted_at IS NULL", "duplicate_of IS NULL", "amount IS NOT NULL",
                 "flags IS NULL", "COALESCE(bank_check, '') NOT IN ('mismatch', 'not_found')"]
        params = [config.now_utc().isoformat(), day]
        if business_id is not None:
            where.append("business_id=?")
            params.append(business_id)
        w_str = " AND ".join(where)
        cur = _conn.execute(f"UPDATE payments SET status='verified', reviewed_at=? WHERE {w_str}", tuple(params))
        _conn.commit()
        return cur.rowcount


def recent_days(business_id: int | None = None, limit: int = 90) -> list[dict]:
    if business_id is not None:
        return _query("SELECT day, COUNT(*) AS count FROM payments WHERE business_id=? AND deleted_at IS NULL GROUP BY day ORDER BY day DESC LIMIT ?",
                      (business_id, limit))
    return _query("SELECT day, COUNT(*) AS count FROM payments WHERE deleted_at IS NULL GROUP BY day ORDER BY day DESC LIMIT ?", (limit,))


def recent_months(business_id: int | None = None, limit: int = 24) -> list[dict]:
    if business_id is not None:
        return _query("SELECT month, COUNT(*) AS count FROM payments WHERE business_id=? AND deleted_at IS NULL GROUP BY month ORDER BY month DESC LIMIT ?",
                      (business_id, limit))
    return _query("SELECT month, COUNT(*) AS count FROM payments WHERE deleted_at IS NULL GROUP BY month ORDER BY month DESC LIMIT ?", (limit,))


def recent_years(business_id: int | None = None, limit: int = 10) -> list[dict]:
    if business_id is not None:
        return _query("SELECT year, COUNT(*) AS count FROM payments WHERE business_id=? AND deleted_at IS NULL GROUP BY year ORDER BY year DESC LIMIT ?",
                      (business_id, limit))
    return _query("SELECT year, COUNT(*) AS count FROM payments WHERE deleted_at IS NULL GROUP BY year ORDER BY year DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------- reconciliation
def set_bank_total(business_id: int, day: str, total: float | None) -> None:
    _exec(
        """INSERT INTO days (business_id, day, bank_total, updated_at) VALUES (?,?,?,?)
           ON CONFLICT(business_id, day) DO UPDATE SET bank_total=excluded.bank_total, updated_at=excluded.updated_at""",
        (business_id, day, total, config.now_utc().isoformat()),
    )


def get_bank_total(business_id: int, day: str) -> float | None:
    row = _one("SELECT bank_total FROM days WHERE business_id=? AND day=?", (business_id, day))
    return row["bank_total"] if row else None


def has_problem(p: dict) -> bool:
    return p["status"] == "pending" and (bool(p.get("flags")) or p.get("bank_check") in ("mismatch", "not_found"))


def is_excluded(p: dict) -> bool:
    """Rejected entries and unresolved duplicates don't count toward claimed sales."""
    return p["status"] == "rejected" or (p["duplicate_of"] is not None and p["status"] == "pending")


def summary(day: str | None = None, rows: list[dict] | None = None, business_id: int | None = None,
            period_type: str = "day", period_value: str = "") -> dict:
    if rows is None:
        val = period_value or day or config.business_day()
        rows = payments_for_period(business_id, period_type, val)
    else:
        val = period_value or day or config.business_day()

    biz = get_business(business_id) if business_id else None
    biz_name = biz["name"] if biz else "All Stores"
    currency = biz["currency"] if biz else config.CURRENCY

    def agg(pred):
        sel = [r for r in rows if pred(r)]
        return {"count": len(sel), "total": round(sum(r["amount"] or 0 for r in sel), 2)}

    counted = [r for r in rows if not is_excluded(r)]
    by_waiter: dict[int, dict] = {}
    by_bank: dict[str, dict] = {}
    by_payer: dict[str, dict] = {}

    for r in rows:  # every waiter who sent something, including only-rejected (fraud) ones
        w = by_waiter.setdefault(r["waiter_id"], {"waiter_id": r["waiter_id"], "name": r["waiter_name"],
                                                  "count": 0, "total": 0.0, "verified": 0.0, "pending": 0.0,
                                                  "rejected": 0.0, "rejected_count": 0,
                                                  "valid_count": 0, "valid_total": 0.0,
                                                  "fraud_count": 0, "fraud_total": 0.0,
                                                  "waiting_count": 0, "waiting_total": 0.0})
        amt = r["amount"] or 0
        if r["status"] == "rejected":
            w["rejected_count"] += 1
            w["rejected"] = round(w["rejected"] + amt, 2)
            w["fraud_count"] += 1
            w["fraud_total"] = round(w["fraud_total"] + amt, 2)
            continue
        if is_excluded(r):
            continue
        w["count"] += 1
        w["total"] = round(w["total"] + amt, 2)
        if r["status"] == "verified":
            w["verified"] = round(w["verified"] + amt, 2)
            w["valid_count"] += 1
            w["valid_total"] = round(w["valid_total"] + amt, 2)
        else:
            w["pending"] = round(w["pending"] + amt, 2)
            w["waiting_count"] += 1
            w["waiting_total"] = round(w["waiting_total"] + amt, 2)

    for r in counted:
        b = r.get("bank") or "Other"
        bk = by_bank.setdefault(b, {"bank": b, "count": 0, "total": 0.0, "verified": 0.0})
        bk["count"] += 1
        bk["total"] = round(bk["total"] + (r["amount"] or 0), 2)
        if r["status"] == "verified":
            bk["verified"] = round(bk["verified"] + (r["amount"] or 0), 2)

        p_name = (r.get("payer") or "").strip()
        if p_name:
            py = by_payer.setdefault(p_name, {"name": p_name, "count": 0, "total": 0.0})
            py["count"] += 1
            py["total"] = round(py["total"] + (r["amount"] or 0), 2)

    claimed = agg(lambda r: not is_excluded(r))
    bank_total = get_bank_total(business_id, val) if (business_id and period_type == "day") else None

    return {
        "business_id": business_id,
        "business_name": biz_name,
        "currency": currency,
        "period_type": period_type,
        "period_value": val,
        "day": val,  # backwards compatibility
        "count": len(rows),
        "claimed": claimed,
        # The three lists the owner works with: Valid (counted in the total), Fraud, Waiting for a decision.
        "valid": agg(lambda r: r["status"] == "verified"),
        "fraud": agg(lambda r: r["status"] == "rejected"),
        "waiting": agg(lambda r: r["status"] == "pending" and r["duplicate_of"] is None),
        "verified": agg(lambda r: r["status"] == "verified"),
        "pending": agg(lambda r: r["status"] == "pending" and r["duplicate_of"] is None),
        "rejected": agg(lambda r: r["status"] == "rejected"),
        "duplicates": agg(lambda r: r["duplicate_of"] is not None and r["status"] == "pending"),
        "missing_amount": sum(1 for r in counted if r["amount"] is None),
        "missing_ref": sum(1 for r in counted if not r["tx_ref"]),
        "problems": agg(has_problem),
        "bank_confirmed": agg(lambda r: r.get("bank_check") == "ok" and r["status"] != "rejected"),
        "bank_total": bank_total,
        "difference": None if bank_total is None else round(bank_total - claimed["total"], 2),
        "by_waiter": sorted(by_waiter.values(), key=lambda w: (-w["verified"], -w["total"])),
        "by_bank": sorted(by_bank.values(), key=lambda b: -b["total"]),
        "by_customer": sorted(by_payer.values(), key=lambda p: -p["total"])[:20],
    }


# ---------------------------------------------------------------- bank SMS confirmations ("credits")
def get_sms_token(business_id: int, create: bool = True) -> str | None:
    """The store's secret for its bank-SMS webhook link; made on first use."""
    row = _raw_query("SELECT sms_token FROM businesses WHERE id=?", (business_id,))
    if not row:
        return None
    if row[0]["sms_token"] or not create:
        return row[0]["sms_token"]
    return regenerate_sms_token(business_id)


def regenerate_sms_token(business_id: int) -> str:
    """A new secret: the old webhook link stops working at once."""
    token = secrets.token_urlsafe(24)
    _exec("UPDATE businesses SET sms_token=? WHERE id=?", (token, business_id))
    return token


def business_by_sms_token(token: str | None) -> dict | None:
    """The active store whose webhook secret is `token` (compared in constant time), else None."""
    token = (token or "").strip()
    if not token or len(token) > 200:
        return None
    found = None
    for row in _raw_query("SELECT id, sms_token FROM businesses WHERE active=1 AND sms_token IS NOT NULL"):
        if hmac.compare_digest(row["sms_token"].encode(), token.encode()) and found is None:
            found = row["id"]
    return get_business(found) if found is not None else None


def add_bank_credit(business_id: int, ref: str, amount: float | None, bank: str | None = None,
                    payer: str | None = None, received_at: str | None = None, source: str = "telegram",
                    raw_text: str | None = None, receiver_account: str | None = None,
                    sender: str | None = None) -> tuple[dict, bool]:
    """Saves a 'money received' SMS. Returns (credit, True), or (the stored one, False) when the same SMS
    (same store, reference and amount) was saved before."""
    ref = (ref or "").strip().upper()
    with _lock:
        row = _conn.execute(
            "SELECT * FROM bank_credits WHERE business_id=? AND ref=? AND "
            "((amount IS NULL AND ? IS NULL) OR abs(amount - ?) < 0.005) ORDER BY id LIMIT 1",
            (business_id, ref, amount, amount if amount is not None else 0)).fetchone()
        if row:
            return dict(row), False
        when = None
        if received_at:
            try:
                when = datetime.fromisoformat(received_at)
            except ValueError:
                when = None
        cur = _conn.execute(
            "INSERT INTO bank_credits (business_id, bank, ref, amount, payer, receiver_account, received_at, day, "
            "created_at, source, sender, raw_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (business_id, bank, ref, amount, payer, receiver_account, received_at,
             config.business_day(when) if when and when.tzinfo else config.business_day(),
             config.now_utc().isoformat(), source, sender, (raw_text or "")[:2000] or None))
        _conn.commit()
        cid = cur.lastrowid
    return get_bank_credit(cid), True


def get_bank_credit(credit_id: int) -> dict | None:
    return _one("SELECT * FROM bank_credits WHERE id=?", (credit_id,))


def find_unmatched_credit(business_id: int | None, ref: str | None) -> dict | None:
    """The oldest not-yet-used bank SMS of this store with the same reference (OCR look-alikes allowed)."""
    if business_id is None or not ref:
        return None
    rows = _query("SELECT * FROM bank_credits WHERE business_id=? AND payment_id IS NULL AND length(ref)=? "
                  "ORDER BY id", (business_id, len(ref)))
    return next((c for c in rows if banks.same_ref(c["ref"], ref)), None)


def payments_for_ref(business_id: int, ref: str, status: str | None = None) -> list[dict]:
    """Live (not deleted) payments of this store with the same reference, oldest first."""
    if not ref:
        return []
    sql = f"{_PAYMENT_SELECT} WHERE p.business_id=? AND p.deleted_at IS NULL AND length(p.tx_ref)=?"
    params: list = [business_id, len(ref)]
    if status:
        sql += " AND p.status=?"
        params.append(status)
    rows = _query(sql + " ORDER BY p.id", tuple(params))
    return [p for p in rows if banks.same_ref(p["tx_ref"], ref)]


def link_credit(credit_id: int, payment_id: int) -> bool:
    """Marks the SMS as used by this payment. False if it already belongs to a payment (one SMS, one receipt)."""
    return _exec_count("UPDATE bank_credits SET payment_id=? WHERE id=? AND payment_id IS NULL",
                       (payment_id, credit_id)) > 0


def credit_for_payment(payment_id: int) -> dict | None:
    return _one("SELECT * FROM bank_credits WHERE payment_id=? ORDER BY id LIMIT 1", (payment_id,))


def unmatched_credits(business_id: int, day: str | None = None) -> list[dict]:
    """Money the bank says arrived (that day) that no waiter has sent a receipt for."""
    return _query("SELECT * FROM bank_credits WHERE business_id=? AND payment_id IS NULL AND day=? ORDER BY id",
                  (business_id, day or config.business_day()))
