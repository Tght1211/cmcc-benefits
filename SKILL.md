---
name: cmcc-benefits
description: >-
  Automates China Mobile (中国移动) App daily check-in, Lucky Wheel (幸运转转转) free
  data lottery, monthly tenure 2GB data perk (网龄计划 · 月月领权益) state-driven
  detection, daily general data usage monitoring/forecasting, and smart data
  coupon redemption planning (monthly pool vs daily pack expiry rules) on an
  Android device via ADB, backed by a portable SQLite ledger with JSON/SQL
  export and import.
---

# China Mobile Benefits & Data Planner Skill (`cmcc-benefits`)

Automates China Mobile App (`com.greenpoint.android.mc10086.activity`) daily
benefits and data-coupon optimization on any USB or Wireless-ADB connected
Android phone, cleanly separating **shareable skill code** from **machine-local
SQLite history**.

## Architecture & Data Separation

- **Shareable skill directory**: this folder (`SKILL.md`, `scripts/`, `README.md`)
  contains **zero personal phone numbers, credentials, or device serials**.
- **Local SQLite ledger**: stored outside the skill directory at
  `~/.local/share/cmcc-benefits/cmcc_benefits.db` (overridable via `--db` or
  `CMCC_BENEFITS_DB`).
  - Ledger & Planner CLI: [cmcc_ledger.py](./scripts/cmcc_ledger.py)
  - Device Helper CLI: [cmcc_device.py](./scripts/cmcc_device.py)
  - Mobile Web Console & SMS Bridge: [cmcc_web.py](./scripts/cmcc_web.py) (auth
    token stored locally at `~/.local/share/cmcc-benefits/web_auth.json`)

## Core Rules (Strict)

1. **Free actions only**: Never spend money, phone balance, or points; never
   jump out to third-party ad apps or install advertised apps.
2. **State-driven monthly checks (no hardcoded calendar day)**:
   - Every daily run checks SQLite (`check-status`) first.
   - For `网龄计划 · 月月领权益 (2GB)`, **only open the `网龄` tab on the phone
     when SQLite has NO `claimed` marker for the current `YYYY-MM`**
     (`should_run.check_wangling_2gb == true`). Once marked `claimed`, skip
     touching the `网龄` tab for the rest of the month.
3. **Smart Redemption via Web SMS Verification Bridge (`cmcc_web.py`)**:
   - Check-in, Lucky Wheel spins, reading home traffic, and browsing `我的卡券`
     require **no SMS code**.
   - **Free data coupons & free direct-redeem bill vouchers (`batch_redeem_now`
     from `plan-coupons`, covering `monthly_pool`, `free_bill` such as
     `0.1元/1元话费兑换券`, and today's paced `daily_pack`) plus monthly
     `网龄 2GB`** should be **actively redeemed** during both interactive and
     scheduled runs using the Web SMS verification bridge (`sms-create` →
     `sms-wait` → `input-text` → `sms-consume` → `mark-redeemed`).
   - **Paid-recharge bill promos (`bill_coupon`, e.g. `充值立减券` /
     `3元话费加赠券`)** require spending real money to recharge — only track and
     report them, never auto-pay or recharge.
   - **Anti-spam circuit breaker**: If an `sms-wait` request times out or is
     cancelled by the user, immediately mark it failed/cancelled and **stop
     triggering further SMS codes for the rest of this run** (never spam
     repeated 10086 texts when the user is unavailable). Put the phone to sleep
     and list remaining unredeemed coupons in the brief.
4. **Coupon Type Strategy (Implemented Deterministically in `plan-coupons`)**:
   - **Monthly pool / non-daily data coupons (`monthly_pool`)**: Credit directly
     into the monthly general data pool, so **redeem immediately once acquired**
     (`USE_NOW` / `URGENT_USE_NOW`). Exception: on the last 1–2 days of the
     month, if remaining data is already plentiful AND the coupon expiry extends
     into next month, hold it until the 1st of next month to avoid month-end
     forfeiture.
   - **Daily pack coupons (`daily_pack`, e.g. 500MB/1GB/2GB 日包)**: Valid **only
     on the day of activation (until 23:59)**. Instead of locking to a fixed
     1 GB/2 GB cap, `plan-coupons` runs a **dynamic adaptive receding-horizon
     scheduler** (`daily_pack_mode = 'auto'` by default, with no arbitrary
     1 GB / 2 GB ceiling):
     - **Usage demand (`usage_target_gb`)**: Blends recent 7-day average burn
       and latest day's burn (`0.65 * avg + 0.35 * last`), automatically lifting
       by +15% when monthly surplus is tight (`< 1.5 GB` or `< 3 GB` left) or
       by full daily shortfall when a month-end deficit is projected.
     - **Expiring-pack burn-down pressure (`expiry_pressure_gb`)**: Computes
       the Earliest-Deadline-First prefix-maximum rate across all upcoming
       expiry windows (`total_due_within_window / window_days`), smoothly
       spreading expiring daily packs across remaining days so nothing piles up
       and goes to waste on the final day.
     - Today's dynamic target is `max(usage_target_gb, expiry_pressure_gb)` (and
       each future day recalculates its own receding-horizon target). Users can
       still opt into a manual fixed cap via `account-set --daily-cap-gb <N>` or
       revert anytime via `--daily-mode auto` / `--daily-cap-gb 0`.
     - Packs assigned to **today** enter `batch_redeem_now` as
       `PACED_USE_TODAY` or `URGENT_USE_TODAY` and are redeemed today; packs
       assigned to **future days** enter `hold_list` as `SCHEDULED_LATER` with
       an explicit `scheduled_date` and per-day `target_gb` in
       `daily_pack_schedule`.
5. **Always turn off screen to save battery & protect OLED**: Always finish every
   run (even on error, interruption, or expired login) with `cmcc_device.py sleep`,
   which force-stops China Mobile, turns off the screen, and verifies
   `screen_off: true` (`Display Power: state=OFF`).

## Standard Daily Workflow (Recommended 09:00 Daily)

Replace `<SKILL_DIR>` with the canonical skill directory path and `--account
default` with your account label if managing multiple accounts:

### Step 1: Query Local SQLite State & Resolve Online Device

```bash
python3 <SKILL_DIR>/scripts/cmcc_ledger.py check-status --account default
python3 <SKILL_DIR>/scripts/cmcc_device.py resolve-device --account default
```

- If `resolve-device` fails, report device offline and stop.

### Step 2: Wake Phone, Cold-Launch China Mobile & Record Today's Traffic

```bash
python3 <SKILL_DIR>/scripts/cmcc_device.py wake-launch --account default
python3 <SKILL_DIR>/scripts/cmcc_device.py read-dashboard --account default --save
```

- If `login_required` is `true`: record `login_expired`, run `cmcc_device.py sleep`,
  and notify the user to log in interactively.
- `read-dashboard --save` extracts `通用流量剩余` (GB/MB normalized to GB),
  `话费余额`, and `AI豆` directly from the home dashboard and writes today's
  snapshot into SQLite `traffic_snapshots`, automatically computing daily burn
  and month-end surplus/shortfall.

### Step 3: Task A — Daily Check-In (`天天领奖 → 签到有礼`)

Skip if `should_run.checkin` is `false`.

1. Tap `天天领奖`, inspect layout (`签到`), complete check-in if needed, and
   record cumulative monthly count (note any newly earned check-in reward
   coupons such as `500MB日包` / `1GB日包` with `--coupon-type daily_pack` or
   `monthly_pool` and expiry date):
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_device.py find-tap --text "天天领奖" --wait 4
   python3 <SKILL_DIR>/scripts/cmcc_device.py layout --filter "签到"
   python3 <SKILL_DIR>/scripts/cmcc_ledger.py record-daily \
     --account default --task checkin --status done \
     --monthly-count <X> --summary "本月已累计签到 <X> 次"
   ```
2. Return to home screen (`find-tap --text "关闭" --exact` or `back`).

### Step 4: Task B — Lucky Wheel Free Spin (`幸运转转转`)

Skip if `should_run.lucky_wheel` is `false`.

1. Open `幸运转转转` and check `剩余参与次数`:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_device.py find-tap --text "幸运转转转" --wait 4
   python3 <SKILL_DIR>/scripts/cmcc_device.py layout --filter "剩余参与次数"
   ```
2. If `剩余参与次数 > 0`, tap wheel center (`543 1063`, or verify via annotated
   screenshot on non-`1080x2280` screens), wait 6s, capture `/tmp/cmcc_lucky.png`,
   and inspect visually with `read_file`:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_device.py tap 543 1063 --wait 6
   python3 <SKILL_DIR>/scripts/cmcc_device.py screenshot --output /tmp/cmcc_lucky.png
   ```
3. Record the result (and any won coupon with type & expiry) in SQLite.
4. Return to home screen (`find-tap --text "关闭" --exact` or `back`).

### Step 5: Task C — State-Driven Monthly `网龄 2GB` Check

**Only execute if `should_run.check_wangling_2gb` is `true`** (SQLite has no
`claimed` marker for the current `YYYY-MM`).

```bash
python3 <SKILL_DIR>/scripts/cmcc_device.py find-tap --text "网龄" --exact --wait 4
python3 <SKILL_DIR>/scripts/cmcc_device.py screenshot --output /tmp/cmcc_wangling.png --annotate
```

Inspect `/tmp/cmcc_wangling.png` with `read_file` under **月月领权益 → 2GB 流量月包券**:
- If already claimed (`已领取` / `去使用`): record `--status claimed` in SQLite
  so subsequent days this month skip this step.
- If still unclaimed (`领取`):
  - Tap `领取` → if SMS verification is requested, tap `获取验证码` and use the
    **Web SMS Verification Bridge** (`sms-create` → `sms-wait --timeout 180` →
    `input-text` → confirm → `sms-consume`).
  - On success: record `--status claimed` in SQLite.
  - On timeout/cancel: record `--status available_needs_sms`, trigger the
    anti-spam circuit breaker (do not send more SMS codes this run), and note in
    the brief.

### Step 6: Wallet Sync, Smart Pacing Plan & Auto-Redemption

1. Open `我的 → 卡券`, sync visible data coupons (also returns each card's
   `use_btn_xy` for `去使用`), and run `plan-coupons`:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_device.py read-coupons --account default --sync
   python3 <SKILL_DIR>/scripts/cmcc_ledger.py plan-coupons --account default
   ```
2. For each coupon in `batch_redeem_now` (all ready `monthly_pool` & `free_bill`
   packs + today's dynamically paced `daily_pack` quota), unless the
   anti-spam circuit breaker was already tripped:
   - Sort `我的卡券` by `即将失效` (`tap 782 395`) and dismiss the right-side
     floating ad widget if present (`find-tap --text "close_btn_bottom"`), so it
     never intercepts `去使用` taps near `y=1450..1650`.
   - Locate the matching coupon (scroll down if needed) and tap its `use_btn_xy`
     (`去使用`).
   - Inspect layout (`cmcc_device.py layout`):
     - If no SMS code is required, tap confirm (`立即使用` / `确认兑换` / `确定`),
       verify success, and call `cmcc_ledger.py mark-redeemed --coupon-id <ID>`.
     - If SMS verification is required:
       1. Tap `获取验证码` (`find-tap --text "获取验证码" --exact --wait 1.5`).
       2. Call `cmcc_ledger.py sms-create --account default --purpose "核销 <coupon_name>" --ttl 300`.
       3. Call `cmcc_ledger.py sms-wait --request-id <REQ_ID> --timeout 240`.
       4. On success, type the OTP with `cmcc_device.py input-text --text "<CODE>" --tap-x 300 --tap-y 1896 --wait 1.0`,
          tap confirm (`确定` for data coupons or `认证` for bill exchange vouchers
          via `find-tap`, because the soft keyboard shifts the dialog upward),
          verify `"兑换成功"` via `layout --filter "兑换成功"`, close the
          success modal (`tap 900 854 --wait 2.0`), then call
          `sms-consume --request-id <REQ_ID> --status consumed` and
          `mark-redeemed --coupon-id <COUPON_ID>`.
       5. On timeout or cancel, call `sms-consume --status failed --note "超时未输入，留待下次"`
          and **break out of the redemption loop** (anti-spam circuit breaker).

### Step 7: Sleep Screen & Output Morning Brief

Always run before finishing, and verify the JSON returns `"screen_off": true`
(`"display_state": "OFF"`):

```bash
python3 <SKILL_DIR>/scripts/cmcc_device.py sleep
```

Present a clear Chinese morning brief covering:
1. **每日任务**：签到状态与本月累计次数、幸运转转转中奖结果、网龄 2GB 本月状态（已标记跳过 / 已自动领 / 待收码）
2. **流量观测与预估**：当前剩余通用流量（GB）、昨日消耗、近 7 日日均消耗、月底预计结余/缺口告警
3. **今日核销结果与日包错峰排期**（依据实际执行结果与 `plan-coupons` 输出）：
   - **今日已核销清单**（月包即用 + 今日日包配额）与仍待核销项（如收码超时）
   - **未来日包错峰排期**（按 `daily_pack_schedule` 与动态日目标，展示驱动原因及每日具体安排）

## Account Setup, History & Cross-Device Migration

```bash
# Configure account & preferred ADB devices (stored only in local SQLite)
python3 <SKILL_DIR>/scripts/cmcc_ledger.py account-set \
  --account default --phone "138****0000" \
  --device "<wireless-serial>" --fallback-device "<usb-serial>"

# Manually log or update a coupon (auto-classifies monthly_pool vs daily_pack)
python3 <SKILL_DIR>/scripts/cmcc_ledger.py upsert-coupon \
  --account default --source checkin --name "500MB日包" --expires "2026-12-12"

# Mark a coupon redeemed after interactive SMS confirmation
python3 <SKILL_DIR>/scripts/cmcc_ledger.py mark-redeemed --coupon-id 1

# Inspect traffic forecast & coupon plan anytime (offline, zero phone interaction)
python3 <SKILL_DIR>/scripts/cmcc_ledger.py plan-coupons --account default

# Export & import for device migration (JSON merge deduplicates automatically)
python3 <SKILL_DIR>/scripts/cmcc_ledger.py export --output ~/cmcc_benefits_backup.json
python3 <SKILL_DIR>/scripts/cmcc_ledger.py import --input ~/cmcc_benefits_backup.json --mode merge
```

## Web SMS Verification Bridge (Remote OTP Input)

When the local Web console (`cmcc_web.py`, default `http://127.0.0.1:18787`) is
running and tunneled (e.g. via FRP / Cloudflare Tunnel / Tailscale), the agent
can collect SMS verification codes directly from the user's phone browser
without requiring them to reply inside the chat session:

1. Tap `获取验证码` on the Android device first (only when the user requested
   the action or explicitly enabled remote SMS prompts).
2. Immediately create a pending request in SQLite so the Web console displays
   the OTP input card at the top:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_ledger.py sms-create \
     --account default --purpose "核销 2GB 流量月包" --ttl 300
   ```
3. Wait for the user to submit the 6-digit code on the Web page:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_ledger.py sms-wait --request-id <ID> --timeout 180
   ```
4. Enter the returned `code` on the Android device, tap Confirm, verify success,
   then consume and redact the OTP in SQLite:
   ```bash
   python3 <SKILL_DIR>/scripts/cmcc_ledger.py sms-consume \
     --request-id <ID> --status consumed --note "2GB 流量月包核销成功"
   ```
   (If cancelled, timed out, or failed, call `sms-consume --status failed` or
   `sms-cancel` and always put the phone screen back to sleep.)

