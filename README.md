# 唯品会商品采集器（多账号 / 自动登录 / 双验证码）

采集唯品会「女装/男装/内衣 → 二级分类 → 三级标签 → 品牌 → 商品」数据，写入 MongoDB。
内置**三账号池**、**自动登录**（滑动 / 点选验证码自动识别）、**反自动化检测**、**断点续爬**与**风控降级**。

> ⚠️ 本项目仅供学习与个人研究使用，请遵守目标网站的服务条款与 robots 协议，控制请求频率，勿用于商业用途。

---

## 功能特性

- **双验证码自动识别**
  - 滑动验证码：本地 OpenCV 识别缺口 + 拟人轨迹拖动（`vip_login_huadong.py`），拖动时实测「按钮→拼图」位移倍率，自动适配服务端随机系数
  - 点选验证码：超级鹰打码平台（`chaojiying.py`，题类型 9103）按坐标点选
  - 登录提交后自动判断出现的是哪种验证码，`VIP_FORCE_CAPTCHA=slider|click` 可强制指定
- **反自动化检测**：本机 Chrome + 隐藏 `navigator.webdriver`、伪造 `chrome`/`plugins`/`languages`、`--disable-blink-features=AutomationControlled`、固定 locale/时区
- **三账号池**：按 `config/vip_accounts.json` 管理，独立 cookies 文件，默认每 30 分钟轮换一次
- **启动取数验证**：账号登录后不是只看 cookie，而是真调一次接口验证「能取到数据」；失败自动换号，全部失败则停止运行
- **风控降级链**：被 TFS 风控 → 换下一个账号的 cookies 取数 → cookies 过期自动登录 → 新 cookies 仍被风控则冷却 1 小时 → 继续换号
- **断点续爬**：每页写入 `crawl_progress`，重启后从 `next_offset` 继续，商品 upsert 去重
- **频率控制**：请求间隔默认 2–4 秒，避免快速触发风控

---

## 目录结构

```text
Antigravity-spider/
├─ vip_mongo_spider.py        # 主爬虫：账号池 / 风控 / 断点续爬 / 写 MongoDB
├─ vip_login.py               # 统一登录：反检测 + 自动识别验证码类型 + 保存 cookies
├─ vip_login_huadong.py       # 滑动验证码方案（本地识别 + 拖动），被 vip_login.py 复用
├─ chaojiying.py              # 超级鹰打码客户端（点选验证码）
├─ config/
│  ├─ vip_accounts.example.json  # 账号池配置示例（复制为 vip_accounts.json）
│  ├─ vip_accounts.json          # 本地账号池（含密码，已 gitignore）
│  └─ vip_account_state.json     # 运行状态：当前账号/登录历史/风控冷却（已 gitignore）
├─ data/                      # cookies、登录截图、验证码调试图（已 gitignore）
│  └─ cookies/                # 每个账号独立的 cookies / storage_state
├─ logs/                      # 运行日志（已 gitignore）
├─ run/                       # 单实例锁（已 gitignore）
├─ scripts/
│  ├─ migrate_beijing_time.py # 历史时间字段迁移（UTC→北京时间）
│  ├─ update_cookie.py        # 手动粘贴 Cookie 更新指定账号
│  ├─ probe_login_dom.py      # 登录页 DOM 结构探测（调试）
│  ├─ probe_slider.py         # 滑块验证码端到端测试（假账号）
│  └─ start_after_acc3.ps1    # 等待 acc3 登录完成的辅助脚本
├─ 1.边缘算法.py / 2.图像差异比较.py   # ddddocr 识别方案学习示例
├─ run_spider.ps1             # PowerShell 前台启动
├─ requirements.txt
└─ README.md
```

---

## 安装

要求：Python 3.12+、本机已安装 Chrome（登录默认用 `channel="chrome"`）、可用的 MongoDB。

```powershell
cd Antigravity-spider
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

> 若使用 `uv` 管理虚拟环境：`uv pip install -r requirements.txt`
>
> `onnxruntime` 版本已在 `requirements.txt` 中固定（1.17.3 + numpy 1.26.4），避免新版本在部分 Windows 机器上崩溃。

滑块方案依赖 `ddddocr`/`opencv-python`；点选方案依赖超级鹰账号（见下方环境变量）。

---

## 配置

### 1. 账号池

复制示例并填入三个账号：

```powershell
copy config\vip_accounts.example.json config\vip_accounts.json
```

```json
{
  "accounts": [
    {
      "id": "acc1",
      "username": "手机号/用户名",
      "password": "密码",
      "cookie_file": "data/cookies/vip_cookies.json",
      "enabled": true
    },
    {
      "id": "acc2",
      "username": "手机号/用户名",
      "password": "密码",
      "cookie_file": "data/cookies/vip_cookies_acc2.json",
      "enabled": true
    }
  ]
}
```

- `cookie_file` 相对项目根目录，每个账号独立保存，互不覆盖
- `enabled=false` 的账号不参与登录与轮换

### 2. 超级鹰（点选验证码用）

```powershell
$env:CHAOJIYING_USER="你的用户名"
$env:CHAOJIYING_PASSWORD="你的密码"
$env:CHAOJIYING_SOFT_ID="你的软件ID"    # 超级鹰后台生成
```

如线上只出现滑动验证码，可不配置；出现点选验证码时会报错提示。

### 3. MongoDB

默认连接 `mongodb://root:123456@127.0.0.1:27017/?authSource=admin`，数据库 `vip_shop`，可用环境变量覆盖。

---

## 运行

```powershell
.\run_spider.ps1
# 或
.\.venv\Scripts\python.exe vip_mongo_spider.py
```

同一时间只允许一个实例运行（`run/spider.lock`），重复启动会直接退出。
日志同时输出到控制台和 `logs/crawl_YYYYMMDD_HHMMSS.log`。

### 启动流程（重要）

1. 读取账号池与上次运行状态（当前账号、冷却时间）
2. 按顺序验证账号能否**真正取到数据**：
   - 现有 cookies → 调分类接口验证
   - 失败（过期）→ 自动调用 `vip_login.py` 登录拿新 cookies → 再验证
   - 仍失败 → 换下一个账号
3. 所有账号都在冷却中时**不会干等**：逐个强制重新登录
   - 重新登录后仍被 TFS 风控 → 该账号冷却 **1 小时**，换下一个
   - 全部仍不可用 → 等待最早解封的账号（最长 70 分钟），期间到期自动恢复
4. 全部账号都无法取数 → 打印错误并以退出码 1 结束

### 运行中的风控处理

- 请求被 TFS（`code 11000`）→ 当前账号冷却，按顺序换下一个账号的 cookies 重发请求
- 下一个账号 cookies 过期 → 自动登录该账号 → 新 cookies 再试
- 最近 3 次登录失败 2 次 → 切换账号并冷却
- 默认每 30 分钟主动轮换账号（`VIP_ACCOUNT_ROTATE_SECONDS=1800`）
- 请求间隔默认 2–4 秒（`VIP_MIN_REQUEST_INTERVAL` / `VIP_MAX_REQUEST_INTERVAL`）

---

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VIP_AUTO_LOGIN` | `1` | 是否允许自动拉起浏览器登录；`0` 仅用现有 cookies |
| `VIP_ACCOUNTS_FILE` | `config/vip_accounts.json` | 账号池路径 |
| `VIP_ACCOUNT_STATE_FILE` | `config/vip_account_state.json` | 账号状态路径 |
| `VIP_ACCOUNT_ROTATE_SECONDS` | `1800` | 定时轮换间隔，`0` 关闭 |
| `VIP_MIN_REQUEST_INTERVAL` / `VIP_MAX_REQUEST_INTERVAL` | `2` / `4` | 请求间隔（秒） |
| `VIP_RISK_BLOCK_SECONDS` | `1800` | 一般 TFS 冷却时长 |
| `VIP_TFS_RELOGIN_BLOCK_SECONDS` | `3600` | 重新登录后仍风控的冷却时长（1 小时） |
| `VIP_ACCOUNT_MAX_WAIT_SECONDS` | `4200` | 全部账号冷却时的最长等待 |
| `VIP_LOGIN_TIMEOUT` | `600` | 单次登录脚本超时（秒） |
| `VIP_LOGIN_COOLDOWN` | `60` | 同一账号两次登录的最小间隔 |
| `VIP_LOGIN_FAILURE_WINDOW` / `VIP_LOGIN_FAILURE_LIMIT` | `3` / `2` | 最近 N 次登录失败 M 次则换号 |
| `VIP_RESUME` / `VIP_FORCE_RECRAWL` | `1` / `0` | 断点续爬 / 忽略进度全量重抓 |
| `VIP_HEADLESS` | `0` | 登录浏览器是否无头（有验证码时建议保持有头） |
| `VIP_FORCE_CAPTCHA` | 空 | 强制验证码方案：`slider` / `click` |
| `VIP_MANUAL_LOGIN_TIMEOUT` | `600` | 自动登录失败后等待手动登录的秒数 |
| `VIP_USERNAME` / `VIP_PASSWORD` / `VIP_ACCOUNT_ID` | 空 | 由主程序调用登录脚本时传入，一般无需手动设置 |
| `CHAOJIYING_USER` / `CHAOJIYING_PASSWORD` / `CHAOJIYING_SOFT_ID` | 空 | 超级鹰账号（点选验证码） |
| `MONGO_URI` / `MONGO_DB` | 见上文 | MongoDB 连接 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` / `REDIS_USERNAME` / `REDIS_PASSWORD` | `127.0.0.1:6379` db=1 | 可选：cookies 同步到 Redis（按账号 `vip:acc1:*` 等键） |

---

## MongoDB 数据结构

| 集合 | 说明 |
|---|---|
| `products` | 商品（按 `pid` upsert 去重），含品牌、分类路径、价格、图片等 |
| `brands` | 品牌 |
| `categories` | 分类树 |
| `crawl_progress` | 品牌级断点（`next_offset` / `status` / `goods_count`） |
| `scrape_runs` | 每次运行统计（商品数、页数、换号、重登、错误等） |

> 时间字段按**北京时间墙上时间**写入，`scrape_runs` / `crawl_progress` 带 `timezone=Asia/Shanghai` 标记；`scripts/migrate_beijing_time.py` 可迁移历史数据。

---

## 实测吞吐

在三个账号、默认 2–4 秒请求间隔、每 30 分钟轮换的配置下：

- 稳定状态约 **7,500 – 9,000 商品/小时**（约 90 页/小时，每页 120 条）
- 首次全量抓取新品牌可达 1 万–2 万+/小时
- 遇到风控冷却的小时可能降到 1,000–2,000/小时

---

## 安全说明

以下文件包含账号、密码或登录态，**默认已被 `.gitignore` 排除，请勿提交或外发**：

- `config/vip_accounts.json`（账号密码）
- `config/vip_account_state.json`（账号状态）
- `data/cookies/`（登录 cookies / storage_state）
- `logs/`、`data/`（运行日志与调试截图）

源码中的账密与打码平台凭据已改为**仅从环境变量读取**。若 cookies 泄露，请立即在唯品会修改密码使登录态失效。

---

## 常见问题

**Q：登录时一直提示「所有账号暂不可用」？**
A：程序会先尝试逐个重新登录；若登录后仍被风控，账号会冷却 1 小时。可查看 `logs/` 中对应日志确认是登录失败还是 TFS 风控。

**Q：点选验证码报「未配置超级鹰账号」？**
A：设置 `CHAOJIYING_USER` / `CHAOJIYING_PASSWORD` / `CHAOJIYING_SOFT_ID` 后重试。

**Q：滑块验证码一直识别失败？**
A：调试图保存在 `data/captcha_debug_*.png`（背景、滑块、匹配位置可视化），可据此排查；也可用 `scripts/probe_slider.py` 单独测试（假账号，不影响真实账号）。

**Q：`onnxruntime` 导入崩溃？**
A：使用 `requirements.txt` 中固定的版本组合（`onnxruntime==1.17.3` + `numpy==1.26.4`）。
