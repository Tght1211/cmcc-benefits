# cmcc-benefits

> 中国移动每日权益巡检、流量消耗预估与智能卡券核销助手（AI Agent Skill + SQLite 账本 + 零依赖 Web 控制台 & 远程验证码桥接）

一个可分享、跨设备、代码与个人状态彻底分离的 **中国移动 App (`com.greenpoint.android.mc10086.activity`)** 自动化工具集与 AI Agent Skill。通过 USB 或无线 ADB 驱动 Android 手机完成每日免费权益领取，结合本地 SQLite 量化账本与移动优先 Web 控制台，实现**月包即用、日包错峰、远程填码、自动熄屏**的完整闭环。

---

## 核心特性

1. **每日免费权益自动化（严格零消费）**
   - **每日签到**：自动进入首页 `天天领奖 → 签到有礼`，记录本月累计签到次数与奖励卡券。
   - **幸运转转转**：仅消耗免费参与次数，绝不跳转第三方广告 App 或花钱/扣积分。
   - **网龄计划 · 月月领权益（2GB 月包）**：采用 **本地 SQLite 月度状态驱动**（不写死固定日期）——仅当月未标记 `claimed` 时才进入手机「网龄」页检测，领取后当月其余天数自动跳过。
2. **每日流量观测与月底结余/缺口预估**
   - 自动提取首页「通用流量剩余（自动换算 GB）」、「话费余额」与「AI豆」写入 `traffic_snapshots`。
   - 基于近 7 天真实日均消耗计算月底预计所需流量，提前预警结余或流量缺口。
3. **智能卡券决策引擎（月包即用 vs 日包错峰）**
   - **月包 / 非日包（`monthly_pool`）与免费话费兑换券（`free_bill`）**：领到即安排核销；月底最后 1–2 天若剩余通用流量充裕且券跨月有效，自动延迟至下月 1 号以防清零。
   - **流量日包（`daily_pack`）**：采用**动态自适应滑窗错峰引擎（无固定 1G/2G 硬限制）**，每日自动综合两股力量计算当日目标额度 `max(流量消耗需求, 临期日包均摊压力)`：
     - **流量消耗因子**：融合近 7 日日均与昨日最新消耗（`0.65×均耗 + 0.35×昨日`）；当月底结余偏紧或出现缺口告警时自动上浮承接比例，流量充裕且低耗日则自然回落不浪费。
     - **临期均摊因子**：对所有即将到期的日包按截止日期窗口计算最小均摊速率（`窗口内待到期总量 / 剩余天数`），多张日包临期时自动抬升每日配额平滑消化，绝不拖到最后一天作废。
     - 也保留可选手动固定上限模式（`--daily-cap-gb <GB>`，传 `0` 或 Web 端选「动态自适应」即可恢复默认动态模式）。
   - **付费充值券（`bill_coupon`）**：如充值立减券/加赠券，仅记录追踪，绝不自动付款充值。
4. **零依赖 Web 控制台 & 手机远程填验证码桥接**
   - 纯 Python 3 标准库实现（`scripts/cmcc_web.py`），可安全挂在 FRP / Cloudflare Tunnel / Tailscale / Nginx 后方。
   - 遇到需要 10086 短信验证码的免费流量券或网龄 2GB 时，Agent 自动触发发码并在网页顶部弹出带倒计时的 OTP 输入框（支持移动端 `one-time-code` 自动填充），提交后秒级唤醒并自动填码确认。
   - **防骚扰熔断**：若验证码等待超时或被手动取消，立即停止触发后续发码并自动熄屏。
5. **代码与个人隐私彻底分离**
   - 仓库内不含任何手机号、设备序列号、密钥或个人历史数据；所有状态默认存储在 `~/.local/share/cmcc-benefits/` 下，支持便携 JSON / SQL 一键导入导出跨机迁移。
   - 每次任务结束（含异常或登录态失效）均强制停止 App 并执行 `sleep` 熄屏，保护闲置手机电池与 OLED 屏幕。

---

## 系统架构

```mermaid
flowchart LR
    Agent["AI Agent / 定时巡检\n(遵循 SKILL.md)"]
    Device["scripts/cmcc_device.py\n(ADB / UI 布局解析 / 熄屏)"]
    Ledger["scripts/cmcc_ledger.py\n(SQLite 账本 + 流量预估 + 错峰排期)"]
    DB[("~/.local/share/cmcc-benefits/\ncmcc_benefits.db")]
    Web["scripts/cmcc_web.py\n(鉴权 Web 控制台 + 远程收码桥)"]
    Phone["Android 手机\n(中国移动 App)"]
    Browser["你的日常手机浏览器\n(查看图表 / 输入短信验证码)"]

    Agent --> Device --> Phone
    Agent --> Ledger --> DB
    Web --> DB
    Browser <-->|"HTTPS / 内网穿透"| Web
```

---

## 环境要求

- **Python**：Python 3.9+（仅依赖标准库，无需 `pip install` 第三方包）
- **Android 调试工具**：已安装 `adb`（Android Platform Tools），可选安装 `android` CLI 以启用结构化 UI 布局解析与标注截图
- **Android 设备**：一台已登录中国移动 App 且开启 USB 调试或无线调试（Wireless Debugging）的 Android 手机
- **AI Agent（推荐）**：支持 Agent Skills 规范的任意宿主（如 Claude Code、Codex CLI、Antigravity 等）

---

## 快速开始

### 1. 克隆仓库并软链接安装为 Agent Skill

建议保留独立源码目录，通过软链接挂载到你使用的 AI Agent：

```bash
git clone https://github.com/Tght1211/cmcc-benefits.git ~/cmcc-benefits

# 按需软链接到已使用的 Agent 技能目录
ln -s ~/cmcc-benefits ~/.agents/skills/cmcc-benefits
ln -s ~/cmcc-benefits ~/.claude/skills/cmcc-benefits
ln -s ~/cmcc-benefits ~/.codex/skills/cmcc-benefits
```

### 2. 初始化本地账本并绑定账号与 ADB 设备

所有个人配置仅保存在本机 `~/.local/share/cmcc-benefits/cmcc_benefits.db`，绝不写入代码目录：

```bash
# 初始化数据库
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py init

# 绑定脱敏手机号与优先/备用 ADB 设备序列号（默认启用动态自适应日包配额）
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py account-set \
  --account default \
  --phone "138****0000" \
  --device "<无线或USB设备序列号>" \
  --fallback-device "<备用USB设备序列号>" \
  --daily-mode auto

# 检查设备在线状态
python3 ~/cmcc-benefits/scripts/cmcc_device.py resolve-device --account default
```

### 3. 启动 Web 控制台与远程收码服务（可选）

内置零依赖 Web 控制台默认监听 `http://127.0.0.1:18787`，首次启动会自动在 `~/.local/share/cmcc-benefits/web_auth.json`（权限 `0600`）生成随机访问 Token：

```bash
# 前台运行
python3 ~/cmcc-benefits/scripts/cmcc_web.py --host 127.0.0.1 --port 18787

# macOS 一键注册为开机自启后台服务（launchd）
~/cmcc-benefits/scripts/install_launchd.sh

# 查看当前访问 Token（也可通过 --token 或环境变量 CMCC_WEB_TOKEN 自定义）
python3 ~/cmcc-benefits/scripts/cmcc_web.py --print-token
```

- **外网访问**：将 FRP / Cloudflare Tunnel / Tailscale / Nginx 反向代理指向 `http://127.0.0.1:18787` 即可在日常手机上访问。
- **鉴权方式**：默认强制访问令牌登录，写入 30 天 `HttpOnly` 签名 Cookie；支持通过 `https://你的域名/?token=<TOKEN>` 书签一键登录（登录后自动 302 跳转清除地址栏中的 Token）。

---

## 常用 CLI 命令

### 离线账本查询（不唤醒手机）

```bash
# 查看今日待办标记、网龄月度状态与流量预测摘要
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py check-status --account default

# 生成完整月底流量预估 + 月包/日包核销排期
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py plan-coupons --account default

# 查看历史执行记录、流量快照与卡券
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py history --account default --limit 20

# 切换动态自适应模式（默认）或临时指定固定上限
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py account-set --account default --daily-mode auto
# python3 ~/cmcc-benefits/scripts/cmcc_ledger.py account-set --account default --daily-cap-gb 2.0

# 手动标记卡券已核销
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py mark-redeemed --coupon-id 1
```

### 跨电脑迁移与备份

默认数据库路径可通过环境变量 `CMCC_BENEFITS_DB` 覆盖：

```bash
# 导出为便携 JSON（包含账号、执行记录、月度标记、流量曲线与卡券）
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py export --output ~/cmcc_benefits_backup.json

# 或导出为标准 SQL
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py export --format sql --output ~/cmcc_benefits_backup.sql

# 在新设备合并导入（自动按唯一键去重）
python3 ~/cmcc-benefits/scripts/cmcc_ledger.py import --input ~/cmcc_benefits_backup.json --mode merge
```

---

## 目录结构

```text
cmcc-benefits/
├── SKILL.md                   # AI Agent 执行规范与完整工作流定义
├── README.md                  # 项目说明文档
├── LICENSE                    # MIT 开源协议
├── .gitignore                 # 忽略运行态数据库、密钥、截图与缓存
└── scripts/
    ├── cmcc_ledger.py         # SQLite 账本、流量预测、卡券错峰排期与 SMS 队列 CLI
    ├── cmcc_device.py         # Android ADB / UI 自动化、首页仪表盘与卡券抓取、安全熄屏
    ├── cmcc_web.py            # 零依赖移动优先 Web 控制台与远程短信验证码桥接服务
    └── install_launchd.sh     # macOS launchd 后台服务一键安装脚本
```

---

## 隐私、安全与免责声明

- **安全与隐私**：所有验证码在被消费或取消后立即在 SQLite 中脱敏擦除（`***`）；所有个人配置与数据库文件均存放在仓库目录之外，请勿将 `~/.local/share/cmcc-benefits/` 下的文件提交到任何公开仓库。
- **兼容性提示**：中国移动 App 页面改版、不同机型分辨率或省份专属活动可能导致部分元素坐标/文案变化；`SKILL.md` 已内置结合布局检索与截图校验的兜底策略，可按需微调。
- **免责声明**：本项目仅用于个人设备上的日常自动化辅助与学习交流，严格遵循「仅执行免费权益」原则，不涉及任何破解、越权或商业用途。请合理控制自动化频率，遵守目标应用的相关服务条款。
