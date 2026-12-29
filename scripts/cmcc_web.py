#!/usr/bin/env python3
"""
Mobile-first authenticated Web console & SMS OTP bridge for cmcc-benefits.

Zero external dependencies (Python 3 stdlib only). Designed to sit safely behind
FRP / Cloudflare Tunnel / Tailscale / Nginx reverse proxies:
  - Token-protected login with HttpOnly signed session cookies (30-day persistence)
  - Live SMS verification code submission (with mobile `one-time-code` autofill)
  - Traffic snapshot forecast, smart monthly/daily coupon planner, history & backup export
"""

import argparse
import datetime as dt
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import cmcc_ledger as ledger  # noqa: E402

DEFAULT_AUTH_PATH = Path(
    os.environ.get(
        "CMCC_WEB_AUTH",
        str(Path.home() / ".local" / "share" / "cmcc-benefits" / "web_auth.json"),
    )
)


def load_or_create_auth(auth_path: Path, explicit_token: str = "") -> Dict[str, str]:
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, str] = {}
    if auth_path.exists():
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    changed = False
    if explicit_token:
        if data.get("token") != explicit_token:
            data["token"] = explicit_token
            changed = True
    elif not data.get("token"):
        data["token"] = "cmcc-" + secrets.token_urlsafe(18)
        changed = True

    if not data.get("cookie_secret"):
        data["cookie_secret"] = secrets.token_hex(32)
        changed = True

    if changed or not auth_path.exists():
        auth_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(auth_path, 0o600)
        except OSError:
            pass
    return data


def _hash_password(password: str, salt_hex: str = "", kdf: str = "") -> tuple[str, str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    algo = kdf or ("scrypt" if hasattr(hashlib, "scrypt") else "pbkdf2_sha256")
    if algo == "scrypt" and hasattr(hashlib, "scrypt"):
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    else:
        algo = "pbkdf2_sha256"
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 260000, dklen=32)
    return salt.hex(), dk.hex(), algo


def verify_user_password(auth: Dict[str, Any], email: str, password: str) -> bool:
    stored_email = str(auth.get("email") or "").strip().lower()
    salt_hex = str(auth.get("salt") or "").strip()
    pw_hash = str(auth.get("password_hash") or "").strip()
    if not (stored_email and salt_hex and pw_hash and password):
        return False
    if email.strip().lower() != stored_email:
        return False
    _, candidate, _ = _hash_password(password, salt_hex, str(auth.get("kdf") or "scrypt"))
    return hmac.compare_digest(candidate, pw_hash)


def sign_session(token: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"cmcc-session:{token}".encode("utf-8"), hashlib.sha256).hexdigest()
    return mac


LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>中国移动助手 · 登录</title>
<style>
  :root { --bg:#000000; --card:rgba(28,28,32,0.72); --border:rgba(255,255,255,0.1); --text:#f5f5f7; --muted:rgba(245,245,247,0.62); --accent:#0a84ff; --danger:#ff453a; }
  * { box-sizing:border-box; -webkit-font-smoothing:antialiased; }
  body { margin:0; min-height:100dvh; display:flex; align-items:center; justify-content:center; padding:20px;
    background:radial-gradient(circle at 20% 0%,rgba(10,132,255,0.22) 0%,var(--bg) 55%); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","SF Pro Text","PingFang SC",sans-serif; }
  .card { width:100%; max-width:390px; background:var(--card); backdrop-filter:blur(40px) saturate(180%); -webkit-backdrop-filter:blur(40px) saturate(180%);
    border:1px solid var(--border); border-radius:28px; padding:34px 28px 28px; box-shadow:inset 0 1px 0 rgba(255,255,255,0.16),0 30px 70px rgba(0,0,0,.65); }
  h1 { margin:0 0 8px; font-size:22px; font-weight:600; letter-spacing:-0.025em; text-align:center; }
  p { margin:0 0 22px; color:var(--muted); font-size:13.5px; line-height:1.5; text-align:center; }
  .grp { background:rgba(255,255,255,0.05); border:1px solid rgba(255,255,255,0.1); border-radius:16px; overflow:hidden; }
  .grp:focus-within { border-color:rgba(10,132,255,0.7); box-shadow:0 0 0 3.5px rgba(10,132,255,0.18); }
  input { width:100%; height:48px; padding:0 15px; border:0; background:transparent; color:var(--text); font-size:15px; outline:none; font-family:inherit; }
  input + input { border-top:1px solid rgba(255,255,255,0.08); }
  input::placeholder { color:rgba(245,245,247,0.36); }
  button { width:100%; height:48px; margin-top:18px; border:0; border-radius:15px; background:#ffffff; color:#000000; font-size:15.5px; font-weight:600; cursor:pointer; }
  button:active { transform:scale(.985); }
  .err { margin-top:12px; color:var(--danger); font-size:13px; min-height:18px; text-align:center; }
</style>
</head>
<body>
  <div class="card">
    <h1>中国移动权益控制台</h1>
    <p>使用统一账号密码或访问令牌登录（30 天免密）</p>
    <form id="f">
      <div class="grp">
        <input id="email" type="email" placeholder="账号邮箱（用 Token 登录可留空）" autocomplete="username">
        <input id="pwd" type="password" placeholder="输入密码或 Access Token" autocomplete="current-password" required autofocus>
      </div>
      <button type="submit">继续</button>
      <div class="err" id="err"></div>
    </form>
  </div>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const err = document.getElementById('err');
  err.textContent = '';
  const email = document.getElementById('email').value.trim();
  const password = document.getElementById('pwd').value;
  const res = await fetch('/api/login', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({email, password, token: password.trim()})
  });
  if (res.ok) { location.href = '/'; } else { err.textContent = '账号密码或令牌不正确，请重试'; }
});
</script>
</body>
</html>
"""

APP_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>中国移动权益与验证码控制台</title>
<style>
  :root {
    --bg:#0b1120; --card:#111a2e; --card2:#16223a; --border:#1f2e4a;
    --text:#f8fafc; --muted:#94a3b8; --accent:#10b981; --cyan:#06b6d4;
    --warn:#f59e0b; --danger:#f43f5e;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; padding:16px 14px 48px; background:radial-gradient(circle at top,#162442 0%,var(--bg) 55%);
    color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif;
    min-height:100dvh;
  }
  .wrap { max-width:680px; margin:0 auto; display:flex; flex-direction:column; gap:14px; }
  header { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:4px 2px; }
  .brand { display:flex; align-items:center; gap:10px; }
  .dot { width:10px; height:10px; border-radius:999px; background:var(--accent); box-shadow:0 0 10px var(--accent); }
  .title { font-size:18px; font-weight:700; }
  .sub { font-size:12px; color:var(--muted); }
  .hdr-btns { display:flex; gap:8px; }
  .btn-sm {
    padding:7px 11px; border-radius:10px; border:1px solid var(--border); background:var(--card);
    color:var(--text); font-size:12px; cursor:pointer; text-decoration:none;
  }
  .card {
    background:var(--card); border:1px solid var(--border); border-radius:18px; padding:16px;
    box-shadow:0 10px 30px rgba(0,0,0,.28);
  }
  .card h2 { margin:0 0 12px; font-size:15px; display:flex; align-items:center; justify-content:space-between; }
  .sms-active {
    border:1.5px solid var(--accent); background:linear-gradient(160deg,rgba(16,185,129,.16),rgba(6,182,212,.08) 60%,var(--card));
    animation:pulse 2.4s infinite;
  }
  @keyframes pulse { 0%,100% { box-shadow:0 0 0 0 rgba(16,185,129,.25); } 50% { box-shadow:0 0 0 8px rgba(16,185,129,.0); } }
  .sms-purpose { font-size:17px; font-weight:700; margin-bottom:4px; }
  .sms-meta { font-size:13px; color:var(--muted); margin-bottom:14px; display:flex; justify-content:space-between; gap:8px; flex-wrap:wrap; }
  .otp-row { display:flex; gap:10px; }
  .otp-input {
    flex:1; min-width:0; padding:14px 16px; border-radius:14px; border:1.5px solid #334155;
    background:#091020; color:#fff; font-size:24px; font-weight:700; letter-spacing:6px; text-align:center; outline:none;
  }
  .otp-input:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(16,185,129,.25); }
  .btn-primary {
    padding:14px 18px; border:0; border-radius:14px; background:linear-gradient(135deg,#10b981,#06b6d4);
    color:#042f2e; font-size:15px; font-weight:800; cursor:pointer; white-space:nowrap;
  }
  .btn-ghost {
    padding:8px 12px; border-radius:10px; border:1px solid #334155; background:transparent; color:var(--muted); font-size:12px; cursor:pointer;
  }
  .idle-pill { display:flex; align-items:center; justify-content:space-between; gap:10px; color:var(--muted); font-size:13px; }
  .kpis { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:12px; }
  .kpi { background:var(--card2); border:1px solid var(--border); border-radius:14px; padding:12px; }
  .kpi .lbl { font-size:11px; color:var(--muted); }
  .kpi .val { font-size:20px; font-weight:800; margin-top:4px; }
  .kpi .unit { font-size:12px; font-weight:500; color:var(--muted); margin-left:2px; }
  .forecast-box { padding:11px 13px; border-radius:12px; font-size:13px; line-height:1.5; background:rgba(16,185,129,.1); border:1px solid rgba(16,185,129,.28); }
  .forecast-warn { background:rgba(244,63,94,.12); border-color:rgba(244,63,94,.38); color:#fecdd3; }
  .list { display:flex; flex-direction:column; gap:10px; }
  .item {
    background:var(--card2); border:1px solid var(--border); border-radius:14px; padding:12px 13px;
    display:flex; flex-direction:column; gap:6px;
  }
  .item-top { display:flex; align-items:center; justify-content:space-between; gap:8px; }
  .item-name { font-size:14px; font-weight:700; }
  .badge { font-size:11px; font-weight:700; padding:3px 8px; border-radius:999px; white-space:nowrap; }
  .b-high { background:rgba(244,63,94,.2); color:#fda4af; }
  .b-med { background:rgba(16,185,129,.2); color:#6ee7b7; }
  .b-low { background:rgba(148,163,184,.18); color:#cbd5e1; }
  .b-cyan { background:rgba(6,182,212,.2); color:#67e8f9; }
  .item-desc { font-size:12px; color:var(--muted); line-height:1.45; }
  .item-foot { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-top:2px; font-size:12px; color:var(--muted); }
  .bars { display:flex; align-items:flex-end; gap:6px; height:64px; margin-top:12px; padding-top:8px; }
  .bar-col { flex:1; display:flex; flex-direction:column; align-items:center; gap:4px; min-width:0; }
  .bar { width:100%; max-width:28px; border-radius:6px 6px 2px 2px; background:linear-gradient(180deg,#06b6d4,#10b981); min-height:4px; }
  .bar-lbl { font-size:10px; color:var(--muted); }
  .toast {
    position:fixed; left:50%; bottom:24px; transform:translateX(-50%); background:#0f172a; border:1px solid var(--accent);
    color:#fff; padding:10px 18px; border-radius:999px; font-size:13px; box-shadow:0 10px 30px rgba(0,0,0,.5);
    opacity:0; pointer-events:none; transition:opacity .2s;
  }
  .toast.show { opacity:1; }
  .muted { color:var(--muted); font-size:13px; }
  .row-form { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px; }
  .row-form input, .row-form select {
    padding:10px 12px; border-radius:10px; border:1px solid #334155; background:#091020; color:#fff; font-size:13px; width:100%;
  }
  details summary { cursor:pointer; font-size:13px; color:var(--cyan); margin-top:10px; user-select:none; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="dot"></div>
      <div>
        <div class="title">中国移动权益控制台</div>
        <div class="sub" id="acct-sub">加载中...</div>
      </div>
    </div>
    <div class="hdr-btns">
      <a class="btn-sm" href="/api/export">导出备份</a>
      <button class="btn-sm" onclick="logout()">退出</button>
    </div>
  </header>

  <section class="card" id="sms-card">
    <div class="idle-pill"><span>正在检查待填验证码…</span></div>
  </section>

  <section class="card">
    <h2><span>📊 流量观测与月底预估</span><span class="sub" id="snap-date"></span></h2>
    <div class="kpis">
      <div class="kpi"><div class="lbl">通用流量剩余</div><div class="val" id="k-gb">--<span class="unit">GB</span></div></div>
      <div class="kpi"><div class="lbl">话费余额</div><div class="val" id="k-bal">--<span class="unit">元</span></div></div>
      <div class="kpi"><div class="lbl">本月还剩</div><div class="val" id="k-days">--<span class="unit">天</span></div></div>
    </div>
    <div class="forecast-box" id="forecast-box">加载中…</div>
    <div class="bars" id="traffic-bars"></div>
  </section>

  <section class="card">
    <h2><span>🎟️ 智能用券计划（月包即用 · 日包错峰）</span><span class="sub" id="coupon-summary"></span></h2>
    <div id="daily-policy-bar" class="forecast-box" style="margin-bottom:10px;display:none;"></div>
    <div class="list" id="redeem-list"></div>
    <div class="list" id="hold-list" style="margin-top:10px;"></div>
    <details>
      <summary>+ 手动补录一张流量券</summary>
      <form id="add-coupon-form" class="row-form">
        <input id="c-name" placeholder="名称 (如 500MB日包 / 2GB月包)" required>
        <input id="c-exp" type="date" required>
        <select id="c-type">
          <option value="auto">自动识别月包/日包</option>
          <option value="monthly_pool">月包 (进流量池，越早用越好)</option>
          <option value="daily_pack">日包 (仅使用当天有效)</option>
          <option value="short_pack">短期包 (3日/7日)</option>
        </select>
        <button class="btn-primary" type="submit" style="padding:10px;">保存到账本</button>
      </form>
    </details>
  </section>

  <section class="card">
    <h2><span>🗓️ 本月权益 & 近期执行</span><span class="badge b-cyan" id="wl-badge">网龄 2GB: --</span></h2>
    <div class="list" id="history-list"></div>
  </section>

  <section class="card">
    <h2><span>🔐 最近验证码记录</span><span class="sub">每 3 秒自动刷新</span></h2>
    <div class="list" id="sms-history"></div>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
let currentAccount = 'default';
let lastPendingId = null;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), 2600);
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = '/login'; throw new Error('unauthorized'); }
  return res.json();
}

function fmtRemain(expiresIso) {
  const diff = Math.max(0, Math.floor((new Date(expiresIso).getTime() - Date.now()) / 1000));
  const m = String(Math.floor(diff / 60)).padStart(2, '0');
  const s = String(diff % 60).padStart(2, '0');
  return `${m}:${s}`;
}

function renderSmsSection(smsList) {
  const card = document.getElementById('sms-card');
  const pending = smsList.find(r => r.status === 'pending');
  const submitted = !pending ? smsList.find(r => r.status === 'submitted') : null;

  if (pending) {
    card.className = 'card sms-active';
    // Avoid resetting input while user is typing for the same pending request
    if (lastPendingId !== pending.id) {
      lastPendingId = pending.id;
      card.innerHTML = `
        <div class="sms-purpose">📩 等待输入短信验证码 · #${pending.id}</div>
        <div class="sms-meta">
          <span>用途：<b>${esc(pending.purpose)}</b> (${esc(pending.phone_masked || '当前账号')})</span>
          <span id="sms-cd">剩余 ${fmtRemain(pending.expires_at)}</span>
        </div>
        <form id="otp-form" class="otp-row">
          <input id="otp-val" class="otp-input" type="text" inputmode="numeric" autocomplete="one-time-code"
            maxlength="8" placeholder="6位验证码" required autofocus>
          <button class="btn-primary" type="submit">提交</button>
        </form>
        <div style="margin-top:10px;display:flex;justify-content:space-between;align-items:center;">
          <span class="sub">提交后手机端将自动填入并确认</span>
          <button class="btn-ghost" type="button" onclick="cancelSms(${pending.id})">取消本次</button>
        </div>`;
      document.getElementById('otp-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const code = document.getElementById('otp-val').value.trim();
        if (!code) return;
        const r = await api('/api/sms/submit', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({request_id: pending.id, code})
        });
        if (r.ok) { toast('验证码已提交，手机端正在自动核销！'); lastPendingId = null; refresh(); }
        else { toast(r.error || '提交失败'); }
      });
    } else {
      const cd = document.getElementById('sms-cd');
      if (cd) cd.textContent = `剩余 ${fmtRemain(pending.expires_at)}`;
    }
  } else if (submitted) {
    lastPendingId = null;
    card.className = 'card sms-active';
    card.innerHTML = `
      <div class="sms-purpose">⏳ 验证码已提交 (#${submitted.id})</div>
      <div class="sub">用途：${esc(submitted.purpose)} — 正在自动填写到手机端并确认，请稍候…</div>`;
  } else {
    lastPendingId = null;
    card.className = 'card';
    card.innerHTML = `
      <div class="idle-pill">
        <span>✅ 当前暂无待填验证码，新请求到达时会自动置顶弹出</span>
        <button class="btn-ghost" onclick="refresh()">刷新</button>
      </div>`;
  }

  const hist = document.getElementById('sms-history');
  if (!smsList.length) {
    hist.innerHTML = '<div class="muted">暂无验证码交互记录</div>';
  } else {
    const labelMap = {pending:'待输入', submitted:'已提交', consumed:'已完成', failed:'失败', cancelled:'已取消', expired:'已过期'};
    hist.innerHTML = smsList.slice(0, 8).map(r => `
      <div class="item">
        <div class="item-top">
          <span class="item-name">#${r.id} ${esc(r.purpose)}</span>
          <span class="badge ${r.status==='consumed'?'b-med':r.status==='pending'?'b-cyan':'b-low'}">${labelMap[r.status]||r.status}</span>
        </div>
        <div class="item-foot"><span>${esc(r.phone_masked||'')} · ${esc(r.created_at.slice(0,16).replace('T',' '))}</span><span>${esc(r.result_note||'')}</span></div>
      </div>`).join('');
  }
}

async function cancelSms(id) {
  await api('/api/sms/cancel', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({request_id:id})});
  toast('已取消验证码请求');
  lastPendingId = null;
  refresh();
}

async function markRedeemed(id) {
  if (!confirm('确认将此流量券标记为已核销？')) return;
  const r = await api('/api/coupons/redeem', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({coupon_id:id})});
  if (r.ok) { toast('已标记为核销'); refresh(); }
}

async function updateDailyCap(val) {
  const cap = parseFloat(val);
  if (Number.isNaN(cap) || cap < 0) return;
  const mode = cap <= 0 ? 'auto' : 'fixed';
  const r = await api('/api/settings/daily-cap', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({account: currentAccount, daily_pack_mode: mode, daily_cap_gb: cap})
  });
  if (r.ok) {
    toast(mode === 'auto' ? '已切换为动态自适应日包配额' : `已设为固定日包上限 ${cap.toFixed(1)} GB/天`);
    refresh();
  } else { toast(r.error || '更新失败'); }
}

async function logout() {
  await fetch('/api/logout', {method:'POST'});
  location.href = '/login';
}

document.getElementById('add-coupon-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = {
    account: currentAccount,
    name: document.getElementById('c-name').value.trim(),
    expires: document.getElementById('c-exp').value,
    coupon_type: document.getElementById('c-type').value,
  };
  const r = await api('/api/coupons/add', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if (r.ok) { toast('已录入新流量券'); e.target.reset(); refresh(); }
  else { toast(r.error || '录入失败'); }
});

async function refresh() {
  try {
    const data = await api(`/api/dashboard?account=${encodeURIComponent(currentAccount)}`);
    const acct = data.status.account || {};
    document.getElementById('acct-sub').textContent = `${acct.phone_masked || currentAccount} · ${data.status.date}`;

    renderSmsSection(data.sms_requests || []);

    const f = data.plan.traffic_forecast;
    document.getElementById('snap-date').textContent = f.latest_snap_date ? `快照 ${f.latest_snap_date}` : '暂无快照';
    document.getElementById('k-gb').innerHTML = `${f.remaining_gb !== null ? f.remaining_gb.toFixed(2) : '--'}<span class="unit">GB</span>`;
    document.getElementById('k-bal').innerHTML = `${f.balance_yuan !== null ? f.balance_yuan.toFixed(2) : '--'}<span class="unit">元</span>`;
    document.getElementById('k-days').innerHTML = `${f.days_left_in_month}<span class="unit">天</span>`;
    const fbox = document.getElementById('forecast-box');
    fbox.textContent = f.summary;
    fbox.className = f.can_last_month === false ? 'forecast-box forecast-warn' : 'forecast-box';

    const snaps = (data.history.traffic_snapshots || []).slice(0, 10).reverse();
    const barsEl = document.getElementById('traffic-bars');
    if (snaps.length) {
      const maxGb = Math.max(...snaps.map(s => s.remaining_gb), 1);
      barsEl.innerHTML = snaps.map(s => {
        const h = Math.max(8, Math.round((s.remaining_gb / maxGb) * 44));
        return `<div class="bar-col"><div class="bar" style="height:${h}px" title="${s.snap_date}: ${s.remaining_gb} GB"></div><div class="bar-lbl">${s.snap_date.slice(5)}</div></div>`;
      }).join('');
    } else {
      barsEl.innerHTML = '';
    }

    const redeem = data.plan.batch_redeem_now || [];
    const hold = data.plan.hold_list || [];
    const policy = data.plan.daily_pack_policy || {mode: 'dynamic', daily_cap_gb: 1.0, redeemed_today_gb: 0};
    const isDynamic = (policy.mode || 'dynamic') === 'dynamic';
    const sched = data.plan.daily_pack_schedule || [];
    document.getElementById('coupon-summary').textContent = `今日核销 ${redeem.length} · 排期/暂存 ${hold.length}`;

    const policyBar = document.getElementById('daily-policy-bar');
    policyBar.style.display = 'block';
    const schedHtml = sched.length
      ? '<div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;">' + sched.map(s => {
          const names = s.coupons.map(c => `#${c.id} ${esc(c.coupon_name)}`).join(' + ');
          const isToday = s.day_offset === 0;
          const tgt = s.target_gb ? ` / 目标${Number(s.target_gb).toFixed(2)}GB` : '';
          return `<span class="badge ${isToday?'b-med':'b-low'}" title="${names}${tgt}">${s.date.slice(5)}${isToday?'(今日)':''} · ${s.total_gb.toFixed(2)}GB</span>`;
        }).join('') + '</div>'
      : '<div class="sub" style="margin-top:4px;">当前无待排期的日包券</div>';
    const fixedChoices = [1.0, 1.5, 2.0, 3.0];
    const capOpts = [
      `<option value="0" ${isDynamic ? 'selected' : ''}>⚡ 动态自适应（推荐）</option>`,
      ...fixedChoices.map(v => `<option value="${v}" ${!isDynamic && Math.abs((policy.fixed_cap_gb || policy.daily_cap_gb) - v) < 0.05 ? 'selected' : ''}>固定 ${v.toFixed(1)} GB/天</option>`)
    ].join('');
    const modeHeadline = isDynamic
      ? `⚡ 今日动态日包目标：<b>${Number(policy.daily_cap_gb || 0).toFixed(2)} GB/天</b>（今日已核销 ${Number(policy.redeemed_today_gb || 0).toFixed(2)} GB）`
      : `📅 固定日包上限：<b>${Number(policy.daily_cap_gb || 0).toFixed(2)} GB/天</b>（今日已核销 ${Number(policy.redeemed_today_gb || 0).toFixed(2)} GB）`;
    const reasonHtml = policy.pressure_reason
      ? `<div class="sub" style="margin-top:5px;">${esc(policy.pressure_reason)}</div>`
      : '';
    policyBar.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <span>${modeHeadline}</span>
        <select onchange="updateDailyCap(this.value)" style="padding:4px 8px;border-radius:8px;border:1px solid #334155;background:#091020;color:#fff;font-size:12px;">
          ${capOpts}
        </select>
      </div>
      ${reasonHtml}
      ${schedHtml}`;

    const typeLbl = {monthly_pool:'月包/流量池', free_bill:'免费话费兑换券', daily_pack:'日包(当天有效)', short_pack:'短期包'};
    const actionBadge = (c) => {
      if (c.action === 'URGENT_USE_NOW' || c.action === 'URGENT_USE_TODAY') return '<span class="badge b-high">紧急核销</span>';
      if (c.action === 'USE_NOW') return '<span class="badge b-med">月包即用</span>';
      if (c.action === 'PACED_USE_TODAY') return '<span class="badge b-cyan">今日错峰用</span>';
      if (c.action === 'SCHEDULED_LATER') return `<span class="badge b-low">排期 ${esc((c.scheduled_date||'').slice(5))}</span>`;
      if (c.action === 'OVERFLOW_EXPIRING_TODAY') return '<span class="badge b-high">超上限临期</span>';
      return '<span class="badge b-low">暂存待用</span>';
    };
    document.getElementById('redeem-list').innerHTML = redeem.length ? redeem.map(c => `
      <div class="item">
        <div class="item-top">
          <span class="item-name">#${c.id} ${esc(c.coupon_name)}</span>
          ${actionBadge(c)}
        </div>
        <div class="item-desc">${esc(c.reason)}</div>
        <div class="item-foot">
          <span>${typeLbl[c.coupon_type]||c.coupon_type} · 有效期至 ${esc(c.expires_at||'未知')}</span>
          <button class="btn-ghost" onclick="markRedeemed(${c.id})">标记已核销</button>
        </div>
      </div>`).join('') : '<div class="muted">暂无建议今日核销的流量券</div>';

    document.getElementById('hold-list').innerHTML = hold.map(c => `
      <div class="item">
        <div class="item-top">
          <span class="item-name">#${c.id} ${esc(c.coupon_name)}</span>
          ${actionBadge(c)}
        </div>
        <div class="item-desc">${esc(c.reason)}</div>
        <div class="item-foot">
          <span>${typeLbl[c.coupon_type]||c.coupon_type} · 有效期至 ${esc(c.expires_at||'未知')}</span>
          <button class="btn-ghost" onclick="markRedeemed(${c.id})">标记已核销</button>
        </div>
      </div>`).join('');

    const wl = data.status.wangling_2gb_this_month;
    const wlBadge = document.getElementById('wl-badge');
    if (wl && wl.status === 'claimed') {
      wlBadge.textContent = `网龄 2GB (${data.status.year_month})：已领`;
      wlBadge.className = 'badge b-med';
    } else if (wl && wl.status === 'available_needs_sms') {
      wlBadge.textContent = `网龄 2GB：待收码领取`;
      wlBadge.className = 'badge b-high';
    } else {
      wlBadge.textContent = `网龄 2GB：待检测`;
      wlBadge.className = 'badge b-low';
    }

    const runs = data.history.daily_runs || [];
    const tMap = {checkin:'每日签到', lucky_wheel:'幸运转转转', wangling_2gb:'网龄2GB'};
    document.getElementById('history-list').innerHTML = runs.length ? runs.slice(0, 8).map(r => `
      <div class="item">
        <div class="item-top">
          <span class="item-name">${esc(r.run_date)} · ${tMap[r.task_type]||r.task_type}</span>
          <span class="badge ${r.status==='done'||r.status==='already_done'?'b-med':'b-low'}">${esc(r.status)}</span>
        </div>
        <div class="item-desc">${esc(r.reward_summary || '已完成')}</div>
      </div>`).join('') : '<div class="muted">暂无执行记录</div>';
  } catch (e) {
    console.error(e);
  }
}

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class CmccWebHandler(BaseHTTPRequestHandler):
    server_version = "CmccBenefitsWeb/1.0"

    @property
    def cfg(self) -> Dict[str, Any]:
        return self.server.app_cfg  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[{ts}] {self.address_string()} {fmt % args}\n")

    def _send_headers(self, status: int, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_json(self, status: int, obj: Any, extra: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_headers(status, "application/json; charset=utf-8", extra)
        self.wfile.write(body)

    def _send_html(self, status: int, html: str, extra: Optional[Dict[str, str]] = None) -> None:
        body = html.encode("utf-8")
        self._send_headers(status, "text/html; charset=utf-8", extra)
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 1024 * 256:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _is_authenticated(self) -> bool:
        expected_token = self.cfg["auth"]["token"]
        expected_cookie = sign_session(expected_token, self.cfg["auth"]["cookie_secret"])

        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer ") and hmac.compare_digest(auth_hdr[7:].strip(), expected_token):
            return True

        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            c = http.cookies.SimpleCookie()
            try:
                c.load(cookie_hdr)
                if "cmcc_session" in c and hmac.compare_digest(c["cmcc_session"].value, expected_cookie):
                    return True
            except Exception:
                pass
        return False

    def _session_cookie_header(self, clear: bool = False) -> str:
        if clear:
            return "cmcc_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        val = sign_session(self.cfg["auth"]["token"], self.cfg["auth"]["cookie_secret"])
        return f"cmcc_session={val}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # Allow one-tap bookmark login via ?token=... then strip token via 302 redirect
        if "token" in qs and path in ("/", "/login"):
            candidate = qs["token"][0].strip()
            if hmac.compare_digest(candidate, self.cfg["auth"]["token"]):
                self._send_headers(
                    HTTPStatus.FOUND,
                    "text/plain; charset=utf-8",
                    {"Location": "/", "Set-Cookie": self._session_cookie_header()},
                )
                return

        if path == "/healthz":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "cmcc-benefits-web"})
            return

        if path == "/login":
            self._send_html(HTTPStatus.OK, LOGIN_HTML)
            return

        if not self._is_authenticated():
            if path.startswith("/api/"):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
            else:
                self._send_headers(HTTPStatus.FOUND, "text/plain; charset=utf-8", {"Location": "/login"})
            return

        if path == "/":
            self._send_html(HTTPStatus.OK, APP_HTML)
            return

        if path == "/api/dashboard":
            account = (qs.get("account", ["default"])[0] or "default").strip()
            db_path = Path(self.cfg["db"])
            conn = ledger.connect_db(db_path)
            ledger.expire_stale_sms_requests(conn)
            conn.commit()

            ref_date = dt.date.today()
            run_date = ref_date.isoformat()
            ym = run_date[:7]

            acct = conn.execute("SELECT * FROM accounts WHERE account_label = ?", (account,)).fetchone()
            perk = conn.execute(
                "SELECT * FROM monthly_perks WHERE year_month = ? AND account_label = ? AND perk_key = 'wangling_2gb'",
                (ym, account),
            ).fetchone()
            plan = ledger.evaluate_coupons(conn, account, ref_date)
            daily_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT run_date, task_type, status, reward_summary, monthly_count, updated_at FROM daily_runs WHERE account_label = ? ORDER BY run_date DESC, id DESC LIMIT 15",
                    (account,),
                ).fetchall()
            ]
            traffic_snaps = [
                dict(r)
                for r in conn.execute(
                    "SELECT snap_date, remaining_gb, delta_used_gb, balance_yuan, ai_beans FROM traffic_snapshots WHERE account_label = ? ORDER BY snap_date DESC LIMIT 14",
                    (account,),
                ).fetchall()
            ]
            sms_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, account_label, purpose, phone_masked, status, result_note, created_at, expires_at, submitted_at, consumed_at FROM sms_requests ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]
            conn.close()

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "status": {
                        "date": run_date,
                        "year_month": ym,
                        "account": dict(acct) if acct else None,
                        "wangling_2gb_this_month": dict(perk) if perk else None,
                    },
                    "plan": plan,
                    "history": {"daily_runs": daily_runs, "traffic_snapshots": traffic_snaps},
                    "sms_requests": sms_rows,
                },
            )
            return

        if path == "/api/export":
            db_path = Path(self.cfg["db"])
            conn = ledger.connect_db(db_path)
            payload = {
                "schema_version": ledger.SCHEMA_VERSION,
                "exported_at": ledger.now_iso(),
                "accounts": [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY account_label").fetchall()],
                "daily_runs": [dict(r) for r in conn.execute("SELECT * FROM daily_runs ORDER BY run_date, id").fetchall()],
                "monthly_perks": [dict(r) for r in conn.execute("SELECT * FROM monthly_perks ORDER BY year_month, id").fetchall()],
                "traffic_snapshots": [dict(r) for r in conn.execute("SELECT * FROM traffic_snapshots ORDER BY snap_date, id").fetchall()],
                "coupons": [dict(r) for r in conn.execute("SELECT * FROM coupons ORDER BY acquired_date, id").fetchall()],
            }
            conn.close()
            fname = f"cmcc_benefits_backup_{dt.date.today().strftime('%Y%m%d')}.json"
            self._send_json(
                HTTPStatus.OK,
                payload,
                {"Content-Disposition": f'attachment; filename="{fname}"'},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/login":
            body = self._read_json()
            email = str(body.get("email") or "").strip()
            password = str(body.get("password") or "")
            token = str(body.get("token") or "").strip()
            auth = self.cfg["auth"]
            ok = False
            if email and password and verify_user_password(auth, email, password):
                ok = True
            elif token and hmac.compare_digest(token, str(auth.get("token") or "")):
                ok = True
            if ok:
                self._send_json(HTTPStatus.OK, {"ok": True}, {"Set-Cookie": self._session_cookie_header()})
            else:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid credentials"})
            return

        if path == "/api/logout":
            self._send_json(HTTPStatus.OK, {"ok": True}, {"Set-Cookie": self._session_cookie_header(clear=True)})
            return

        if not self._is_authenticated():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
            return

        body = self._read_json()
        db_path = Path(self.cfg["db"])

        if path == "/api/sms/submit":
            req_id = body.get("request_id")
            code = re.sub(r"\s+", "", str(body.get("code") or ""))
            if not isinstance(req_id, int) or not re.fullmatch(r"[0-9A-Za-z]{4,8}", code):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请输入 4-8 位数字验证码"})
                return
            conn = ledger.connect_db(db_path)
            ledger.expire_stale_sms_requests(conn)
            row = conn.execute("SELECT * FROM sms_requests WHERE id = ?", (req_id,)).fetchone()
            if not row:
                conn.close()
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "验证码请求不存在"})
                return
            if row["status"] != "pending":
                conn.close()
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": f"该请求当前状态为 {row['status']}，无需重复提交"})
                return
            ts = ledger.now_iso()
            conn.execute(
                "UPDATE sms_requests SET status = 'submitted', code = ?, submitted_at = ? WHERE id = ?",
                (code, ts, req_id),
            )
            conn.commit()
            conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True, "request_id": req_id, "status": "submitted", "submitted_at": ts})
            return

        if path == "/api/sms/cancel":
            req_id = body.get("request_id")
            if not isinstance(req_id, int):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid request_id"})
                return
            conn = ledger.connect_db(db_path)
            ts = ledger.now_iso()
            conn.execute(
                "UPDATE sms_requests SET status = 'cancelled', code = '', result_note = '用户从网页取消', consumed_at = ? WHERE id = ? AND status IN ('pending','submitted')",
                (ts, req_id),
            )
            conn.commit()
            conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True, "request_id": req_id})
            return

        if path == "/api/settings/daily-cap":
            account = str(body.get("account") or "default").strip()
            mode_in = str(body.get("daily_pack_mode") or "").strip().lower()
            raw_cap = body.get("daily_cap_gb")
            try:
                cap = float(raw_cap) if raw_cap is not None else 0.0
            except (TypeError, ValueError):
                cap = -1.0
            if mode_in == "auto" or cap == 0.0:
                new_mode = "auto"
                new_cap = 0.0
            elif 0.0 < cap <= 50.0:
                new_mode = "fixed"
                new_cap = round(cap, 4)
            else:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请传 0（动态自适应）或 0 ~ 50 GB 之间的固定上限"})
                return
            conn = ledger.connect_db(db_path)
            ledger.ensure_account(conn, account)
            conn.execute(
                "UPDATE accounts SET daily_pack_mode = ?, daily_pack_cap_gb = ?, updated_at = ? WHERE account_label = ?",
                (new_mode, new_cap, ledger.now_iso(), account),
            )
            conn.commit()
            conn.close()
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "account": account, "daily_pack_mode": new_mode, "daily_pack_cap_gb": new_cap},
            )
            return

        if path == "/api/coupons/redeem":
            cid = body.get("coupon_id")
            if not isinstance(cid, int):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid coupon_id"})
                return
            conn = ledger.connect_db(db_path)
            ts = ledger.now_iso()
            cur = conn.execute(
                "UPDATE coupons SET redeemed = 1, status = 'redeemed', redeemed_at = ? WHERE id = ?",
                (ts, cid),
            )
            conn.commit()
            conn.close()
            self._send_json(HTTPStatus.OK, {"ok": cur.rowcount > 0, "coupon_id": cid})
            return

        if path == "/api/coupons/add":
            account = str(body.get("account") or "default").strip()
            name = str(body.get("name") or "").strip()
            expires = str(body.get("expires") or "").strip()
            ctype = str(body.get("coupon_type") or "auto").strip()
            if not name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "名称不能为空"})
                return
            conn = ledger.connect_db(db_path)
            ledger.ensure_account(conn, account)
            ledger.upsert_coupon_row(
                conn,
                account=account,
                source="web_manual",
                coupon_name=name,
                acquired_date=ledger.today_str(),
                expires_at=expires,
                coupon_type=ctype,
                notes="网页端手动录入",
            )
            conn.commit()
            conn.close()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})


def main() -> None:
    p = argparse.ArgumentParser(description="Mobile-first Web console & SMS OTP bridge for cmcc-benefits")
    p.add_argument("--host", default=os.environ.get("CMCC_WEB_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("CMCC_WEB_PORT", "18787")))
    p.add_argument("--db", default=str(ledger.DEFAULT_DB_PATH))
    p.add_argument("--auth-file", default=str(DEFAULT_AUTH_PATH))
    p.add_argument("--token", default=os.environ.get("CMCC_WEB_TOKEN", ""), help="Optional explicit access token")
    p.add_argument("--print-token", action="store_true", help="Print current access token and exit")
    args = p.parse_args()

    auth = load_or_create_auth(Path(args.auth_file), args.token)
    if args.print_token:
        print(json.dumps({"token": auth["token"], "auth_file": args.auth_file}, ensure_ascii=False))
        return

    # Ensure DB schema v3 is initialized on startup
    conn = ledger.connect_db(Path(args.db))
    conn.close()

    server = ThreadingHTTPServer((args.host, args.port), CmccWebHandler)
    server.app_cfg = {"db": args.db, "auth": auth}  # type: ignore[attr-defined]
    print(f"cmcc-benefits Web console listening on http://{args.host}:{args.port}", flush=True)
    print(f"Auth file: {args.auth_file} (token configured, length={len(auth['token'])})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
