"""Summary text and CSV export shared by the bot and the dashboard.

The owner works with three lists: VALID (status 'verified', counted in the total),
FRAUD (status 'rejected', with a reason) and WAITING (status 'pending', not decided yet).
"""
import csv
import html
import io
from collections import Counter

import config
import db


def fraud_reason(p: dict) -> str:
    """Plain-words reason a payment is in the fraud list.

    Uses payments.fraud_reason when the bot/owner stored one; older rows fall back to the
    flags, the bank check message or the duplicate link.
    """
    reason = (p.get("fraud_reason") or "").strip()
    if reason:
        return reason
    flags = p.get("flags") or ""
    if isinstance(flags, list):
        flags = "; ".join(flags)
    flags = [f.strip() for f in flags.split("; ") if f.strip()]
    for f in flags:
        if f.upper().startswith("FRAUD"):
            text = f.split(":", 1)[1].strip() if ":" in f else f
            return text[:1].upper() + text[1:]
    if flags:
        return flags[0]
    if p.get("bank_check") in ("mismatch", "not_found") and p.get("bank_check_msg"):
        return p["bank_check_msg"]
    if p.get("duplicate_of"):
        return f"Receipt already used (same as #{p['duplicate_of']})"
    return "Rejected (no reason recorded)"


def reason_group(reason: str) -> str:
    """'Receipt already used: #12 by Meron' -> 'Receipt already used' so similar reasons count together."""
    return (reason.split(":", 1)[0].strip() or reason).rstrip(".")


def fraud_reason_counts(payments: list[dict]) -> list[tuple[str, int, float]]:
    """[(reason group, count, amount)] for the rejected payments, most common first."""
    counts: Counter = Counter()
    totals: dict[str, float] = {}
    for p in payments:
        if p.get("status") != "rejected":
            continue
        g = reason_group(fraud_reason(p))
        counts[g] += 1
        totals[g] = round(totals.get(g, 0.0) + (p.get("amount") or 0), 2)
    return sorted(((g, n, totals[g]) for g, n in counts.items()), key=lambda x: (-x[1], -x[2]))


def result_label(p: dict) -> str:
    if p.get("status") == "verified":
        return "VALID"
    if p.get("status") == "rejected":
        return "FRAUD"
    if p.get("duplicate_of"):
        return "DUPLICATE"
    return "WAITING"


def waiter_name(w: dict) -> str:
    return str(w.get("name") or w.get("waiter_id") or "Unknown")


def _bucket(s: dict, new: str, old: str) -> dict:
    return s.get(new) or s.get(old) or {"count": 0, "total": 0.0}


def format_summary(s: dict, payments: list[dict] | None = None) -> str:
    biz_name = s.get("business_name") or "Supermarket"
    curr = s.get("currency") or config.CURRENCY or "ETB"
    period_type = s.get("period_type", "day")
    val = s.get("period_value") or s.get("day", "")

    if period_type == "year":
        period_lbl = f"Yearly Report — {val}"
    elif period_type == "month":
        period_lbl = f"Monthly Report — {val}"
    else:
        period_lbl = f"Daily Report — {val}"

    def m(v):
        return f"{v:,.2f} {curr}" if v is not None else f"0.00 {curr}"

    def n(count, word):
        return f"{count} {word}{'' if count == 1 else 's'}"

    valid = _bucket(s, "valid", "verified")
    fraud = _bucket(s, "fraud", "rejected")
    waiting = _bucket(s, "waiting", "pending")

    lines = [
        f"📊 <b>{html.escape(biz_name)} — {period_lbl}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"✅ <b>Valid: {m(valid['total'])}</b> ({n(valid['count'], 'payment')}, received in your account)",
    ]

    if fraud["count"]:
        lines.append(f"🚨 <b>Fraud: {fraud['count']} · {m(fraud['total'])}</b> (not counted)")
        if payments is None and val:
            try:
                payments = db.payments_for_period(s.get("business_id"), period_type, val)
            except Exception:  # noqa: BLE001 - the summary must still go out
                payments = []
        groups = fraud_reason_counts(payments or [])
        for reason, count, total in groups[:4]:
            lines.append(f"   • {html.escape(reason)} × {count} · {m(total)}")
        if len(groups) > 4:
            lines.append(f"   • … and {len(groups) - 4} other reasons (see the dashboard)")
    else:
        lines.append("🚨 Fraud: none")

    lines.append(f"⏳ Waiting for your decision: {waiting['count']} · {m(waiting['total'])}")

    if s.get("duplicates", {}).get("count"):
        lines.append(f"♻️ Duplicate receipts (not counted): {s['duplicates']['count']} · {m(s['duplicates']['total'])}")
    if s.get("problems", {}).get("count"):
        lines.append(f"🚩 Waiting with problems: {s['problems']['count']} · {m(s['problems']['total'])}")
    if s.get("missing_amount"):
        lines.append(f"❓ Missing amount: {s['missing_amount']}")
    if s.get("missing_ref"):
        lines.append(f"❓ Missing transaction code: {s['missing_ref']}")
    if s.get("bank_total") is not None:
        diff = s["difference"]
        icon = "✅" if abs(diff) < 0.01 else "🔴"
        lines.append(f"🏦 Bank Statement Total: {m(s['bank_total'])} → Difference {icon} <b>{m(diff)}</b>")

    if s.get("by_waiter"):
        lines.append("\n👥 <b>Waiters</b> (✅ valid · 🚨 fraud · ⏳ waiting)")
        for w in s["by_waiter"]:
            vc = w.get("valid_count", 0)
            vt = w.get("valid_total", w.get("verified", 0))
            fc = w.get("fraud_count", w.get("rejected_count", 0))
            ft = w.get("fraud_total", w.get("rejected", 0))
            wc = w.get("waiting_count", 0)
            wt = w.get("waiting_total", w.get("pending", 0))
            line = f"• <b>{html.escape(waiter_name(w))}:</b> ✅ {vc}" + (f" · {m(vt)}" if vc else "")
            line += f" | 🚨 <b>{fc} · {m(ft)}</b>" if fc else " | 🚨 0"
            if wc:
                line += f" | ⏳ {wc} · {m(wt)}"
            lines.append(line)

    if s.get("by_bank"):
        lines.append("\n💳 <b>By Payment System / Bank:</b>")
        for b in s["by_bank"]:
            lines.append(f"• <b>{html.escape(b['bank'])}:</b> {m(b['total'])} ({b['count']} sales)")

    if s.get("by_customer"):
        lines.append("\n👤 <b>Top Customers:</b>")
        for c in s["by_customer"][:5]:
            lines.append(f"• <b>{html.escape(c['name'])}:</b> {m(c['total'])} ({c['count']} payments)")

    return "\n".join(lines)


def csv_bytes(period_value: str, business_id: int | None = None, period_type: str = "day") -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "business_id", "business_name", "day", "time", "waiter", "customer_payer",
                     "bank", "transaction_ref", "amount", "currency", "result", "status", "fraud_reason",
                     "bank_check", "bank_check_details", "problems", "receiver", "receiver_account",
                     "receipt_time", "duplicate_of", "type", "receipt_link", "qr_data", "text", "note"])
    payments = db.payments_for_period(business_id, period_type, period_value)
    for p in payments:
        writer.writerow([
            p["id"],
            p.get("business_id") or "",
            p.get("business_name") or "",
            p["day"],
            config.local_datetime(p["created_at"]),
            p.get("waiter_name") or p.get("waiter_id") or "",
            p.get("payer") or "",
            p.get("bank") or "",
            p.get("tx_ref") or "",
            "" if p.get("amount") is None else f"{p['amount']:.2f}",
            p.get("business_currency") or config.CURRENCY,
            result_label(p),
            p["status"],
            fraud_reason(p) if p["status"] == "rejected" else "",
            p.get("bank_check") or "",
            p.get("bank_check_msg") or "",
            p.get("flags") or "",
            p.get("receiver") or "",
            p.get("receiver_account") or "",
            config.local_datetime(p["receipt_time"]) if p.get("receipt_time") else "",
            p.get("duplicate_of") or "",
            p["kind"],
            p.get("receipt_url") or "",
            p.get("qr_data") or "",
            p.get("raw_text") or "",
            p.get("note") or "",
        ])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM so Excel opens UTF-8 correctly
