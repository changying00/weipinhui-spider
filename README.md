# 唯品会商品采集器（多账号 / 自动登录 / 双验证码）

采集唯品会「女装/男装/内衣 → 二级分类 → 三级标签 → 品牌 → 商品」数据，写入 MongoDB。
内置**账号池**、**自动登录**（滑动 / 点选验证码自动识别）、**持久化设备身份**、**拟人行为**、
**请求层一致性（curl_cffi / TLS 指纹 / 代理）**、**断点续爬**与**风控硬停**。

> ⚠️ 本项目仅供学习与个人研究使用，请遵守目标网站的服务条款与 robots 协议，控制请求频率，勿用于商业用途。

> **重要：** 2026-12-07 三个账号已被 TFS 风控（`code 11000 Forbidden by TFS`）。
> 仅改登录脚本**不会立刻解封**——账号已经进入服务端惩罚期。请先读
> [风控与隐蔽性（必读）](#风控与隐蔽性必读)，按“换账号/换 IP + 冷却 + 低频”的顺序处理。
> 新版默认 **TFS 硬停**：被风控后不再换号重放、不再强制重登、不再自动打码。

---

## 功能特性

- **双验证码自动识别**
  - 滑动验证码：本地 OpenCV 识别缺口 + 拟人轨迹拖动（`vip_login_huadong.py`），拖动时实测「按钮→拼图」位移倍率，自动适配服务端随机系数
  - 点选验证码：超级鹰打码平台（`chaojiying.py`，题类型 9103）按坐标点选
  - 登录提交后自动判断出现的是哪种验证码，`VIP_FORCE_CAPTCHA=slider|click` 可强制指定
- **持久化设备身份**：每个账号一个独立 Chrome profile（`data/profiles/<账号>`），mars_cid、tfs_fp_token、localStorage、history 跨会话稳定；不再每次登录都变成「全新设备」
- **真实浏览器优先**：本机 Chrome + `--disable-blink-features=AutomationControlled` + `ignore_default_args=["--enable-automation"]`；**移除**了伪造 `plugins` / `chrome.runtime` / `permissions.query` 的自相矛盾补丁
- **拟人行为**：登录前首页/类目页预热、页面登录入口进入、贝塞尔鼠标轨迹、对数正态键盘节奏、随机滚动、验证码拟人点击（默认只尝试 1 次，不刷新重试）
- **账号池**：按 `config/vip_accounts.json` 管理，独立 cookies / profile / 可选独立代理；默认**关闭**定时轮换（同机同 IP 下频繁换号会被关联）
- **启动取数验证**：登录后真调一次接口验证「能取到数据」；TFS 风控默认**硬停**，不自动换号
- **风控状态机**：登录结果写入 `data/login_results/<账号>.json`，区分 TFS punish / 强制短信 / 验证码失败 / 密码错误 / 超时；主程序按状态冷却，不再只凭 `exit 1` 猜原因
- **请求层一致性**：优先用 `curl_cffi impersonate="chrome"` 发请求（TLS/JA3、HTTP2、头顺序接近 Chrome），修正 UA / `sec-ch-ua` / `Sec-Fetch-*` / `Origin`；缺失时自动回退 `requests`
- **断点续爬**：每页写入 `crawl_progress`，重启后从 `next_offset` 继续，商品 upsert 去重
- **频率控制**：默认 5–15 秒对数正态间隔，8% 概率长停顿 25–75 秒；不再使用均匀 2–4 秒的机器节奏

---

## 目录结构

```text
Antigravity-spider/
├─ vip_mongo_spider.py        # 主爬虫：账号池 / 风控状态机 / 断点续爬 / 写 MongoDB
├─ vip_login.py               # 统一登录：持久化 profile + 拟人行为 + 风控状态机
├─ vip_login_huadong.py       # 滑动验证码方案（本地识别 + 拟人拖动）
├─ vip_stealth.py             # 公共模块：profile 锁 / 启动参数 / 预热 / 拟人鼠标键盘 / 状态识别 / 业务探针
├─ vip_http.py                # 公共模块：curl_cffi/requests、浏览器头、代理、Cookie 合并、TFS 分类
├─ chaojiying.py              # 超级鹰打码客户端（点选验证码）
├─ config/
│  ├─ vip_accounts.example.json  # 账号池配置示例（profile/proxy/locale 可选）
│  ├─ vip_accounts.json          # 本地账号池（含密码，已 gitignore）
│  └─ vip_account_state.json     # 运行状态：block_kind/登录历史/冷却（已 gitignore）
├─ data/                      # cookies、profile、截图、登录结果（已 gitignore）
│  ├─ cookies/                # 每个账号独立的 cookies / storage_state 快照
│  ├─ profiles/<账号>/        # 每个账号独立的持久化 Chrome profile（设备身份）
│  └─ login_results/<账号>.json  # 登录状态/退出码/业务探针结果（不含 cookie 值）
├─ logs/                      # 运行日志 + login_<账号>_<时间>.log（已 gitignore）
├─ run/                       # 单实例锁 + profile 锁（已 gitignore）
├─ scripts/
│  ├─ check_env.py            # 环境自检：webdriver/plugins/TLS/代理出口（不访问唯品会）
│  ├─ clear_account_risk.py   # 人工清除 TFS/人工处理状态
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
>
> **强烈建议安装 `curl_cffi`**（`requirements.txt` 已包含）：它让取数请求的 TLS/JA3、HTTP2、头顺序接近 Chrome。未安装时 `vip_http.py` 会自动回退 `requests`，但 TLS 指纹仍是 Python/OpenSSL，容易被 TFS 与登录浏览器关联。
>
> 登录默认使用本机 Chrome（`channel="chrome"`）和每个账号独立的持久化 profile。首次登录会创建 `data/profiles/<账号>/`，**不要删除**（删除 = 换新设备）。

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
      "profile_dir": "data/profiles/acc1",
      "proxy": null,
      "locale": "zh-CN",
      "timezone": "Asia/Shanghai",
      "accept_language": "zh-CN,zh;q=0.9",
      "enabled": true
    },
    {
      "id": "acc2",
      "username": "手机号/用户名2",
      "password": "密码2",
      "cookie_file": "data/cookies/vip_cookies_acc2.json",
      "profile_dir": "data/profiles/acc2",
      "proxy": {
        "server": "socks5://127.0.0.1:24002",
        "username": "",
        "password": ""
      },
      "enabled": true
    }
  ]
}
```

- `cookie_file` 相对项目根目录，每个账号独立保存，互不覆盖
- `profile_dir` 每个账号独立的持久化 Chrome profile；不填默认 `data/profiles/<id>`
- `proxy` 可填字符串（`socks5://host:port` 或 `http://user:pass@host:port`）或对象；**浏览器和取数请求共用同一个出口**
- `locale` / `timezone` / `accept_language` 应与代理出口地区一致（中国大陆住宅 IP → `zh-CN` / `Asia/Shanghai` / `zh-CN,zh;q=0.9`）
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

1. 读取账号池与状态（`block_kind` / `blocked_until` / `last_login_result`）
2. `tfs_punish` / `manual` 状态的账号**不会自动解封**；全部账号都处于该状态时直接退出
3. 从当前账号开始验证「能否真正取到数据」：
   - 现有 cookies → 调分类接口验证
   - 登录态过期 → 调 `vip_login.py` 登录（预热 + 拟人行为 + 持久 profile）→ 再验证
   - 登录/取数遇到 TFS → **默认硬停**，不再换号重放
4. 全部账号不可用但只是普通冷却 → 等待解封；TFS / 人工处理 → 退出
5. 退出码 1；具体原因写入日志和 `data/login_results/<账号>.json`

### 运行中的风控处理（新策略）

- TFS `11000` / HTTP `920` / `921` / `Captcha by TFS` / `VERIFY by TFS`
  → 当前账号标记 `tfs_punish`，**本轮立即停止**；不换号、不重登、不自动打码
- 普通登录失效 → 最多尝试登录当前账号 1 次；仍失败则停止
- 默认关闭定时轮换（`VIP_ACCOUNT_ROTATE_SECONDS=0`）；如启用，只在品牌/分类边界换号
- 请求间隔 5–15 秒（对数正态）+ 8% 概率长停顿 25–75 秒
- 被风控账号在人工确认解封后，运行 `scripts/clear_account_risk.py --account <id>` 清除本地状态

> 为什么不再“换号硬闯”：日志显示三个账号曾在 6–10 秒内对同一 URL/参数依次重放，
> 并在 85 秒内连续强制登录三次。TFS 不需要任何浏览器检测，仅凭同 IP、同设备、
> 同请求就能把账号画成一张账号图。继续换号只会加速升级惩罚。

---

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VIP_AUTO_LOGIN` | `1` | 是否允许自动拉起浏览器登录；`0` 仅用现有 cookies |
| `VIP_ACCOUNTS_FILE` | `config/vip_accounts.json` | 账号池路径 |
| `VIP_ACCOUNT_STATE_FILE` | `config/vip_account_state.json` | 账号状态路径 |
| `VIP_ACCOUNT_ROTATE_SECONDS` | `0` | 定时轮换间隔；默认关闭，建议至少 14400 |
| `VIP_MIN_REQUEST_INTERVAL` / `VIP_MAX_REQUEST_INTERVAL` | `5` / `15` | 请求间隔（对数正态，秒） |
| `VIP_LONG_PAUSE_PROB` | `0.08` | 长停顿概率 |
| `VIP_LONG_PAUSE_MIN` / `VIP_LONG_PAUSE_MAX` | `25` / `75` | 长停顿范围（秒） |
| `VIP_CHUNK_SLEEP_MIN` / `VIP_CHUNK_SLEEP_MAX` | `1.0` / `2.0` | 页内每批商品请求之间的停顿（秒） |
| `VIP_PAGE_SLEEP_MIN` / `VIP_PAGE_SLEEP_MAX` | `0.8` / `1.5` | 每页完成后的停顿（秒） |
| `VIP_BRAND_SLEEP_MIN` / `VIP_BRAND_SLEEP_MAX` | `0.5` / `1.0` | 品牌/分类之间的停顿（秒） |
| `VIP_TFS_PUNISH_BLOCK_SECONDS` | `86400` | TFS 风控本地冷却（默认 24 小时，且不会自动解除） |
| `VIP_AUTO_UNBLOCK_TFS` | `0` | 是否允许 TFS 冷却到期自动解封（不建议） |
| `VIP_TFS_AUTO_RECOVER` | `0` | 是否恢复旧的“TFS 后换号/重登”逻辑（不建议） |
| `VIP_FORCE_RELOGIN_ON_ALL_BLOCKED` | `0` | 全部账号不可用时是否强制逐个重登（不建议） |
| `VIP_LOGIN_DAILY_LIMIT` | `1` | 每账号每日自动登录次数上限 |
| `VIP_LOGIN_GLOBAL_GAP_SECONDS` | `1800` | 两次登录（任意账号）之间的最小间隔 |
| `VIP_POST_LOGIN_GRACE_SECONDS` | `45` | 登录成功后停顿多久再做业务验证 |
| `VIP_ACCOUNT_MAX_WAIT_SECONDS` | `4200` | 普通冷却时的最长等待 |
| `VIP_LOGIN_TIMEOUT` | `600` | 单次登录脚本超时（秒） |
| `VIP_LOGIN_COOLDOWN` | `60` | 同一账号两次登录的最小间隔 |
| `VIP_LOGIN_FAILURE_WINDOW` / `VIP_LOGIN_FAILURE_LIMIT` | `3` / `2` | 最近 N 次登录失败 M 次则换号 |
| `VIP_RESUME` / `VIP_FORCE_RECRAWL` | `1` / `0` | 断点续爬 / 忽略进度全量重抓 |
| `VIP_HEADLESS` | `0` | 登录浏览器是否无头（**不建议**，有验证码/短信时必须保持有头） |
| `VIP_FORCE_CAPTCHA` | 空 | 强制验证码方案：`slider` / `click` |
| `VIP_LOGIN_MODE` | `auto` | `auto` / `manual`（手动登录，适合已风控账号） |
| `VIP_MANUAL_FALLBACK` | `0` | 自动登录失败后是否保留浏览器等待人工完成 |
| `VIP_MANUAL_LOGIN_TIMEOUT` | `900` | 手动登录最长等待秒数 |
| `VIP_CAPTCHA_MAX_ATTEMPTS` | `1` | 验证码尝试次数；默认失败即停 |
| `VIP_DEBUG_CAPTCHA` | `0` | 保存验证码调试图 |
| `VIP_WARMUP` | `1` | 登录前站点预热 |
| `VIP_WARMUP_MIN_SECONDS` / `VIP_WARMUP_MAX_SECONDS` | `30` / `90` | 普通预热时长 |
| `VIP_WARMUP_FIRST_RUN_MIN_SECONDS` / `VIP_WARMUP_FIRST_RUN_MAX_SECONDS` | `60` / `150` | 新 profile 首次预热时长 |
| `VIP_PROFILE_ROOT` | `data/profiles` | profile 根目录 |
| `VIP_PROFILE_LOCK_WAIT_SECONDS` | `30` | profile 锁等待 |
| `VIP_CHROME_CHANNEL` | `chrome` | Playwright 使用的浏览器通道 |
| `VIP_PROXY_MODE` | `account` | `account` 使用账号代理；`off` 关闭 |
| `VIP_HTTP_BACKEND` | `curl_cffi` | `curl_cffi` / `requests` |
| `VIP_IMPERSONATE` | `chrome` | curl_cffi 模拟目标 |
| `VIP_TRUST_ENV_PROXY` | `0` | 是否使用 shell 的 `HTTP_PROXY/HTTPS_PROXY`；默认关闭，避免浏览器直连而请求层走代理导致出口 IP 不一致 |
| `VIP_USERNAME` / `VIP_PASSWORD` / `VIP_ACCOUNT_ID` | 空 | 由主程序调用登录脚本时传入，一般无需手动设置 |
| `CHAOJIYING_USER` / `CHAOJIYING_PASSWORD` / `CHAOJIYING_SOFT_ID` | 空 | 超级鹰账号（点选验证码） |
| `MONGO_URI` / `MONGO_DB` | 见上文 | MongoDB 连接 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` / `REDIS_USERNAME` / `REDIS_PASSWORD` | `127.0.0.1:6379` db=1 | 可选：cookies 同步到 Redis（按账号 `vip:acc1:*` 等键） |

---

## 风控与隐蔽性（必读）

### 为什么三个账号会一起被风控

唯品会登录页加载的 `vfp` 设备指纹 SDK 会采集 canvas、WebGL、字体、屏幕/窗口几何、
时区、localStorage，以及鼠标/点击/输入/滚动等行为，并加密上报。旧版登录：

- 每次都用 `browser.new_context()`，**没有持久化 profile** → 每次登录都是「全新设备」；
- 三个账号共用同一台机器、同一出口 IP、同一套硬件指纹 → 设备画像完全相同；
- 登录后取数用 `requests`（OpenSSL + HTTP/1.1），默认 UA 却是 Edge，与登录的 Chrome 不一致；
- 被 TFS 后 6–10 秒内跨号重放同一请求、85 秒内连续强制登录三个账号。

结论：**不是某个 JS 补丁的问题，而是设备、IP、请求栈、行为节奏共同把三个号关联成一张账号图。**
`tfs_fp_token`/`mars_cid` 静态硬编码和「登录成功即认为可用」进一步放大了问题。

### 改登录能解决什么、不能解决什么

| 能降低再次被识别的概率 | 改登录也救不了 |
|---|---|
| 每账号持久化 profile，设备身份稳定 | 已经生效的 TFS 惩罚期（11000） |
| 预热 + 拟人鼠标/键盘/滚动 | 同一台机器的 canvas/WebGL/字体/屏幕哈希 |
| 登录入口自然、验证码单次不重试 | 已被标记的出口 IP 与历史请求记录 |
| 请求层 TLS/HTTP2/头/cookie 与浏览器一致 | 数据接口的高频/长期行为画像 |
| TFS/短信/核验识别后立即停 | 登录成功 ≠ TFS 信任（新 cookie 也可能立刻 11000） |

### 建议的处理顺序

1. **立刻停用三个已风控账号**：暂停 7–14 天（TFS punish 可能更久），期间不要每天试探登录；
   自动登录/打码只会把账号级 challenge 升级为更长期惩罚。
2. **新账号养号**：用独立设备/IP/profile 注册；先像普通用户一样浏览首页、类目、商品，
   每天 10–30 分钟，持续 3–7 天；不要一注册就 API 抓取。
3. **一账号一环境**：一账号一 profile + 一出口 IP（住宅/4G/5G，拒绝机房/免费/共享代理）；
   浏览器与 `requests`/`curl_cffi` 必须走同一个出口。做不到就同机只跑一个账号。
4. **首次登录人工完成**：`set VIP_LOGIN_MODE=manual` + `python vip_login.py`，
   在持久 profile 里完成登录/短信/扫码；之后 profile 会保留设备身份，不要删除。
5. **低频开始**：先用 5–15 秒间隔、每天 100–300 次请求观察 3–7 天，再逐步增加；
   保留长停顿和每日上限，夜间停跑。
6. **TFS 即停**：遇到 11000/920/921 不要换号硬闯；等冷却/换环境后，
   先手动登录验证，再运行 `scripts/clear_account_risk.py --account <id>` 清除本地状态。

### 不要做

- 不要伪造 `navigator.plugins` / `chrome.runtime` / `navigator.webdriver=undefined` /
  `permissions.query`——这些是明显的伪造痕迹，vfp 之外的通用检测也能识别。
- 不要随机伪造 canvas/WebGL/audio 噪声；同一 profile 每次会话自相矛盾，比不伪装更容易被识别。
- 不要每次登录新建 context、不要删除/重建 profile（等于换新设备）。
- 不要把 A 账号的 cookie/token/profile 给 B 账号用；不要硬编码 `tfs_fp_token`/`mars_cid`/`user_id`。
- 不要在 TFS 后 1.5–3 秒重试同一请求，或 10 秒内跨三个账号重放同一 URL。
- 不要用 headless 登录、bundled Chromium、固定 viewport（会让 `screen == viewport`、`outer == inner`）。
- 不要在 RDP 断开/锁屏/服务会话里跑有头 Chrome；visibility/GPU 状态会异常。

### 自检与恢复

```powershell
# 只检查环境，不访问唯品会
python scripts\check_env.py --account acc1

# 查看/清除本地 TFS 状态（不代表平台已解封）
python scripts\clear_account_risk.py --list
python scripts\clear_account_risk.py --account acc1
```

> 任何“改完立刻解封”的说法都不可信。风控是账号+设备+IP+行为的综合判定；
> 代码只能降低再次被识别的概率，不能撤销已经发生的惩罚。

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

## 吞吐

新版默认把「不被再次识别」放在吞吐之前：请求间隔 5–15 秒（对数正态）+ 8% 长停顿，
并关闭 30 分钟定时换号。按每页 120 条估算，单账号约为 **1,500 – 3,500 商品/小时**，
实际取决于账号权重、IP、接口响应和是否触发验证。

> 旧的 7,500–9,000 商品/小时是在 2–4 秒均匀间隔 + 三账号 30 分钟轮换下测得的，
> 也正是那套节奏让三个账号被关联。不要用提高频率来弥补账号损失。

---

## 安全说明

以下文件包含账号、密码或登录态，**默认已被 `.gitignore` 排除，请勿提交或外发**：

- `config/vip_accounts.json`（账号密码）
- `config/vip_account_state.json`（账号状态）
- `data/cookies/`（登录 cookies / storage_state）
- `data/profiles/`（**持久化 Chrome profile，含登录态/localStorage，切勿外发或备份到公共位置**）
- `data/login_results/`（登录状态与探针结果，不含 cookie 值）
- `logs/`、`data/`（运行日志与调试截图）

源码中的账密与打码平台凭据已改为**仅从环境变量读取**。若 cookies 泄露，请立即在唯品会修改密码使登录态失效。

---

## 常见问题

**Q：登录时一直提示「所有账号暂不可用」？**
A：新版默认 TFS 硬停，不再逐个强制重登。查看 `logs/` 和 `data/login_results/<账号>.json`：
若是 `tfs_punish`，说明账号在服务端惩罚期，换号/等解封后才能继续；
若是 `captcha_failed`，可用 `VIP_MANUAL_FALLBACK=1` 或 `VIP_LOGIN_MODE=manual` 人工完成一次。

**Q：登录显示成功，但接口马上 `code 11000 Forbidden by TFS`？**
A：登录成功不等于 TFS 信任。账号/设备/IP 已在风控画像里，新 cookie 也会被拒。
不要再连续重登或换号重放；先停用该账号，按「风控与隐蔽性」章节换环境或等解封。

**Q：怎么手动登录？**
A：`set VIP_LOGIN_MODE=manual` 后运行 `python vip_login.py`，在弹出的持久化 Chrome profile 里
完成账号密码/短信/扫码；成功后 cookies 会写入该账号的 `cookie_file`。之后不要删除
`data/profiles/<账号>`（删除等于换新设备）。

**Q：`curl_cffi` 没安装会怎样？**
A：`vip_http.py` 会自动回退 `requests`，功能不受影响，但 TLS/JA3 仍是 Python/OpenSSL，
与登录浏览器的 Chrome 指纹不一致，更容易被 TFS 关联。建议 `pip install curl_cffi`。

**Q：点选验证码报「未配置超级鹰账号」？**
A：设置 `CHAOJIYING_USER` / `CHAOJIYING_PASSWORD` / `CHAOJIYING_SOFT_ID` 后重试。

**Q：滑块验证码一直识别失败？**
A：调试图保存在 `data/captcha_debug_*.png`（背景、滑块、匹配位置可视化），可据此排查；也可用 `scripts/probe_slider.py` 单独测试（假账号，不影响真实账号）。

**Q：`onnxruntime` 导入崩溃？**
A：使用 `requirements.txt` 中固定的版本组合（`onnxruntime==1.17.3` + `numpy==1.26.4`）。
