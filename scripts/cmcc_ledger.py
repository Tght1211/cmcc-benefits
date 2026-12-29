#!/usr/bin/env python3
"""
Local SQLite ledger & smart coupon planner for China Mobile (中国移动) benefits.

Stores personal runtime state outside the shareable skill directory
(default DB: ~/.local/share/cmcc-benefits/cmcc_benefits.db) with:
  - Daily check-in, Lucky Wheel, and monthly 网龄 2GB perk tracking
  - Daily general data traffic snapshots & burn-rate / month-end projection
  - Coupon classification (monthly_pool vs daily_pack vs short_pack) & expiry tracking
  - Deterministic coupon redemption planner (plan-coupons)
  - Full JSON/SQL export and idempotent merge/replace import
"""

import argparse
import calendar
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 5
DEFAULT_DB_PATH = Path(
    os.environ.get(
        "CMCC_BENEFITS_DB",
        str(Path.home() / ".local" / "share" / "cmcc-benefits" / "cmcc_benefits.db"),
    )
)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return dt.date.today().isoformat()


def parse_date(value: str) -> Optional[dt.date]:
    if not value:
        return None
    m = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", value)
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def classify_coupon_type(name: str, notes: str = "", explicit: str = "") -> str:
    if explicit and explicit != "auto":
        return explicit
    # Prioritize coupon name first so delivery notes like "24小时内到账" never misclassify monthly packs.
    if "话费" in name and "兑换" in name and not any(k in name for k in ("满", "立减", "加赠", "充值")):
        return "free_bill"
    if any(k in name for k in ("话费", "立减券", "充值")):
        return "bill_coupon"
    if any(k in name for k in ("日包", "当日有效", "当天有效", "小时包")):
        return "daily_pack"
    if any(k in name for k in ("3日", "3天", "7日包", "7天包", "周包", "短期")):
        return "short_pack"
    if any(k in name for k in ("月包", "流量月包", "流量池")):
        return "monthly_pool"
    sanitized_notes = re.sub(r"24\s*小时内到账", "", notes)
    text = f"{name} {sanitized_notes}"
    if "话费" in text and "兑换" in text and not any(k in text for k in ("满", "立减", "加赠", "充值")):
        return "free_bill"
    if any(k in text for k in ("话费", "立减券", "充值")):
        return "bill_coupon"
    if any(k in text for k in ("日包", "当日有效", "当天有效", "24小时有效", "小时包")):
        return "daily_pack"
    if any(k in text for k in ("3日", "3天", "7日包", "7天包", "周包", "短期")):
        return "short_pack"
    if any(k in text for k in ("月包", "流量月包", "流量池", "流量券", "GB", "MB", "M")):
        return "monthly_pool"
    return "other"


def extract_amount_gb(name: str, notes: str = "", explicit: Optional[float] = None) -> Optional[float]:
    if explicit is not None:
        return round(float(explicit), 4)
    text = f"{name} {notes}"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|G|MB|M)\b", text, re.IGNORECASE)
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|G|MB|M)", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit in ("MB", "M"):
        return round(val / 1024.0, 4)
    return round(val, 4)


def default_validity_rule(coupon_type: str) -> str:
    return {
        "monthly_pool": "激活后进入当月通用流量池（领到即用；跨月临月底且流量富余时可留到下月）",
        "free_bill": "免充值免费话费兑换券（直接兑换到账，领到即用）",
        "daily_pack": "仅激活当天 23:59 前有效（按流量消耗与临期压力动态错峰排期）",
        "short_pack": "激活后按短期天数有效（按需或临期使用）",
        "bill_coupon": "话费充值满减/加赠券（需充值才可用，不自动消费）",
        "other": "按卡券说明使用",
    }.get(coupon_type, "按卡券说明使用")


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    init_schema(conn)
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS accounts (
            account_label TEXT PRIMARY KEY,
            phone_masked TEXT NOT NULL DEFAULT '',
            preferred_device TEXT NOT NULL DEFAULT '',
            fallback_device TEXT NOT NULL DEFAULT '',
            daily_pack_mode TEXT NOT NULL DEFAULT 'auto',
            daily_pack_cap_gb REAL NOT NULL DEFAULT 0.0,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS daily_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            account_label TEXT NOT NULL,
            task_type TEXT NOT NULL,
            status TEXT NOT NULL,
            reward_summary TEXT NOT NULL DEFAULT '',
            monthly_count INTEGER,
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_date, account_label, task_type)
        );

        CREATE TABLE IF NOT EXISTS monthly_perks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year_month TEXT NOT NULL,
            account_label TEXT NOT NULL,
            perk_key TEXT NOT NULL,
            status TEXT NOT NULL,
            reward_text TEXT NOT NULL DEFAULT '',
            claimed_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(year_month, account_label, perk_key)
        );

        CREATE TABLE IF NOT EXISTS coupons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_label TEXT NOT NULL,
            source TEXT NOT NULL,
            coupon_name TEXT NOT NULL,
            coupon_type TEXT NOT NULL DEFAULT 'monthly_pool',
            amount_gb REAL,
            validity_rule TEXT NOT NULL DEFAULT '',
            acquired_date TEXT NOT NULL,
            expires_at TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            redeemed INTEGER NOT NULL DEFAULT 0,
            redeemed_at TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(account_label, source, coupon_name, acquired_date)
        );

        CREATE TABLE IF NOT EXISTS traffic_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snap_date TEXT NOT NULL,
            account_label TEXT NOT NULL,
            remaining_gb REAL NOT NULL,
            balance_yuan REAL,
            ai_beans INTEGER,
            delta_used_gb REAL,
            raw_text TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(snap_date, account_label)
        );

        CREATE TABLE IF NOT EXISTS sms_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_label TEXT NOT NULL,
            purpose TEXT NOT NULL,
            phone_masked TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            code TEXT NOT NULL DEFAULT '',
            result_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            submitted_at TEXT NOT NULL DEFAULT '',
            consumed_at TEXT NOT NULL DEFAULT ''
        );
        """
    )

    row_ver = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    prev_ver = int(row_ver["value"]) if (row_ver and str(row_ver["value"]).isdigit()) else 0

    # Smooth v1 -> v2 -> v4 -> v5 migration for existing databases
    _ensure_column(conn, "accounts", "daily_pack_mode", "TEXT NOT NULL DEFAULT 'auto'")
    _ensure_column(conn, "accounts", "daily_pack_cap_gb", "REAL NOT NULL DEFAULT 0.0")
    _ensure_column(conn, "coupons", "coupon_type", "TEXT NOT NULL DEFAULT 'monthly_pool'")
    _ensure_column(conn, "coupons", "amount_gb", "REAL")
    _ensure_column(conn, "coupons", "validity_rule", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "coupons", "status", "TEXT NOT NULL DEFAULT 'active'")

    # Upgrade legacy v4 accounts using the old hardcoded 1.0 GB default into dynamic auto mode
    if prev_ver < 5:
        conn.execute(
            """
            UPDATE accounts
            SET daily_pack_mode = 'auto', daily_pack_cap_gb = 0.0
            WHERE daily_pack_cap_gb IS NULL OR ABS(daily_pack_cap_gb - 1.0) < 1e-6 OR daily_pack_cap_gb <= 0
            """
        )

    # Backfill v1 coupon rows cleanly
    rows = conn.execute("SELECT id, coupon_name, coupon_type, amount_gb, validity_rule, redeemed, status, notes FROM coupons").fetchall()
    for r in rows:
        ctype = classify_coupon_type(r["coupon_name"], r["notes"], r["coupon_type"] if r["coupon_type"] not in ("", "monthly_pool") else "auto")
        amt = r["amount_gb"] if r["amount_gb"] is not None else extract_amount_gb(r["coupon_name"], r["notes"])
        vrule = r["validity_rule"] or default_validity_rule(ctype)
        st = "redeemed" if r["redeemed"] else (r["status"] or "active")
        conn.execute(
            "UPDATE coupons SET coupon_type = ?, amount_gb = ?, validity_rule = ?, status = ? WHERE id = ?",
            (ctype, amt, vrule, st, r["id"]),
        )

    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def ensure_account(conn: sqlite3.Connection, label: str) -> None:
    ts = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO accounts(account_label, created_at, updated_at) VALUES(?, ?, ?)",
        (label, ts, ts),
    )


def upsert_coupon_row(
    conn: sqlite3.Connection,
    account: str,
    source: str,
    coupon_name: str,
    acquired_date: str,
    expires_at: str = "",
    coupon_type: str = "auto",
    amount_gb: Optional[float] = None,
    validity_rule: str = "",
    notes: str = "",
    status: str = "active",
    redeemed: int = 0,
    redeemed_at: str = "",
) -> None:
    ts = now_iso()
    ctype = classify_coupon_type(coupon_name, notes, coupon_type)
    amt = extract_amount_gb(coupon_name, notes, amount_gb)
    vrule = validity_rule or default_validity_rule(ctype)
    st = "redeemed" if redeemed else status

    # Prevent wallet_sync from duplicating an already-tracked active coupon with the same name & expiry date
    if source == "wallet_sync" and expires_at:
        exp_day = expires_at.strip()[:10]
        dup = conn.execute(
            """
            SELECT id FROM coupons
            WHERE account_label = ? AND coupon_name = ? AND substr(expires_at, 1, 10) = ? AND redeemed = 0 AND status != 'expired'
            ORDER BY id ASC LIMIT 1
            """,
            (account, coupon_name, exp_day),
        ).fetchone()
        if dup:
            conn.execute(
                """
                UPDATE coupons SET
                    coupon_type = ?,
                    amount_gb = COALESCE(?, amount_gb),
                    validity_rule = CASE WHEN ? != '' THEN ? ELSE validity_rule END,
                    notes = CASE WHEN ? != '' THEN ? ELSE notes END
                WHERE id = ?
                """,
                (ctype, amt, vrule, vrule, notes, notes, dup["id"]),
            )
            return

    conn.execute(
        """
        INSERT INTO coupons(
            account_label, source, coupon_name, coupon_type, amount_gb, validity_rule,
            acquired_date, expires_at, status, redeemed, redeemed_at, notes, created_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_label, source, coupon_name, acquired_date) DO UPDATE SET
            coupon_type = excluded.coupon_type,
            amount_gb = COALESCE(excluded.amount_gb, coupons.amount_gb),
            validity_rule = CASE WHEN excluded.validity_rule != '' THEN excluded.validity_rule ELSE coupons.validity_rule END,
            expires_at = CASE WHEN excluded.expires_at != '' THEN excluded.expires_at ELSE coupons.expires_at END,
            status = CASE WHEN coupons.redeemed = 1 THEN 'redeemed' ELSE excluded.status END,
            redeemed = MAX(coupons.redeemed, excluded.redeemed),
            redeemed_at = CASE WHEN excluded.redeemed_at != '' THEN excluded.redeemed_at ELSE coupons.redeemed_at END,
            notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE coupons.notes END
        """,
        (account, source, coupon_name, ctype, amt, vrule, acquired_date, expires_at, st, redeemed, redeemed_at, notes, ts),
    )


def compute_traffic_forecast(conn: sqlite3.Connection, account: str, ref_date: dt.date) -> Dict[str, Any]:
    snaps = [
        dict(r)
        for r in conn.execute(
            """
            SELECT snap_date, remaining_gb, balance_yuan, ai_beans, delta_used_gb, raw_text
            FROM traffic_snapshots
            WHERE account_label = ? AND snap_date <= ?
            ORDER BY snap_date DESC
            LIMIT 14
            """,
            (account, ref_date.isoformat()),
        ).fetchall()
    ]
    days_in_month = calendar.monthrange(ref_date.year, ref_date.month)[1]
    days_left_incl_today = days_in_month - ref_date.day + 1

    if not snaps:
        return {
            "has_data": False,
            "latest_snap_date": None,
            "remaining_gb": None,
            "balance_yuan": None,
            "ai_beans": None,
            "last_day_used_gb": None,
            "avg_daily_gb": None,
            "sample_days": 0,
            "days_left_in_month": days_left_incl_today,
            "projected_need_gb": None,
            "projected_surplus_gb": None,
            "can_last_month": None,
            "summary": "尚无流量快照记录，请先在首页采集一次通用流量剩余。",
        }

    latest = snaps[0]
    remaining_gb = float(latest["remaining_gb"])

    # Compute daily burn rates across consecutive same-month snapshots where remaining did not jump up
    daily_burns: List[float] = []
    ordered = list(reversed(snaps))  # oldest -> newest
    for i in range(1, len(ordered)):
        prev_d = parse_date(ordered[i - 1]["snap_date"])
        curr_d = parse_date(ordered[i]["snap_date"])
        if not prev_d or not curr_d:
            continue
        day_gap = (curr_d - prev_d).days
        if day_gap <= 0 or (prev_d.year, prev_d.month) != (curr_d.year, curr_d.month):
            continue
        diff = float(ordered[i - 1]["remaining_gb"]) - float(ordered[i]["remaining_gb"])
        if diff >= 0:
            daily_burns.append(round(diff / day_gap, 4))

    recent_burns = daily_burns[-7:]
    last_day_used = round(daily_burns[-1], 3) if daily_burns else latest.get("delta_used_gb")
    avg_daily = round(sum(recent_burns) / len(recent_burns), 3) if recent_burns else None

    projected_need = round(avg_daily * days_left_incl_today, 2) if avg_daily is not None else None
    projected_surplus = round(remaining_gb - projected_need, 2) if projected_need is not None else None
    can_last = (projected_surplus >= 0) if projected_surplus is not None else None

    if avg_daily is None:
        summary = (
            f"当前剩余通用流量 {remaining_gb:.2f} GB（本月还剩 {days_left_incl_today} 天），"
            "历史快照不足 2 天，明起即可自动计算日均消耗与月底缺口。"
        )
    elif can_last:
        summary = (
            f"当前剩余 {remaining_gb:.2f} GB，近 {len(recent_burns)} 天日均消耗 {avg_daily:.2f} GB/天，"
            f"预计月底需 {projected_need:.2f} GB，结余约 +{projected_surplus:.2f} GB（可支撑到月底）。"
        )
    else:
        summary = (
            f"⚠️ 流量告警：当前剩余 {remaining_gb:.2f} GB，近 {len(recent_burns)} 天日均消耗 {avg_daily:.2f} GB/天，"
            f"本月还剩 {days_left_incl_today} 天预计需 {projected_need:.2f} GB，缺口约 {abs(projected_surplus):.2f} GB！"
        )

    return {
        "has_data": True,
        "latest_snap_date": latest["snap_date"],
        "remaining_gb": round(remaining_gb, 2),
        "balance_yuan": latest["balance_yuan"],
        "ai_beans": latest["ai_beans"],
        "last_day_used_gb": last_day_used,
        "avg_daily_gb": avg_daily,
        "sample_days": len(recent_burns),
        "days_left_in_month": days_left_incl_today,
        "projected_need_gb": projected_need,
        "projected_surplus_gb": projected_surplus,
        "can_last_month": can_last,
        "summary": summary,
    }


def get_daily_pack_setting(
    conn: sqlite3.Connection,
    account: str,
    override: Optional[float] = None,
) -> Tuple[str, Optional[float]]:
    """Return (mode, fixed_cap_gb) where mode is 'dynamic' or 'fixed'."""
    if override is not None:
        val = round(float(override), 4)
        if val <= 0:
            return ("dynamic", None)
        return ("fixed", val)
    row = conn.execute(
        "SELECT daily_pack_mode, daily_pack_cap_gb FROM accounts WHERE account_label = ?",
        (account,),
    ).fetchone()
    if row:
        mode_raw = str(row["daily_pack_mode"] or "auto").strip().lower()
        cap_raw = float(row["daily_pack_cap_gb"] or 0.0)
        if mode_raw == "fixed" and cap_raw > 0:
            return ("fixed", round(cap_raw, 4))
    return ("dynamic", None)


def compute_usage_daily_target(forecast: Dict[str, Any]) -> Tuple[float, float, str]:
    """Compute (expected_daily_burn_gb, usage_target_gb, usage_state_desc) from live traffic telemetry."""
    avg_daily = forecast.get("avg_daily_gb")
    last_day = forecast.get("last_day_used_gb")
    remaining_gb = forecast.get("remaining_gb")
    days_left = max(1, int(forecast.get("days_left_in_month") or 1))
    projected_surplus = forecast.get("projected_surplus_gb")
    can_last = forecast.get("can_last_month")

    if avg_daily is not None and last_day is not None:
        expected_burn = round(0.65 * float(avg_daily) + 0.35 * float(last_day), 4)
    elif avg_daily is not None:
        expected_burn = round(float(avg_daily), 4)
    elif last_day is not None:
        expected_burn = round(float(last_day), 4)
    else:
        expected_burn = 1.0

    if can_last is False and projected_surplus is not None:
        shortfall_per_day = abs(float(projected_surplus)) / days_left
        usage_target = max(expected_burn * 1.25, expected_burn + shortfall_per_day)
        usage_state = "月度流量预计缺口，主动提高日包承接比例"
    elif (remaining_gb is not None and float(remaining_gb) < 3.0) or (
        projected_surplus is not None and float(projected_surplus) < 1.5
    ):
        usage_target = expected_burn * 1.15
        usage_state = "月度结余偏紧，适度上浮日包额度以保护通用流量"
    else:
        usage_target = expected_burn
        usage_state = "按近期真实日均消耗动态匹配"

    usage_target = round(max(0.5, usage_target), 4)
    return (round(expected_burn, 4), usage_target, usage_state)


def compute_expiry_pressure_from_day(
    day_offset: int,
    day_used_gb: float,
    unplaced_items: List[Dict[str, Any]],
) -> Tuple[float, int, float]:
    """
    Earliest-Deadline-First prefix maximum burn-down rate starting at `day_offset`.
    Returns (max_rate_gb_per_day, driving_window_days, driving_volume_gb).
    """
    relevant: List[Tuple[int, float]] = []
    for it in unplaced_items:
        exp_off = it["days_to_expire"] if it["days_to_expire"] is not None else 30
        exp_off = max(0, int(exp_off))
        if exp_off >= day_offset:
            relevant.append((exp_off, float(it.get("amount_gb") or 0.5)))

    if not relevant:
        return (0.0, 0, 0.0)

    horizons = sorted({exp_off for exp_off, _ in relevant})
    best_rate = 0.0
    best_window = 0
    best_vol = 0.0
    for h in horizons:
        window_days = max(1, h - day_offset + 1)
        vol = round(day_used_gb + sum(amt for exp_off, amt in relevant if exp_off <= h), 4)
        rate = vol / window_days
        if rate > best_rate + 1e-9:
            best_rate = rate
            best_window = window_days
            best_vol = vol
    return (round(best_rate, 4), best_window, round(best_vol, 4))


def evaluate_coupons(
    conn: sqlite3.Connection,
    account: str,
    ref_date: dt.date,
    daily_cap_gb: Optional[float] = None,
) -> Dict[str, Any]:
    forecast = compute_traffic_forecast(conn, account, ref_date)
    days_left_in_month = forecast["days_left_in_month"]
    remaining_gb = forecast["remaining_gb"]
    can_last_month = forecast["can_last_month"]
    projected_surplus = forecast["projected_surplus_gb"]
    policy_mode, fixed_cap_gb = get_daily_pack_setting(conn, account, daily_cap_gb)

    # Track daily packs already redeemed today so repeated runs account for today's usage
    redeemed_today_rows = conn.execute(
        """
        SELECT amount_gb FROM coupons
        WHERE account_label = ? AND coupon_type = 'daily_pack'
          AND redeemed = 1 AND redeemed_at LIKE ?
        """,
        (account, f"{ref_date.isoformat()}%"),
    ).fetchall()
    redeemed_daily_today_gb = round(sum(float(r["amount_gb"] or 0.0) for r in redeemed_today_rows), 4)

    # Auto-expire past-due unredeemed coupons
    rows = conn.execute(
        """
        SELECT * FROM coupons
        WHERE account_label = ? AND redeemed = 0 AND status != 'expired'
        ORDER BY expires_at ASC, id ASC
        """,
        (account,),
    ).fetchall()

    batch_redeem_now: List[Dict[str, Any]] = []
    hold_list: List[Dict[str, Any]] = []
    expired_now: List[Dict[str, Any]] = []
    other_coupons: List[Dict[str, Any]] = []
    daily_candidates: List[Dict[str, Any]] = []

    for r in rows:
        item = dict(r)
        exp_date = parse_date(item.get("expires_at") or "")
        days_to_expire = (exp_date - ref_date).days if exp_date else None
        item["days_to_expire"] = days_to_expire

        if days_to_expire is not None and days_to_expire < 0:
            conn.execute("UPDATE coupons SET status = 'expired' WHERE id = ?", (item["id"],))
            item["status"] = "expired"
            expired_now.append(item)
            continue

        ctype = item.get("coupon_type") or classify_coupon_type(item["coupon_name"], item.get("notes", ""))
        item["coupon_type"] = ctype

        if ctype in ("bill_coupon", "other"):
            other_coupons.append(item)
            continue

        # Decision rules
        if ctype == "monthly_pool":
            crosses_into_next_month = bool(
                exp_date and (exp_date.year, exp_date.month) > (ref_date.year, ref_date.month)
            )
            plenty_at_month_end = (
                days_left_in_month <= 2
                and crosses_into_next_month
                and (
                    (projected_surplus is not None and projected_surplus >= 3.0)
                    or (projected_surplus is None and remaining_gb is not None and remaining_gb >= 5.0)
                )
            )
            if plenty_at_month_end:
                item["action"] = "HOLD_FOR_NEXT_MONTH"
                item["priority"] = "low"
                item["reason"] = (
                    f"月包跨月有效（至 {item['expires_at']}）且本月底仅剩 {days_left_in_month} 天、流量充裕，建议下月 1 号再核销避免月底清零。"
                )
                hold_list.append(item)
            elif days_to_expire is not None and days_to_expire <= 3:
                item["action"] = "URGENT_USE_NOW"
                item["priority"] = "high"
                item["reason"] = f"月包还有 {days_to_expire} 天过期，激活后直接进入当月通用流量池，今天务必核销！"
                batch_redeem_now.append(item)
            else:
                item["action"] = "USE_NOW"
                item["priority"] = "high"
                exp_hint = f"（距过期 {days_to_expire} 天）" if days_to_expire is not None else ""
                item["reason"] = f"月包激活后进入当月通用流量池，领到即应直接核销{exp_hint}，无需囤积。"
                batch_redeem_now.append(item)

        elif ctype == "free_bill":
            if days_to_expire is not None and days_to_expire <= 3:
                item["action"] = "URGENT_USE_NOW"
                item["priority"] = "high"
                item["reason"] = f"免费话费兑换券还有 {days_to_expire} 天过期，免充值直接到账，今天务必兑换！"
            else:
                item["action"] = "USE_NOW"
                item["priority"] = "high"
                exp_hint = f"（距过期 {days_to_expire} 天）" if days_to_expire is not None else ""
                item["reason"] = f"免充值免费话费兑换券，领到即应直接兑换到账{exp_hint}，无需囤积。"
            batch_redeem_now.append(item)

        elif ctype == "daily_pack":
            daily_candidates.append(item)

        elif ctype == "short_pack":
            low_data = (remaining_gb is not None and remaining_gb < 2.0) or (can_last_month is False)
            if days_to_expire is not None and days_to_expire <= 2:
                item["action"] = "URGENT_USE_NOW"
                item["priority"] = "high"
                item["reason"] = f"短期流量包距过期仅剩 {days_to_expire} 天，建议尽快核销使用。"
                batch_redeem_now.append(item)
            elif low_data:
                item["action"] = "RECOMMEND_USE_TODAY"
                item["priority"] = "medium"
                item["reason"] = "当前流量预计吃紧，建议近期启用该短期流量包。"
                batch_redeem_now.append(item)
            else:
                item["action"] = "HOLD"
                item["priority"] = "low"
                item["reason"] = "短期包按激活后天数计算，目前流量充裕，可暂存待需用或临期再开。"
                hold_list.append(item)

    # Sort daily packs earliest expiry first, then larger packs first (first-fit decreasing within same expiry)
    daily_candidates.sort(
        key=lambda x: (
            x["days_to_expire"] if x["days_to_expire"] is not None else 999,
            -(float(x.get("amount_gb") or 0.5)),
            x["id"],
        )
    )

    # Compute dynamic daily target from live usage + expiring daily-pack burn-down pressure
    expected_burn_gb, usage_target_gb, usage_state_desc = compute_usage_daily_target(forecast)
    expiry_pressure_gb, exp_win_days, exp_vol_gb = compute_expiry_pressure_from_day(
        0, redeemed_daily_today_gb, daily_candidates
    )

    if policy_mode == "fixed" and fixed_cap_gb is not None:
        cap_gb = fixed_cap_gb
        driver = "fixed"
        pressure_reason = (
            f"固定上限模式：{cap_gb:.2f} GB/天（当前动态参考：流量需求 {usage_target_gb:.2f} GB/天，"
            f"临期日包均摊 {expiry_pressure_gb:.2f} GB/天）"
        )
    else:
        policy_mode = "dynamic"
        cap_gb = round(max(usage_target_gb, expiry_pressure_gb), 4)
        if expiry_pressure_gb > usage_target_gb + 1e-6:
            driver = "expiry_pressure"
            pressure_reason = (
                f"动态自适应（临期日包均摊主导）：未来 {exp_win_days} 天内共有 {exp_vol_gb:.2f} GB 日包到期，"
                f"日均需消化 {expiry_pressure_gb:.2f} GB（高于流量需求 {usage_target_gb:.2f} GB/天）"
            )
        else:
            driver = "usage"
            exp_note = f"；临期日包均摊 {expiry_pressure_gb:.2f} GB/天" if daily_candidates else ""
            pressure_reason = (
                f"动态自适应（流量消耗主导）：估算日耗 {expected_burn_gb:.2f} GB/天（{usage_state_desc}），"
                f"目标 {usage_target_gb:.2f} GB/天{exp_note}"
            )

    day_buckets: Dict[int, Dict[str, Any]] = {
        0: {"used_gb": redeemed_daily_today_gb, "target_gb": cap_gb, "items": []}
    }

    def _get_bucket(offset: int) -> Dict[str, Any]:
        if offset not in day_buckets:
            day_buckets[offset] = {"used_gb": 0.0, "target_gb": 0.0, "items": []}
        return day_buckets[offset]

    def _day_target(offset: int, remaining_unplaced: List[Dict[str, Any]]) -> float:
        if policy_mode == "fixed" and fixed_cap_gb is not None:
            return fixed_cap_gb
        if offset == 0:
            return cap_gb
        b = _get_bucket(offset)
        p_rate, _, _ = compute_expiry_pressure_from_day(offset, b["used_gb"], remaining_unplaced)
        t = round(max(usage_target_gb, p_rate), 4)
        b["target_gb"] = max(float(b.get("target_gb") or 0.0), t)
        return b["target_gb"]

    # Receding-horizon water-filling placement across [0 .. max_offset]
    for idx, item in enumerate(daily_candidates):
        amt = round(float(item.get("amount_gb") or 0.5), 4)
        max_offset = item["days_to_expire"] if item["days_to_expire"] is not None else 30
        max_offset = max(0, int(max_offset))
        remaining_slice = daily_candidates[idx:]

        assigned_offset: Optional[int] = None
        for d in range(0, max_offset + 1):
            b = _get_bucket(d)
            d_cap = _day_target(d, remaining_slice)
            fits_cap = (b["used_gb"] + amt) <= (d_cap + 1e-6)
            single_oversize = (b["used_gb"] <= 1e-6) and (amt > d_cap)
            if fits_cap or single_oversize:
                assigned_offset = d
                b["used_gb"] = round(b["used_gb"] + amt, 4)
                b["target_gb"] = d_cap
                b["items"].append(item)
                break

        if assigned_offset is None:
            # Discrete pack-size smoothing or fixed-cap overflow: place on the least-loaded day in [0, max_offset].
            # When tied and today already had a redemption, prefer a future day to avoid redundant OTP prompts today.
            def _load_key(d: int) -> Tuple[float, int, int]:
                used = round(_get_bucket(d)["used_gb"], 4)
                tie_today = (1 if (d == 0 and redeemed_daily_today_gb > 1e-6) else 0)
                return (used, tie_today, d)

            best_d = min(range(0, max_offset + 1), key=_load_key)
            b = _get_bucket(best_d)
            d_cap = _day_target(best_d, remaining_slice)
            b["used_gb"] = round(b["used_gb"] + amt, 4)
            b["target_gb"] = d_cap
            b["items"].append(item)
            assigned_offset = best_d
            item["cap_overflow"] = True
        else:
            item["cap_overflow"] = False

        sched_date = (ref_date + dt.timedelta(days=assigned_offset)).isoformat()
        item["scheduled_date"] = sched_date
        item["scheduled_day_offset"] = assigned_offset

        if assigned_offset == 0:
            if item["cap_overflow"] and policy_mode == "fixed":
                item["action"] = "OVERFLOW_EXPIRING_TODAY"
                item["priority"] = "medium"
                item["reason"] = (
                    f"今日已达固定上限 {cap_gb:.2f} GB，但该券临期/今晚过期（剩 {item['days_to_expire']} 天），"
                    "为避免超出固定上限未自动排入，可按今日实际用量决定是否额外核销。"
                )
                hold_list.append(item)
            elif item["days_to_expire"] is not None and item["days_to_expire"] <= 1:
                item["action"] = "URGENT_USE_TODAY"
                item["priority"] = "high"
                mode_lbl = f"动态目标 {cap_gb:.2f} GB/天" if policy_mode == "dynamic" else f"上限 {cap_gb:.2f} GB/天"
                item["reason"] = (
                    f"日包即将过期（剩 {item['days_to_expire']} 天），已按{mode_lbl}排入今日核销清单，避免过期作废！"
                )
                batch_redeem_now.append(item)
            else:
                item["action"] = "PACED_USE_TODAY"
                item["priority"] = "medium"
                if policy_mode == "dynamic":
                    item["reason"] = (
                        f"按动态日包目标 {cap_gb:.2f} GB/天（{pressure_reason}）排入今日核销"
                        f"（有效期至 {item['expires_at'] or '未知'}），平滑消耗不浪费。"
                    )
                else:
                    item["reason"] = (
                        f"按固定日包上限 {cap_gb:.2f} GB/天 错峰排期，今日安排核销（有效期至 {item['expires_at'] or '未知'}）。"
                    )
                batch_redeem_now.append(item)
        else:
            item["action"] = "SCHEDULED_LATER"
            item["priority"] = "low"
            exp_txt = f"距过期还有 {item['days_to_expire']} 天" if item["days_to_expire"] is not None else "有效期未知"
            mode_lbl = f"今日动态目标 {cap_gb:.2f} GB" if policy_mode == "dynamic" else f"固定上限 {cap_gb:.2f} GB/天"
            item["reason"] = (
                f"{mode_lbl} 已覆盖，已错峰排期至 {sched_date} 核销（{exp_txt}），避免当天用不完浪费。"
            )
            hold_list.append(item)

    daily_pack_schedule: List[Dict[str, Any]] = []
    for offset in sorted(day_buckets.keys()):
        b = day_buckets[offset]
        if not b["items"]:
            continue
        sched_d = (ref_date + dt.timedelta(days=offset)).isoformat()
        daily_pack_schedule.append(
            {
                "date": sched_d,
                "day_offset": offset,
                "target_gb": round(float(b.get("target_gb") or cap_gb), 4),
                "total_gb": round(sum(float(x.get("amount_gb") or 0.0) for x in b["items"]), 4),
                "already_redeemed_gb": redeemed_daily_today_gb if offset == 0 else 0.0,
                "coupons": [
                    {
                        "id": x["id"],
                        "coupon_name": x["coupon_name"],
                        "amount_gb": x.get("amount_gb"),
                        "expires_at": x.get("expires_at", ""),
                        "action": x.get("action", ""),
                    }
                    for x in b["items"]
                ],
            }
        )

    scheduled_today_daily_gb = round(
        sum(float(x.get("amount_gb") or 0.0) for x in batch_redeem_now if x.get("coupon_type") == "daily_pack"),
        4,
    )

    if expired_now:
        conn.commit()

    # Sort urgent first, free_bill & monthly_pool before daily_pack within same priority
    prio_rank = {"high": 0, "medium": 1, "low": 2}
    type_rank = {"free_bill": 0, "monthly_pool": 1, "short_pack": 2, "daily_pack": 3}
    batch_redeem_now.sort(
        key=lambda x: (
            prio_rank.get(x["priority"], 9),
            type_rank.get(x["coupon_type"], 9),
            x["days_to_expire"] if x["days_to_expire"] is not None else 999,
            x["id"],
        )
    )
    hold_list.sort(
        key=lambda x: (
            x.get("scheduled_day_offset", 999),
            x["days_to_expire"] if x["days_to_expire"] is not None else 999,
            x["id"],
        )
    )

    total_redeem_gb = round(sum((x.get("amount_gb") or 0.0) for x in batch_redeem_now), 2)
    total_hold_gb = round(sum((x.get("amount_gb") or 0.0) for x in hold_list), 2)

    lines: List[str] = [forecast["summary"]]
    if batch_redeem_now:
        names = "、".join(
            f"[#{c['id']}] {c['coupon_name']}({c['action']}, 止 {c['expires_at'] or '未知'})"
            for c in batch_redeem_now
        )
        lines.append(f"建议今日核销 {len(batch_redeem_now)} 张流量券（共 {total_redeem_gb:.2f} GB）：{names}")
    else:
        lines.append("今日暂无需要核销的流量券。")
    if daily_pack_schedule:
        sched_parts = []
        for s in daily_pack_schedule:
            c_ids = "+".join(f"#{c['id']}({c['coupon_name']})" for c in s["coupons"])
            sched_parts.append(f"{s['date']}({s['total_gb']:.2f}GB: {c_ids})")
        mode_tag = f"动态目标 {cap_gb:.2f} GB/天" if policy_mode == "dynamic" else f"固定上限 {cap_gb:.2f} GB/天"
        lines.append(f"日包错峰排期（{mode_tag}，今日已核销 {redeemed_daily_today_gb:.2f} GB）：{' → '.join(sched_parts)}")
    if hold_list:
        names = "、".join(
            (
                f"[#{c['id']}] {c['coupon_name']}(排期 {c['scheduled_date']})"
                if c.get("scheduled_date")
                else (
                    f"[#{c['id']}] {c['coupon_name']}(剩 {c['days_to_expire']} 天)"
                    if c["days_to_expire"] is not None
                    else f"[#{c['id']}] {c['coupon_name']}"
                )
            )
            for c in hold_list
        )
        lines.append(f"暂存/后续排期 {len(hold_list)} 张（共 {total_hold_gb:.2f} GB）：{names}")

    return {
        "date": ref_date.isoformat(),
        "account_label": account,
        "traffic_forecast": forecast,
        "daily_pack_policy": {
            "mode": policy_mode,
            "driver": driver,
            "daily_cap_gb": cap_gb,
            "effective_target_gb": cap_gb,
            "fixed_cap_gb": fixed_cap_gb,
            "expected_daily_burn_gb": expected_burn_gb,
            "usage_target_gb": usage_target_gb,
            "expiry_pressure_gb": expiry_pressure_gb,
            "pressure_reason": pressure_reason,
            "redeemed_today_gb": redeemed_daily_today_gb,
            "remaining_cap_today_gb": round(max(0.0, cap_gb - redeemed_daily_today_gb), 4),
            "scheduled_today_gb": scheduled_today_daily_gb,
        },
        "daily_pack_schedule": daily_pack_schedule,
        "batch_redeem_now": batch_redeem_now,
        "hold_list": hold_list,
        "expired_newly_marked": expired_now,
        "other_coupons": other_coupons,
        "summary_lines": lines,
    }


def cmd_init(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    conn.close()
    print(json.dumps({"ok": True, "db": str(Path(args.db)), "schema_version": SCHEMA_VERSION}, ensure_ascii=False))


def cmd_account_set(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ts = now_iso()
    existing = conn.execute("SELECT * FROM accounts WHERE account_label = ?", (args.account,)).fetchone()
    mode_val: Optional[str] = getattr(args, "daily_mode", None)
    cap_val: Optional[float] = args.daily_cap_gb
    if cap_val is not None:
        if cap_val <= 0:
            mode_val = "auto"
            cap_val = 0.0
        elif mode_val is None:
            mode_val = "fixed"
    elif mode_val == "auto":
        cap_val = 0.0

    if existing:
        conn.execute(
            """
            UPDATE accounts
            SET phone_masked = COALESCE(?, phone_masked),
                preferred_device = COALESCE(?, preferred_device),
                fallback_device = COALESCE(?, fallback_device),
                daily_pack_mode = COALESCE(?, daily_pack_mode),
                daily_pack_cap_gb = COALESCE(?, daily_pack_cap_gb),
                notes = COALESCE(?, notes),
                updated_at = ?
            WHERE account_label = ?
            """,
            (args.phone, args.device, args.fallback_device, mode_val, cap_val, args.notes, ts, args.account),
        )
    else:
        conn.execute(
            """
            INSERT INTO accounts(account_label, phone_masked, preferred_device, fallback_device, daily_pack_mode, daily_pack_cap_gb, notes, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                args.account,
                args.phone or "",
                args.device or "",
                args.fallback_device or "",
                mode_val or "auto",
                cap_val if cap_val is not None else 0.0,
                args.notes or "",
                ts,
                ts,
            ),
        )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM accounts WHERE account_label = ?", (args.account,)).fetchone())
    conn.close()
    print(json.dumps({"ok": True, "account": row}, ensure_ascii=False, indent=2))


def cmd_account_list(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    rows = [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY account_label").fetchall()]
    conn.close()
    print(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2))


def cmd_check_status(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    run_date = args.date or today_str()
    ref_date = parse_date(run_date) or dt.date.today()
    ym = args.month or run_date[:7]

    acct = conn.execute("SELECT * FROM accounts WHERE account_label = ?", (args.account,)).fetchone()
    daily_rows = conn.execute(
        "SELECT task_type, status, reward_summary, monthly_count, updated_at FROM daily_runs WHERE run_date = ? AND account_label = ?",
        (run_date, args.account),
    ).fetchall()
    daily_map = {r["task_type"]: dict(r) for r in daily_rows}

    perk = conn.execute(
        "SELECT * FROM monthly_perks WHERE year_month = ? AND account_label = ? AND perk_key = 'wangling_2gb'",
        (ym, args.account),
    ).fetchone()
    snap_today = conn.execute(
        "SELECT * FROM traffic_snapshots WHERE snap_date = ? AND account_label = ?",
        (run_date, args.account),
    ).fetchone()
    plan = evaluate_coupons(conn, args.account, ref_date)
    conn.close()

    wangling_claimed = bool(perk and perk["status"] == "claimed")
    result = {
        "account_label": args.account,
        "account": dict(acct) if acct else None,
        "date": run_date,
        "year_month": ym,
        "checkin_today": daily_map.get("checkin"),
        "lucky_wheel_today": daily_map.get("lucky_wheel"),
        "traffic_today": dict(snap_today) if snap_today else None,
        "wangling_2gb_this_month": dict(perk) if perk else None,
        "should_run": {
            "checkin": not (daily_map.get("checkin", {}).get("status") in ("done", "already_done")),
            "lucky_wheel": not (daily_map.get("lucky_wheel", {}).get("status") in ("done", "already_done")),
            "record_traffic": snap_today is None,
            "check_wangling_2gb": not wangling_claimed,
        },
        "traffic_forecast": plan["traffic_forecast"],
        "coupon_plan_summary": plan["summary_lines"],
        "batch_redeem_now_count": len(plan["batch_redeem_now"]),
        "hold_coupons_count": len(plan["hold_list"]),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_record_daily(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ensure_account(conn, args.account)
    ts = now_iso()
    run_date = args.date or today_str()
    conn.execute(
        """
        INSERT INTO daily_runs(run_date, account_label, task_type, status, reward_summary, monthly_count, details_json, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, account_label, task_type) DO UPDATE SET
            status = excluded.status,
            reward_summary = excluded.reward_summary,
            monthly_count = COALESCE(excluded.monthly_count, daily_runs.monthly_count),
            details_json = excluded.details_json,
            updated_at = excluded.updated_at
        """,
        (run_date, args.account, args.task, args.status, args.summary or "", args.monthly_count, args.details_json or "{}", ts, ts),
    )
    if args.coupon_name:
        upsert_coupon_row(
            conn,
            account=args.account,
            source=args.task,
            coupon_name=args.coupon_name,
            acquired_date=run_date,
            expires_at=args.coupon_expires or "",
            coupon_type=args.coupon_type or "auto",
            amount_gb=args.coupon_gb,
            notes=args.summary or "",
        )
    conn.commit()
    conn.close()
    print(
        json.dumps(
            {
                "ok": True,
                "run_date": run_date,
                "account": args.account,
                "task": args.task,
                "status": args.status,
                "summary": args.summary or "",
                "coupon_recorded": args.coupon_name or None,
            },
            ensure_ascii=False,
        )
    )


def cmd_record_wangling(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ensure_account(conn, args.account)
    ts = now_iso()
    run_date = args.date or today_str()
    ym = args.month or run_date[:7]
    claimed_at = ts if args.status == "claimed" else ""
    conn.execute(
        """
        INSERT INTO monthly_perks(year_month, account_label, perk_key, status, reward_text, claimed_at, expires_at, notes, updated_at)
        VALUES(?, ?, 'wangling_2gb', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(year_month, account_label, perk_key) DO UPDATE SET
            status = excluded.status,
            reward_text = CASE WHEN excluded.reward_text != '' THEN excluded.reward_text ELSE monthly_perks.reward_text END,
            claimed_at = CASE WHEN excluded.claimed_at != '' THEN excluded.claimed_at ELSE monthly_perks.claimed_at END,
            expires_at = CASE WHEN excluded.expires_at != '' THEN excluded.expires_at ELSE monthly_perks.expires_at END,
            notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE monthly_perks.notes END,
            updated_at = excluded.updated_at
        """,
        (ym, args.account, args.status, args.reward or "2GB流量月包券", claimed_at, args.expires or "", args.notes or "", ts),
    )
    conn.execute(
        """
        INSERT INTO daily_runs(run_date, account_label, task_type, status, reward_summary, details_json, created_at, updated_at)
        VALUES(?, ?, 'wangling_2gb', ?, ?, '{}', ?, ?)
        ON CONFLICT(run_date, account_label, task_type) DO UPDATE SET
            status = excluded.status,
            reward_summary = excluded.reward_summary,
            updated_at = excluded.updated_at
        """,
        (run_date, args.account, "done" if args.status == "claimed" else args.status, args.notes or args.reward or "2GB流量月包券", ts, ts),
    )
    if args.status == "claimed":
        upsert_coupon_row(
            conn,
            account=args.account,
            source="wangling_2gb",
            coupon_name=args.reward or "2GB流量月包券",
            acquired_date=run_date,
            expires_at=args.expires or "",
            coupon_type="monthly_pool",
            amount_gb=2.0,
            notes=args.notes or "网龄月月领权益",
        )
    conn.commit()
    conn.close()
    print(json.dumps({"ok": True, "year_month": ym, "account": args.account, "perk_key": "wangling_2gb", "status": args.status}, ensure_ascii=False))


def cmd_record_traffic(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ensure_account(conn, args.account)
    ts = now_iso()
    snap_date = args.date or today_str()
    ref_date = parse_date(snap_date) or dt.date.today()

    prev = conn.execute(
        """
        SELECT snap_date, remaining_gb FROM traffic_snapshots
        WHERE account_label = ? AND snap_date < ?
        ORDER BY snap_date DESC LIMIT 1
        """,
        (args.account, snap_date),
    ).fetchone()

    delta_used: Optional[float] = None
    if prev:
        prev_d = parse_date(prev["snap_date"])
        if prev_d and (prev_d.year, prev_d.month) == (ref_date.year, ref_date.month):
            diff = round(float(prev["remaining_gb"]) - float(args.remaining_gb), 4)
            if diff >= 0:
                delta_used = diff

    conn.execute(
        """
        INSERT INTO traffic_snapshots(snap_date, account_label, remaining_gb, balance_yuan, ai_beans, delta_used_gb, raw_text, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(snap_date, account_label) DO UPDATE SET
            remaining_gb = excluded.remaining_gb,
            balance_yuan = COALESCE(excluded.balance_yuan, traffic_snapshots.balance_yuan),
            ai_beans = COALESCE(excluded.ai_beans, traffic_snapshots.ai_beans),
            delta_used_gb = excluded.delta_used_gb,
            raw_text = excluded.raw_text,
            updated_at = excluded.updated_at
        """,
        (snap_date, args.account, round(float(args.remaining_gb), 4), args.balance_yuan, args.ai_beans, delta_used, args.raw_text or "", ts, ts),
    )
    conn.commit()
    forecast = compute_traffic_forecast(conn, args.account, ref_date)
    conn.close()
    print(json.dumps({"ok": True, "snap_date": snap_date, "delta_used_gb": delta_used, "forecast": forecast}, ensure_ascii=False, indent=2))


def cmd_upsert_coupon(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ensure_account(conn, args.account)
    acq = args.acquired_date or today_str()
    upsert_coupon_row(
        conn,
        account=args.account,
        source=args.source,
        coupon_name=args.name,
        acquired_date=acq,
        expires_at=args.expires or "",
        coupon_type=args.coupon_type,
        amount_gb=args.amount_gb,
        validity_rule=args.validity_rule or "",
        notes=args.notes or "",
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM coupons WHERE account_label = ? AND coupon_name = ? AND (expires_at = ? OR acquired_date = ?) ORDER BY id DESC LIMIT 1",
        (args.account, args.name, args.expires or "", acq),
    ).fetchone()
    row_dict = dict(row) if row else {}
    conn.close()
    print(json.dumps({"ok": True, "coupon": row_dict}, ensure_ascii=False, indent=2))


def cmd_plan_coupons(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ref_date = parse_date(args.date) if args.date else dt.date.today()
    if ref_date is None:
        ref_date = dt.date.today()
    plan = evaluate_coupons(conn, args.account, ref_date, daily_cap_gb=args.daily_cap_gb)
    conn.close()
    print(json.dumps(plan, ensure_ascii=False, indent=2))


def expire_stale_sms_requests(conn: sqlite3.Connection) -> None:
    now = now_iso()
    conn.execute(
        "UPDATE sms_requests SET status = 'expired', code = '' WHERE status = 'pending' AND expires_at < ?",
        (now,),
    )


def cmd_sms_create(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ensure_account(conn, args.account)
    expire_stale_sms_requests(conn)
    now_dt = dt.datetime.now().astimezone()
    exp_dt = now_dt + dt.timedelta(seconds=args.ttl)
    phone = args.phone or ""
    if not phone:
        row = conn.execute("SELECT phone_masked FROM accounts WHERE account_label = ?", (args.account,)).fetchone()
        if row:
            phone = row["phone_masked"] or ""
    cur = conn.execute(
        """
        INSERT INTO sms_requests(account_label, purpose, phone_masked, status, code, created_at, expires_at)
        VALUES(?, ?, ?, 'pending', '', ?, ?)
        """,
        (args.account, args.purpose, phone, now_dt.isoformat(timespec="seconds"), exp_dt.isoformat(timespec="seconds")),
    )
    conn.commit()
    req = dict(conn.execute("SELECT * FROM sms_requests WHERE id = ?", (cur.lastrowid,)).fetchone())
    conn.close()
    print(json.dumps({"ok": True, "request": req}, ensure_ascii=False, indent=2))


def cmd_sms_submit(args: argparse.Namespace) -> None:
    code = re.sub(r"\s+", "", args.code or "")
    if not re.fullmatch(r"[0-9A-Za-z]{4,8}", code):
        print(json.dumps({"ok": False, "error": "Invalid verification code format (expected 4-8 digits)"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    conn = connect_db(Path(args.db))
    expire_stale_sms_requests(conn)
    row = conn.execute("SELECT * FROM sms_requests WHERE id = ?", (args.request_id,)).fetchone()
    if not row:
        conn.close()
        print(json.dumps({"ok": False, "error": f"Request #{args.request_id} not found"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    if row["status"] != "pending":
        conn.close()
        print(json.dumps({"ok": False, "error": f"Request #{args.request_id} is already {row['status']}"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    ts = now_iso()
    conn.execute(
        "UPDATE sms_requests SET status = 'submitted', code = ?, submitted_at = ? WHERE id = ?",
        (code, ts, args.request_id),
    )
    conn.commit()
    conn.close()
    print(json.dumps({"ok": True, "request_id": args.request_id, "status": "submitted", "submitted_at": ts}, ensure_ascii=False))


def cmd_sms_wait(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    deadline = time.time() + args.timeout
    while True:
        conn = connect_db(db_path)
        expire_stale_sms_requests(conn)
        conn.commit()
        row = conn.execute("SELECT * FROM sms_requests WHERE id = ?", (args.request_id,)).fetchone()
        conn.close()
        if not row:
            print(json.dumps({"ok": False, "error": f"Request #{args.request_id} not found"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        st = row["status"]
        if st == "submitted" and row["code"]:
            print(json.dumps({"ok": True, "request_id": row["id"], "status": "submitted", "code": row["code"], "purpose": row["purpose"]}, ensure_ascii=False))
            return
        if st in ("cancelled", "expired", "consumed", "failed"):
            print(json.dumps({"ok": False, "request_id": row["id"], "status": st, "error": f"Request ended with status={st}"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        if time.time() >= deadline:
            print(json.dumps({"ok": False, "request_id": row["id"], "status": "timeout", "error": f"Timed out after {args.timeout}s waiting for Web SMS input"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        time.sleep(1.0)


def cmd_sms_consume(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ts = now_iso()
    cur = conn.execute(
        "UPDATE sms_requests SET status = ?, code = '***', result_note = ?, consumed_at = ? WHERE id = ?",
        (args.status, args.note or "", ts, args.request_id),
    )
    conn.commit()
    conn.close()
    print(json.dumps({"ok": cur.rowcount > 0, "request_id": args.request_id, "status": args.status, "consumed_at": ts}, ensure_ascii=False))


def cmd_sms_cancel(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ts = now_iso()
    cur = conn.execute(
        "UPDATE sms_requests SET status = 'cancelled', code = '', result_note = ?, consumed_at = ? WHERE id = ? AND status IN ('pending', 'submitted')",
        (args.note or "已取消", ts, args.request_id),
    )
    conn.commit()
    conn.close()
    print(json.dumps({"ok": cur.rowcount > 0, "request_id": args.request_id, "status": "cancelled"}, ensure_ascii=False))


def cmd_sms_list(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    expire_stale_sms_requests(conn)
    conn.commit()
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, account_label, purpose, phone_masked, status, result_note, created_at, expires_at, submitted_at, consumed_at FROM sms_requests ORDER BY id DESC LIMIT ?",
            (args.limit,),
        ).fetchall()
    ]
    conn.close()
    print(json.dumps({"requests": rows}, ensure_ascii=False, indent=2))


def cmd_mark_redeemed(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    ts = now_iso()
    cur = conn.execute(
        "UPDATE coupons SET redeemed = 1, status = 'redeemed', redeemed_at = ? WHERE id = ?",
        (ts, args.coupon_id),
    )
    conn.commit()
    conn.close()
    print(json.dumps({"ok": cur.rowcount > 0, "coupon_id": args.coupon_id, "redeemed_at": ts}, ensure_ascii=False))


def cmd_history(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    where = ""
    params: Tuple[Any, ...] = ()
    if args.account:
        where = "WHERE account_label = ?"
        params = (args.account,)
    daily = [
        dict(r)
        for r in conn.execute(
            f"SELECT run_date, account_label, task_type, status, reward_summary, monthly_count, updated_at FROM daily_runs {where} ORDER BY run_date DESC, id DESC LIMIT ?",
            params + (args.limit,),
        ).fetchall()
    ]
    perks = [
        dict(r)
        for r in conn.execute(
            f"SELECT year_month, account_label, perk_key, status, reward_text, claimed_at, expires_at, notes FROM monthly_perks {where} ORDER BY year_month DESC LIMIT ?",
            params + (args.limit,),
        ).fetchall()
    ]
    traffic = [
        dict(r)
        for r in conn.execute(
            f"SELECT snap_date, account_label, remaining_gb, delta_used_gb, balance_yuan, ai_beans FROM traffic_snapshots {where} ORDER BY snap_date DESC LIMIT ?",
            params + (args.limit,),
        ).fetchall()
    ]
    coupons = [
        dict(r)
        for r in conn.execute(
            f"SELECT id, account_label, source, coupon_name, coupon_type, amount_gb, acquired_date, expires_at, status, redeemed, redeemed_at, notes FROM coupons {where} ORDER BY acquired_date DESC, id DESC LIMIT ?",
            params + (args.limit,),
        ).fetchall()
    ]
    conn.close()
    print(
        json.dumps(
            {"daily_runs": daily, "monthly_perks": perks, "traffic_snapshots": traffic, "coupons": coupons},
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_export(args: argparse.Namespace) -> None:
    conn = connect_db(Path(args.db))
    out_path = Path(args.output).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.format == "sql":
        with out_path.open("w", encoding="utf-8") as f:
            for line in conn.iterdump():
                f.write(f"{line}\n")
        conn.close()
        print(json.dumps({"ok": True, "format": "sql", "output": str(out_path)}, ensure_ascii=False))
        return

    payload = {
        "schema_version": SCHEMA_VERSION,
        "exported_at": now_iso(),
        "accounts": [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY account_label").fetchall()],
        "daily_runs": [dict(r) for r in conn.execute("SELECT * FROM daily_runs ORDER BY run_date, id").fetchall()],
        "monthly_perks": [dict(r) for r in conn.execute("SELECT * FROM monthly_perks ORDER BY year_month, id").fetchall()],
        "traffic_snapshots": [dict(r) for r in conn.execute("SELECT * FROM traffic_snapshots ORDER BY snap_date, id").fetchall()],
        "coupons": [dict(r) for r in conn.execute("SELECT * FROM coupons ORDER BY acquired_date, id").fetchall()],
    }
    conn.close()
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": True,
                "format": "json",
                "output": str(out_path),
                "counts": {
                    "accounts": len(payload["accounts"]),
                    "daily_runs": len(payload["daily_runs"]),
                    "monthly_perks": len(payload["monthly_perks"]),
                    "traffic_snapshots": len(payload["traffic_snapshots"]),
                    "coupons": len(payload["coupons"]),
                },
            },
            ensure_ascii=False,
        )
    )


def cmd_import(args: argparse.Namespace) -> None:
    in_path = Path(args.input).expanduser()
    if not in_path.exists():
        print(json.dumps({"ok": False, "error": f"File not found: {in_path}"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    db_path = Path(args.db)
    if args.format == "sql" or in_path.suffix.lower() == ".sql":
        if args.mode == "replace" and db_path.exists():
            db_path.unlink()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(in_path.read_text(encoding="utf-8"))
        conn.commit()
        conn.close()
        # Run init_schema to ensure v2 columns exist if importing v1 SQL
        conn2 = connect_db(db_path)
        conn2.close()
        print(json.dumps({"ok": True, "format": "sql", "mode": args.mode, "db": str(db_path)}, ensure_ascii=False))
        return

    payload = json.loads(in_path.read_text(encoding="utf-8"))
    conn = connect_db(db_path)

    if args.mode == "replace":
        conn.executescript(
            """
            DELETE FROM traffic_snapshots;
            DELETE FROM coupons;
            DELETE FROM monthly_perks;
            DELETE FROM daily_runs;
            DELETE FROM accounts;
            """
        )

    counts = {"accounts": 0, "daily_runs": 0, "monthly_perks": 0, "traffic_snapshots": 0, "coupons": 0}
    ts = now_iso()

    for a in payload.get("accounts", []):
        imp_mode = str(a.get("daily_pack_mode") or "auto").strip().lower()
        imp_cap = float(a.get("daily_pack_cap_gb", 0.0) or 0.0)
        if imp_mode not in ("auto", "fixed"):
            imp_mode = "auto"
        if imp_mode == "auto":
            imp_cap = 0.0
        conn.execute(
            """
            INSERT INTO accounts(account_label, phone_masked, preferred_device, fallback_device, daily_pack_mode, daily_pack_cap_gb, notes, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_label) DO UPDATE SET
                phone_masked = excluded.phone_masked,
                preferred_device = excluded.preferred_device,
                fallback_device = excluded.fallback_device,
                daily_pack_mode = excluded.daily_pack_mode,
                daily_pack_cap_gb = excluded.daily_pack_cap_gb,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (
                a["account_label"],
                a.get("phone_masked", ""),
                a.get("preferred_device", ""),
                a.get("fallback_device", ""),
                imp_mode,
                imp_cap,
                a.get("notes", ""),
                a.get("created_at", ts),
                a.get("updated_at", ts),
            ),
        )
        counts["accounts"] += 1

    for r in payload.get("daily_runs", []):
        conn.execute(
            """
            INSERT INTO daily_runs(run_date, account_label, task_type, status, reward_summary, monthly_count, details_json, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_date, account_label, task_type) DO UPDATE SET
                status = excluded.status,
                reward_summary = excluded.reward_summary,
                monthly_count = COALESCE(excluded.monthly_count, daily_runs.monthly_count),
                details_json = excluded.details_json,
                updated_at = excluded.updated_at
            """,
            (r["run_date"], r["account_label"], r["task_type"], r["status"], r.get("reward_summary", ""), r.get("monthly_count"), r.get("details_json", "{}"), r.get("created_at", ts), r.get("updated_at", ts)),
        )
        counts["daily_runs"] += 1

    for p in payload.get("monthly_perks", []):
        conn.execute(
            """
            INSERT INTO monthly_perks(year_month, account_label, perk_key, status, reward_text, claimed_at, expires_at, notes, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(year_month, account_label, perk_key) DO UPDATE SET
                status = excluded.status,
                reward_text = excluded.reward_text,
                claimed_at = excluded.claimed_at,
                expires_at = excluded.expires_at,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (p["year_month"], p["account_label"], p["perk_key"], p["status"], p.get("reward_text", ""), p.get("claimed_at", ""), p.get("expires_at", ""), p.get("notes", ""), p.get("updated_at", ts)),
        )
        counts["monthly_perks"] += 1

    for t in payload.get("traffic_snapshots", []):
        conn.execute(
            """
            INSERT INTO traffic_snapshots(snap_date, account_label, remaining_gb, balance_yuan, ai_beans, delta_used_gb, raw_text, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snap_date, account_label) DO UPDATE SET
                remaining_gb = excluded.remaining_gb,
                balance_yuan = COALESCE(excluded.balance_yuan, traffic_snapshots.balance_yuan),
                ai_beans = COALESCE(excluded.ai_beans, traffic_snapshots.ai_beans),
                delta_used_gb = excluded.delta_used_gb,
                raw_text = excluded.raw_text,
                updated_at = excluded.updated_at
            """,
            (t["snap_date"], t["account_label"], t["remaining_gb"], t.get("balance_yuan"), t.get("ai_beans"), t.get("delta_used_gb"), t.get("raw_text", ""), t.get("created_at", ts), t.get("updated_at", ts)),
        )
        counts["traffic_snapshots"] += 1

    for c in payload.get("coupons", []):
        upsert_coupon_row(
            conn,
            account=c["account_label"],
            source=c["source"],
            coupon_name=c["coupon_name"],
            acquired_date=c["acquired_date"],
            expires_at=c.get("expires_at", ""),
            coupon_type=c.get("coupon_type", "auto"),
            amount_gb=c.get("amount_gb"),
            validity_rule=c.get("validity_rule", ""),
            notes=c.get("notes", ""),
            status=c.get("status", "active"),
            redeemed=int(c.get("redeemed", 0)),
            redeemed_at=c.get("redeemed_at", ""),
        )
        counts["coupons"] += 1

    conn.commit()
    conn.close()
    print(json.dumps({"ok": True, "format": "json", "mode": args.mode, "db": str(db_path), "imported": counts}, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="Path to SQLite database file")

    p = argparse.ArgumentParser(description="China Mobile benefits SQLite ledger & coupon planner CLI", parents=[common])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", parents=[common], help="Initialize/migrate SQLite database")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("account-set", parents=[common], help="Add or update a tracked account & device config")
    sp.add_argument("--account", default="default")
    sp.add_argument("--phone", help="Masked phone number (e.g. 138****0000)")
    sp.add_argument("--device", help="Preferred ADB device serial")
    sp.add_argument("--fallback-device", help="Fallback ADB device serial")
    sp.add_argument("--daily-mode", choices=["auto", "fixed"], default=None, help="Daily-pack quota mode: 'auto' (dynamic adaptive, default) or 'fixed'")
    sp.add_argument("--daily-cap-gb", type=float, default=None, help="Fixed daily-pack GB cap (set 0 to enable dynamic auto mode)")
    sp.add_argument("--notes", help="Optional notes")
    sp.set_defaults(func=cmd_account_set)

    sp = sub.add_parser("account-list", parents=[common], help="List configured accounts")
    sp.set_defaults(func=cmd_account_list)

    sp = sub.add_parser("check-status", parents=[common], help="Check today's, monthly, traffic, and coupon status")
    sp.add_argument("--account", default="default")
    sp.add_argument("--date", help="YYYY-MM-DD (defaults to today)")
    sp.add_argument("--month", help="YYYY-MM (defaults to date's month)")
    sp.set_defaults(func=cmd_check_status)

    sp = sub.add_parser("record-daily", parents=[common], help="Record a daily checkin or lucky_wheel run")
    sp.add_argument("--account", default="default")
    sp.add_argument("--task", required=True, choices=["checkin", "lucky_wheel"])
    sp.add_argument("--status", required=True, choices=["done", "already_done", "needs_sms", "login_expired", "failed"])
    sp.add_argument("--summary", default="")
    sp.add_argument("--monthly-count", type=int)
    sp.add_argument("--coupon-name", default="")
    sp.add_argument("--coupon-expires", default="")
    sp.add_argument("--coupon-type", default="auto", choices=["auto", "monthly_pool", "free_bill", "daily_pack", "short_pack", "bill_coupon", "other"])
    sp.add_argument("--coupon-gb", type=float, default=None)
    sp.add_argument("--details-json", default="{}")
    sp.add_argument("--date", help="YYYY-MM-DD")
    sp.set_defaults(func=cmd_record_daily)

    sp = sub.add_parser("record-wangling", parents=[common], help="Record monthly 网龄 2GB perk status")
    sp.add_argument("--account", default="default")
    sp.add_argument("--status", required=True, choices=["claimed", "available_needs_sms", "unavailable"])
    sp.add_argument("--reward", default="2GB流量月包券")
    sp.add_argument("--expires", default="")
    sp.add_argument("--notes", default="")
    sp.add_argument("--month", help="YYYY-MM")
    sp.add_argument("--date", help="YYYY-MM-DD")
    sp.set_defaults(func=cmd_record_wangling)

    sp = sub.add_parser("record-traffic", parents=[common], help="Record daily general traffic snapshot and forecast burn")
    sp.add_argument("--account", default="default")
    sp.add_argument("--remaining-gb", type=float, required=True, help="Remaining general data in GB")
    sp.add_argument("--balance-yuan", type=float, default=None)
    sp.add_argument("--ai-beans", type=int, default=None)
    sp.add_argument("--raw-text", default="")
    sp.add_argument("--date", help="YYYY-MM-DD")
    sp.set_defaults(func=cmd_record_traffic)

    sp = sub.add_parser("upsert-coupon", parents=[common], help="Add or update a data/bill coupon in the ledger")
    sp.add_argument("--account", default="default")
    sp.add_argument("--source", default="wallet_sync", help="Origin (lucky_wheel, wangling_2gb, checkin, wallet_sync)")
    sp.add_argument("--name", required=True, help="Coupon name (e.g. 2GB月包, 500MB日包)")
    sp.add_argument("--coupon-type", default="auto", choices=["auto", "monthly_pool", "free_bill", "daily_pack", "short_pack", "bill_coupon", "other"])
    sp.add_argument("--amount-gb", type=float, default=None)
    sp.add_argument("--acquired-date", help="YYYY-MM-DD")
    sp.add_argument("--expires", default="", help="Expiry date (YYYY-MM-DD or YYYY-MM-DD HH:MM)")
    sp.add_argument("--validity-rule", default="")
    sp.add_argument("--notes", default="")
    sp.set_defaults(func=cmd_upsert_coupon)

    sp = sub.add_parser("plan-coupons", parents=[common], help="Compute traffic forecast & coupon redemption advice")
    sp.add_argument("--account", default="default")
    sp.add_argument("--date", help="Reference date YYYY-MM-DD (defaults to today)")
    sp.add_argument("--daily-cap-gb", type=float, default=None, help="Override daily-pack GB cap for this plan")
    sp.set_defaults(func=cmd_plan_coupons)

    sp = sub.add_parser("mark-redeemed", parents=[common], help="Mark a coupon as redeemed by ID")
    sp.add_argument("--coupon-id", type=int, required=True)
    sp.set_defaults(func=cmd_mark_redeemed)

    sp = sub.add_parser("sms-create", parents=[common], help="Create a pending SMS verification request for the Web UI")
    sp.add_argument("--account", default="default")
    sp.add_argument("--purpose", required=True, help="Human-readable purpose (e.g. 核销 2GB 流量月包)")
    sp.add_argument("--phone", default="", help="Masked phone number (defaults to account phone)")
    sp.add_argument("--ttl", type=int, default=300, help="Seconds before request expires (default 300)")
    sp.set_defaults(func=cmd_sms_create)

    sp = sub.add_parser("sms-submit", parents=[common], help="Submit SMS verification code for a pending request")
    sp.add_argument("--request-id", type=int, required=True)
    sp.add_argument("--code", required=True)
    sp.set_defaults(func=cmd_sms_submit)

    sp = sub.add_parser("sms-wait", parents=[common], help="Block until user submits SMS code on Web UI")
    sp.add_argument("--request-id", type=int, required=True)
    sp.add_argument("--timeout", type=int, default=180)
    sp.set_defaults(func=cmd_sms_wait)

    sp = sub.add_parser("sms-consume", parents=[common], help="Mark SMS request consumed/failed and redact OTP code")
    sp.add_argument("--request-id", type=int, required=True)
    sp.add_argument("--status", choices=["consumed", "failed"], default="consumed")
    sp.add_argument("--note", default="")
    sp.set_defaults(func=cmd_sms_consume)

    sp = sub.add_parser("sms-cancel", parents=[common], help="Cancel a pending SMS request")
    sp.add_argument("--request-id", type=int, required=True)
    sp.add_argument("--note", default="已取消")
    sp.set_defaults(func=cmd_sms_cancel)

    sp = sub.add_parser("sms-list", parents=[common], help="List recent SMS verification requests (codes redacted)")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_sms_list)

    sp = sub.add_parser("history", parents=[common], help="Show recent runs, monthly perks, traffic snapshots, and coupons")
    sp.add_argument("--account", default="")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("export", parents=[common], help="Export full database to portable JSON or SQL")
    sp.add_argument("--output", required=True)
    sp.add_argument("--format", choices=["json", "sql"], default="json")
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("import", parents=[common], help="Import portable JSON or SQL backup into local DB")
    sp.add_argument("--input", required=True)
    sp.add_argument("--format", choices=["json", "sql"], default="json")
    sp.add_argument("--mode", choices=["merge", "replace"], default="merge")
    sp.set_defaults(func=cmd_import)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "db"):
        args.db = str(DEFAULT_DB_PATH)
    args.func(args)


if __name__ == "__main__":
    main()
