#!/usr/bin/env python3
"""
Portable Android device helper for the cmcc-benefits skill.

Auto-discovers adb & android CLI across macOS/Linux, resolves online wireless or
USB ADB serials (optionally reading preferred/fallback serials from the local
SQLite ledger), and executes fast batched UI actions, home dashboard traffic
extraction, and coupon wallet parsing for China Mobile App.
"""

import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CMCC_PKG = "com.greenpoint.android.mc10086.activity"
DEFAULT_DB_PATH = Path(
    os.environ.get(
        "CMCC_BENEFITS_DB",
        str(Path.home() / ".local" / "share" / "cmcc-benefits" / "cmcc_benefits.db"),
    )
)


def find_adb() -> str:
    candidates = [
        os.environ.get("CMCC_ADB_PATH", ""),
        str(Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb"),
        str(Path.home() / "Android" / "Sdk" / "platform-tools" / "adb"),
        str(Path.home() / "android-sdk" / "platform-tools" / "adb"),
        shutil.which("adb") or "",
    ]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    raise RuntimeError("adb binary not found. Install Android platform-tools or set CMCC_ADB_PATH.")


def find_android_cli() -> Optional[str]:
    candidates = [
        os.environ.get("CMCC_ANDROID_CLI", ""),
        str(Path.home() / ".local" / "bin" / "android"),
        shutil.which("android") or "",
    ]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


def list_online_devices(adb: str) -> List[str]:
    out = subprocess.check_output([adb, "devices"], text=True, stderr=subprocess.STDOUT)
    devices: List[str] = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def get_account_devices(db_path: Path, account: str) -> Tuple[str, str]:
    if not db_path.exists():
        return ("", "")
    try:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT preferred_device, fallback_device FROM accounts WHERE account_label = ?",
            (account,),
        ).fetchone()
        conn.close()
        if row:
            return (row[0] or "", row[1] or "")
    except Exception:
        pass
    return ("", "")


def resolve_serial(adb: str, explicit: Optional[str], db_path: Path, account: str) -> str:
    online = list_online_devices(adb)
    if not online:
        raise RuntimeError("No online ADB devices found. Connect USB or enable Android Wireless Debugging.")
    if explicit:
        if explicit in online:
            return explicit
        raise RuntimeError(f"Requested device '{explicit}' not online. Online devices: {online}")

    pref, fallback = get_account_devices(db_path, account)
    for candidate in (pref, fallback):
        if candidate and candidate in online:
            return candidate

    for d in online:
        if "_adb-tls-connect._tcp" in d:
            return d
    return online[0]


def adb_shell(adb: str, serial: str, shell_cmd: str) -> str:
    res = subprocess.run(
        [adb, "-s", serial, "shell", shell_cmd],
        text=True,
        capture_output=True,
        check=False,
    )
    return (res.stdout or "") + (res.stderr or "")


def fetch_layout_nodes(android_cli: Optional[str], serial: str) -> List[Dict[str, Any]]:
    if not android_cli:
        return []
    res = subprocess.run(
        [android_cli, "layout", "--device", serial, "--flat", "--no-idle"],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        data = json.loads(res.stdout)
    except Exception:
        return []
    items: List[Dict[str, Any]] = []

    def collect(nodes: Any) -> None:
        if not isinstance(nodes, list):
            return
        for n in nodes:
            if isinstance(n, dict):
                items.append(n)
                collect(n.get("content", []))
                collect(n.get("children", []))

    collect(data)
    return items


def parse_center(node: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    c = (node.get("center") or "").strip("[]")
    parts = [p.strip() for p in c.split(",")]
    if len(parts) == 2 and parts[0].lstrip("-").isdigit() and parts[1].lstrip("-").isdigit():
        return (int(parts[0]), int(parts[1]))
    return None


def simplify_nodes(items: List[Dict[str, Any]], keyword: str = "") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n in items:
        rid = n.get("resource-id") or ""
        if rid.startswith("com.android.systemui"):
            continue
        txt = n.get("text") or ""
        desc = n.get("content-desc") or ""
        if not (txt or desc or ("close_btn" in rid)):
            continue
        if keyword and keyword not in (txt + " " + desc + " " + rid):
            continue
        out.append(
            {
                "id": rid.split("/")[-1] if rid else "",
                "class": (n.get("class") or "").split(".")[-1],
                "text": txt,
                "desc": desc,
                "center": n.get("center") or "",
            }
        )
    return out


def extract_dashboard_metrics(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    titles: List[Tuple[str, Tuple[int, int]]] = []
    values: List[Tuple[str, Tuple[int, int]]] = []
    units: List[Tuple[str, Tuple[int, int]]] = []

    for n in items:
        rid = (n.get("resource-id") or "").split("/")[-1]
        txt = (n.get("text") or "").strip()
        xy = parse_center(n)
        if not xy or not txt:
            continue
        if rid == "new_code_table_item_title":
            titles.append((txt, xy))
        elif rid == "new_code_table_item_value":
            values.append((txt, xy))
        elif rid == "new_code_table_item_unit":
            units.append((txt, xy))

    cards: Dict[str, Dict[str, str]] = {}
    for title, (tx, ty) in titles:
        best_val = ""
        best_val_dist = 99999
        for v, (vx, vy) in values:
            if abs(vx - tx) < 120 and 0 < (ty - vy) < 120:
                d = abs(vx - tx) + abs(ty - vy)
                if d < best_val_dist:
                    best_val_dist = d
                    best_val = v
        best_unit = ""
        best_unit_dist = 99999
        for u, (ux, uy) in units:
            if abs(ux - tx) < 120 and 0 < (ty - uy) < 120:
                d = abs(ux - tx) + abs(ty - uy)
                if d < best_unit_dist:
                    best_unit_dist = d
                    best_unit = u
        cards[title] = {"value": best_val, "unit": best_unit}

    remaining_gb: Optional[float] = None
    balance_yuan: Optional[float] = None
    ai_beans: Optional[int] = None

    for k, v in cards.items():
        if "流量" in k and v["value"]:
            try:
                num = float(v["value"])
                unit = v["unit"].upper()
                remaining_gb = round(num / 1024.0, 4) if unit in ("MB", "M") else round(num, 4)
            except ValueError:
                pass
        elif "话费" in k and v["value"]:
            try:
                balance_yuan = round(float(v["value"]), 2)
            except ValueError:
                pass
        elif "AI豆" in k and v["value"]:
            try:
                ai_beans = int(float(v["value"]))
            except ValueError:
                pass

    return {
        "cards": cards,
        "remaining_gb": remaining_gb,
        "balance_yuan": balance_yuan,
        "ai_beans": ai_beans,
    }


def parse_expiry_text(text: str, today: Optional[dt.date] = None) -> str:
    today = today or dt.date.today()
    m = re.search(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?:\s+(\d{1,2}:\d{2}))?", text)
    if m:
        d = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        return f"{d} {m.group(4)}" if m.group(4) else d
    m_rel = re.search(r"剩\s*(\d+)\s*天", text)
    if m_rel:
        target = today + dt.timedelta(days=int(m_rel.group(1)))
        return target.isoformat()
    if "仅剩" in text and "小时" in text:
        return today.isoformat()
    return ""


def extract_wallet_coupons(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # Collect visible text elements sorted by y then x, ignoring system UI and WebView container title
    ignore_texts = {"我的卡券", "券兑换", "领券中心", "去查看", "图标"}
    rows: List[Tuple[int, int, str]] = []
    for n in items:
        rid = n.get("resource-id") or ""
        cls = n.get("class") or ""
        if rid.startswith("com.android.systemui") or cls.endswith("WebView"):
            continue
        txt = (n.get("text") or "").strip()
        xy = parse_center(n)
        if txt and txt not in ignore_texts and xy and 420 <= xy[1] <= 2180:
            rows.append((xy[1], xy[0], txt))
    rows.sort()

    # Find card headers ("流量券", "话费券", etc.)
    tag_indices = [i for i, (_, _, t) in enumerate(rows) if t in ("流量券", "话费券", "权益券", "语音券")]
    coupons: List[Dict[str, Any]] = []
    for idx_pos, start_i in enumerate(tag_indices):
        tag_y, _, tag_txt = rows[start_i]
        end_i = tag_indices[idx_pos + 1] if idx_pos + 1 < len(tag_indices) else len(rows)
        if tag_txt not in ("流量券", "话费券"):
            continue
        segment_rows = [(y, x, t) for (y, x, t) in rows[start_i + 1 : end_i] if y - tag_y <= 360]
        if not segment_rows:
            continue
        seg_texts = [t for _, _, t in segment_rows]
        # Skip future coupons that are not active yet (e.g. "待生效" / "2027.01.01 00:00生效")
        if any("待生效" in t or (t.endswith("生效") and "失效" not in t) for t in seg_texts):
            continue
        use_btn_xy: Optional[List[int]] = None
        segment: List[str] = []
        for y, x, t in segment_rows:
            if t in ("去使用", "立即使用", "立即兑换"):
                if use_btn_xy is None:
                    use_btn_xy = [x, y]
                continue
            segment.append(t)
        if not segment:
            continue
        name = ""
        expires_raw = ""
        desc_parts: List[str] = []
        for s in segment:
            if not name and not re.fullmatch(r"\d+(?:\.\d+)?", s) and s not in ("GB", "MB", "G", "M", "￥", "元"):
                name = s
            elif any(k in s for k in ("有效期", "剩", "失效")):
                expires_raw = s
            elif s not in ("GB", "MB", "G", "M", "￥") and not re.fullmatch(r"\d+(?:\.\d+)?", s):
                desc_parts.append(s)
        if not name:
            continue
        # For bill coupons, only sync free direct-redeem vouchers ("话费兑换券"), never paid recharge promos.
        if tag_txt == "话费券":
            if "兑换" not in name or any(k in name for k in ("满", "立减", "加赠", "充值")):
                continue
        coupons.append(
            {
                "tag": tag_txt,
                "name": name,
                "expires_raw": expires_raw,
                "expires_at": parse_expiry_text(expires_raw),
                "notes": " ".join(desc_parts),
                "use_btn_xy": use_btn_xy,
            }
        )
    return coupons


def cmd_resolve(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    online = list_online_devices(adb)
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    print(json.dumps({"ok": True, "adb": adb, "android_cli": android_cli, "serial": serial, "online_devices": online}, ensure_ascii=False, indent=2))


def cmd_wake_launch(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)

    adb_shell(
        adb,
        serial,
        f"am force-stop {CMCC_PKG} && input keyevent KEYCODE_WAKEUP && monkey -p {CMCC_PKG} -c android.intent.category.LAUNCHER 1",
    )
    time.sleep(args.wait)

    dismissed: List[Tuple[int, int]] = []
    for _ in range(2):
        nodes = fetch_layout_nodes(android_cli, serial)
        close_el = next(
            (
                n
                for n in nodes
                if "close_btn" in (n.get("resource-id") or "")
                or (n.get("content-desc") or "") == "关闭"
                or (n.get("text") or "") == "跳过"
            ),
            None,
        )
        xy = parse_center(close_el) if close_el else None
        if not xy:
            break
        adb_shell(adb, serial, f"input tap {xy[0]} {xy[1]}")
        dismissed.append(xy)
        time.sleep(1.0)

    focus = adb_shell(adb, serial, "dumpsys window | grep mCurrentFocus | head -n 2").strip()
    nodes = fetch_layout_nodes(android_cli, serial)
    is_login = "LoginActivity" in focus or any("欢迎登录中国移动" in (n.get("text") or "") for n in nodes)
    dashboard = extract_dashboard_metrics(nodes)
    # Fallback: dismiss blocking modal dialogs (e.g. "温馨提示" without close_btn) via BACK
    if not is_login and dashboard["remaining_gb"] is None and any((n.get("text") or "") == "温馨提示" for n in nodes):
        adb_shell(adb, serial, "input keyevent KEYCODE_BACK")
        time.sleep(1.5)
        nodes = fetch_layout_nodes(android_cli, serial)
        dashboard = extract_dashboard_metrics(nodes)
    print(
        json.dumps(
            {
                "ok": True,
                "serial": serial,
                "dismissed_popups": dismissed,
                "focus": focus,
                "login_required": is_login,
                "dashboard": dashboard,
                "key_elements": simplify_nodes(nodes)[:30],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_read_dashboard(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    nodes = fetch_layout_nodes(android_cli, serial)
    metrics = extract_dashboard_metrics(nodes)
    out: Dict[str, Any] = {"ok": metrics["remaining_gb"] is not None, "serial": serial, "dashboard": metrics}
    if args.save and metrics["remaining_gb"] is not None:
        ledger_script = Path(__file__).with_name("cmcc_ledger.py")
        cmd = [
            sys.executable,
            str(ledger_script),
            "--db",
            str(args.db),
            "record-traffic",
            "--account",
            args.account,
            "--remaining-gb",
            str(metrics["remaining_gb"]),
            "--raw-text",
            json.dumps(metrics["cards"], ensure_ascii=False),
        ]
        if metrics["balance_yuan"] is not None:
            cmd += ["--balance-yuan", str(metrics["balance_yuan"])]
        if metrics["ai_beans"] is not None:
            cmd += ["--ai-beans", str(metrics["ai_beans"])]
        res = subprocess.run(cmd, text=True, capture_output=True, check=False)
        try:
            out["ledger_result"] = json.loads(res.stdout)
        except Exception:
            out["ledger_raw"] = res.stdout or res.stderr
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_read_coupons(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    nodes = fetch_layout_nodes(android_cli, serial)
    coupons = extract_wallet_coupons(nodes)
    synced: List[Dict[str, Any]] = []
    if args.sync and coupons:
        ledger_script = Path(__file__).with_name("cmcc_ledger.py")
        for c in coupons:
            cmd = [
                sys.executable,
                str(ledger_script),
                "--db",
                str(args.db),
                "upsert-coupon",
                "--account",
                args.account,
                "--source",
                "wallet_sync",
                "--name",
                c["name"],
                "--expires",
                c["expires_at"],
                "--notes",
                c["notes"],
            ]
            res = subprocess.run(cmd, text=True, capture_output=True, check=False)
            if res.returncode == 0:
                try:
                    synced.append(json.loads(res.stdout).get("coupon", c))
                except Exception:
                    synced.append(c)
    print(json.dumps({"ok": True, "serial": serial, "count": len(coupons), "coupons": coupons, "synced_count": len(synced)}, ensure_ascii=False, indent=2))


def cmd_layout(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    nodes = fetch_layout_nodes(android_cli, serial)
    simplified = simplify_nodes(nodes, args.filter)
    print(json.dumps({"ok": bool(nodes), "serial": serial, "count": len(simplified), "elements": simplified[: args.limit]}, ensure_ascii=False, indent=2))


def cmd_find_tap(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    nodes = fetch_layout_nodes(android_cli, serial)
    match = None
    for n in nodes:
        txt = n.get("text") or ""
        desc = n.get("content-desc") or ""
        rid = n.get("resource-id") or ""
        if args.exact:
            if txt == args.text or desc == args.text or rid.endswith("/" + args.text):
                match = n
                break
        else:
            if args.text in txt or args.text in desc or args.text in rid:
                match = n
                break
    xy = parse_center(match) if match else None
    if not xy:
        print(json.dumps({"ok": False, "serial": serial, "error": f"Element matching '{args.text}' not found"}, ensure_ascii=False))
        sys.exit(1)
    adb_shell(adb, serial, f"input tap {xy[0]} {xy[1]}")
    if args.wait > 0:
        time.sleep(args.wait)
    print(json.dumps({"ok": True, "serial": serial, "tapped": xy, "matched_text": match.get("text") or match.get("content-desc") or match.get("resource-id")}, ensure_ascii=False))


def cmd_tap(args: argparse.Namespace) -> None:
    adb = find_adb()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    adb_shell(adb, serial, f"input tap {args.x} {args.y}")
    if args.wait > 0:
        time.sleep(args.wait)
    print(json.dumps({"ok": True, "serial": serial, "tapped": [args.x, args.y]}, ensure_ascii=False))


def cmd_input_text(args: argparse.Namespace) -> None:
    adb = find_adb()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    # Ensure screen is awake in case it dimmed/slept while waiting for remote OTP
    adb_shell(adb, serial, "input keyevent KEYCODE_WAKEUP")
    time.sleep(0.3)
    if args.tap_x is not None and args.tap_y is not None:
        adb_shell(adb, serial, f"input tap {args.tap_x} {args.tap_y}")
        time.sleep(0.8)
    if args.clear:
        adb_shell(adb, serial, "input keyevent KEYCODE_MOVE_END && " + " && ".join(["input keyevent KEYCODE_DEL"] * 8))
        time.sleep(0.2)
    safe_txt = shlex.quote(args.text)
    adb_shell(adb, serial, f"input text {safe_txt}")
    if args.enter:
        time.sleep(0.3)
        adb_shell(adb, serial, "input keyevent KEYCODE_ENTER")
    if args.wait > 0:
        time.sleep(args.wait)
    masked = "***" if args.text.isdigit() and 4 <= len(args.text) <= 8 else args.text
    print(json.dumps({"ok": True, "serial": serial, "action": "input-text", "length": len(args.text), "preview": masked}, ensure_ascii=False))


def cmd_scroll(args: argparse.Namespace) -> None:
    adb = find_adb()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    if args.direction == "down":
        adb_shell(adb, serial, "input swipe 540 1650 540 650 500")
    else:
        adb_shell(adb, serial, "input swipe 540 650 540 1650 500")
    if args.wait > 0:
        time.sleep(args.wait)
    print(json.dumps({"ok": True, "serial": serial, "scrolled": args.direction}, ensure_ascii=False))


def cmd_back(args: argparse.Namespace) -> None:
    adb = find_adb()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    adb_shell(adb, serial, "input keyevent KEYCODE_BACK")
    if args.wait > 0:
        time.sleep(args.wait)
    print(json.dumps({"ok": True, "serial": serial, "action": "back"}, ensure_ascii=False))


def cmd_screenshot(args: argparse.Namespace) -> None:
    adb = find_adb()
    android_cli = find_android_cli()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    out_path = Path(args.output).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if android_cli:
        cmd = [android_cli, "screen", "capture", "--device", serial, "--output", str(out_path)]
        if args.annotate:
            cmd.append("--annotate")
        res = subprocess.run(cmd, text=True, capture_output=True, check=False)
        if res.returncode == 0 and out_path.exists():
            print(json.dumps({"ok": True, "serial": serial, "output": str(out_path), "annotated": bool(args.annotate)}, ensure_ascii=False))
            return
    raw = subprocess.check_output([adb, "-s", serial, "exec-out", "screencap", "-p"])
    out_path.write_bytes(raw)
    print(json.dumps({"ok": True, "serial": serial, "output": str(out_path), "annotated": False, "fallback": "adb_screencap"}, ensure_ascii=False))


def get_power_state(adb: str, serial: str) -> Dict[str, Any]:
    out = adb_shell(adb, serial, "dumpsys power")
    wakefulness = ""
    display_state = ""
    stay_on: Optional[bool] = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("mWakefulness="):
            wakefulness = s.split("=", 1)[1].strip()
        elif s.startswith("Display Power: state="):
            display_state = s.split("state=", 1)[1].strip()
        elif s.startswith("mStayOn="):
            stay_on = s.split("=", 1)[1].strip().lower() == "true"
    screen_off = (display_state.upper() == "OFF") or (
        wakefulness.lower() in ("asleep", "dozing") and display_state.upper() != "ON"
    )
    return {
        "wakefulness": wakefulness,
        "display_state": display_state,
        "stay_on": stay_on,
        "screen_off": screen_off,
    }


def cmd_sleep(args: argparse.Namespace) -> None:
    adb = find_adb()
    serial = resolve_serial(adb, args.device, Path(args.db), args.account)
    # Stop China Mobile app to save battery and prevent wakelocks, then sleep screen.
    adb_shell(adb, serial, f"am force-stop {CMCC_PKG}")
    adb_shell(adb, serial, "input keyevent KEYCODE_SLEEP")
    time.sleep(0.8)
    state = get_power_state(adb, serial)
    fallback_used = False
    if not state["screen_off"]:
        # Only fall back to KEYCODE_POWER when confirmed still awake/on,
        # so we never accidentally wake an already-sleeping screen.
        adb_shell(adb, serial, "input keyevent KEYCODE_POWER")
        fallback_used = True
        time.sleep(0.8)
        state = get_power_state(adb, serial)
    print(
        json.dumps(
            {
                "ok": bool(state["screen_off"]),
                "serial": serial,
                "action": "sleep",
                "screen_off": bool(state["screen_off"]),
                "wakefulness": state["wakefulness"],
                "display_state": state["display_state"],
                "stay_on_while_plugged_in": state["stay_on"],
                "power_key_fallback": fallback_used,
            },
            ensure_ascii=False,
        )
    )
    if not state["screen_off"]:
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="SQLite ledger path for default device lookup")
    common.add_argument("--account", default=argparse.SUPPRESS, help="Account label in SQLite ledger")
    common.add_argument("--device", default=argparse.SUPPRESS, help="Explicit ADB device serial override")

    p = argparse.ArgumentParser(description="Portable Android device helper for China Mobile benefits", parents=[common])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("resolve-device", parents=[common], help="Detect adb, android CLI, and active device serial")
    sp.set_defaults(func=cmd_resolve)

    sp = sub.add_parser("wake-launch", parents=[common], help="Wake phone, cold-launch China Mobile, dismiss popups, read home dashboard")
    sp.add_argument("--wait", type=float, default=5.0)
    sp.set_defaults(func=cmd_wake_launch)

    sp = sub.add_parser("read-dashboard", parents=[common], help="Read general remaining data (GB), balance, and AI beans from home screen")
    sp.add_argument("--save", action="store_true", help="Also record traffic snapshot into local SQLite ledger")
    sp.set_defaults(func=cmd_read_dashboard)

    sp = sub.add_parser("read-coupons", parents=[common], help="Parse visible data coupons from 我的卡券 page")
    sp.add_argument("--sync", action="store_true", help="Also upsert parsed data coupons into local SQLite ledger")
    sp.set_defaults(func=cmd_read_coupons)

    sp = sub.add_parser("layout", parents=[common], help="Dump simplified UI elements")
    sp.add_argument("--filter", default="")
    sp.add_argument("--limit", type=int, default=60)
    sp.set_defaults(func=cmd_layout)

    sp = sub.add_parser("find-tap", parents=[common], help="Find element by text/desc/id and tap center")
    sp.add_argument("--text", required=True)
    sp.add_argument("--exact", action="store_true")
    sp.add_argument("--wait", type=float, default=3.0)
    sp.set_defaults(func=cmd_find_tap)

    sp = sub.add_parser("tap", parents=[common], help="Tap exact x y coordinates")
    sp.add_argument("x", type=int)
    sp.add_argument("y", type=int)
    sp.add_argument("--wait", type=float, default=1.0)
    sp.set_defaults(func=cmd_tap)

    sp = sub.add_parser("input-text", parents=[common], help="Type text or OTP verification code into focused field")
    sp.add_argument("--text", required=True, help="Text or OTP digits to input")
    sp.add_argument("--tap-x", type=int, default=None, help="Optional X coordinate to tap before typing")
    sp.add_argument("--tap-y", type=int, default=None, help="Optional Y coordinate to tap before typing")
    sp.add_argument("--clear", action="store_true", help="Clear existing characters before typing")
    sp.add_argument("--enter", action="store_true", help="Press ENTER after typing")
    sp.add_argument("--wait", type=float, default=0.8)
    sp.set_defaults(func=cmd_input_text)

    sp = sub.add_parser("scroll", parents=[common], help="Scroll screen down or up")
    sp.add_argument("direction", choices=["down", "up"])
    sp.add_argument("--wait", type=float, default=1.0)
    sp.set_defaults(func=cmd_scroll)

    sp = sub.add_parser("back", parents=[common], help="Press Android BACK key")
    sp.add_argument("--wait", type=float, default=1.5)
    sp.set_defaults(func=cmd_back)

    sp = sub.add_parser("screenshot", parents=[common], help="Capture screen PNG (optionally annotated)")
    sp.add_argument("--output", required=True)
    sp.add_argument("--annotate", action="store_true")
    sp.set_defaults(func=cmd_screenshot)

    sp = sub.add_parser("sleep", parents=[common], help="Turn off screen (KEYCODE_SLEEP) to protect OLED")
    sp.set_defaults(func=cmd_sleep)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "db"):
        args.db = str(DEFAULT_DB_PATH)
    if not hasattr(args, "account"):
        args.account = "default"
    if not hasattr(args, "device"):
        args.device = None
    try:
        args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
