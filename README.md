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
- **持久化设备身份**：每个账号一个独立的 CloakBrowser 持久化 profile（`data/profiles/<账号>`，内含 `.cloakbrowser-seed` 指纹种子），mars_cid、tfs_fp_token、localStorage、history 跨会话稳定；不再每次登录都变成「全新设备」
- **CloakBrowser stealth Chromium**：通过 `cloakbrowser.launch_persistent_context_async` 启动 CloakBrowser 专用 stealth Chromium（源码级指纹补丁，内部自动忽略 `--enable-automation`），不再依赖本机 Chrome，也不再手工拼 `--disable-blink-features=AutomationControlled` 等启动参数
- **拟人行为**：登录前首页/类目页预热、页面登录入口进入、随机滚动、验证码拟人点击；默认由 CloakBrowser `humanize`（preset=`careful`）接管鼠标轨迹，`VIP_CLOAK_HUMANIZE=0` 时才回退到项目自带的贝塞尔轨迹与对数正态键盘节奏
- **账号池**：按 `config/vip_accounts.json` 管理，独立 cookies / profile / 可选独立代理；默认**关闭**定时轮换（同机同 IP 下频繁换号会被关联）
- **启动取数验证**：登录后真调一次接口验证「能取到数据」；TFS 风控默认**硬停**，不自动换号
- **风控状态机**：登录结果写入 `data/login_results/<账号>.json`，区分 TFS punish / 强制短信 / 验证码失败 / 密码错误 / 超时；主程序按状态冷却，不再只凭 `exit 1` 猜原因
- **请求层一致性**：优先用 `curl_cffi impersonate="chrome"` 发请求（TLS/JA3、HTTP2、UA、`sec-ch-ua`、头顺序由 impersonate 负责），再补 `Accept-Language` / `Origin` / `Referer` / `Sec-Fetch-*`；缺失时自动回退 `requests`（回退路径才显式设置 UA/Client Hints）
- **断点续爬**：每页写入 `crawl_progress`，重启后从 `next_offset` 继续，商品 upsert 去重
- **频率控制**：默认 5–15 秒对数正态间隔（中位数 5 秒），8% 概率在间隔之外额外叠加 25–75 秒长停顿（单次理论最长约 90 秒）；不再使用均匀 2–4 秒的机器节奏

---

## 目录结构

```text
Antigravity-spider/
├─ vip_mongo_spider.py        # 主爬虫：账号池 / 风控状态机 / 断点续爬 / 写 MongoDB
├─ vip_login.py               # 统一登录：持久化 profile + 拟人行为 + 风控状态机
├─ vip_login_huadong.py       # 滑动验证码方案（本地识别 + 拟人拖动）
├─ vip_stealth.py             # 公共模块：CloakBrowser 启动（license/geoip/humanize）/ profile 锁 / 预热 / 拟人操作 / 状态识别 / 业务探针
├─ vip_http.py                # 公共模块：curl_cffi/requests、浏览器头、代理、Cookie 合并、TFS 分类
├─ chaojiying.py              # 超级鹰打码客户端（点选验证码）
├─ config/
│  ├─ vip_accounts.example.json  # 账号池配置示例（profile/proxy/locale/geoip/license 可选）
│  ├─ vip_accounts.json          # 本地账号池（含密码，已 gitignore）
│  └─ vip_account_state.json     # 运行状态：block_kind/登录历史/冷却（已 gitignore）
├─ data/                      # cookies、profile、截图、登录结果（已 gitignore）
│  ├─ cookies/                # 每个账号独立的 cookies / storage_state 快照
│  ├─ profiles/<账号>/        # 每个账号独立的 CloakBrowser 持久化 profile（设备身份 + 指纹种子）
│  └─ login_results/<账号>.json  # 登录状态/退出码/业务探针结果（不含 cookie 值）
├─ logs/                      # 运行日志 + login_<账号>_<时间>.log（已 gitignore）
├─ run/                       # 单实例锁 + profile 锁（已 gitignore）
├─ scripts/
│  ├─ check_env.py            # 环境自检：webdriver/plugins/TLS/代理出口（不访问唯品会）
│  ├─ clear_account_risk.py   # 人工清除 TFS/人工处理状态
│  ├─ migrate_beijing_time.py # 历史时间字段迁移（UTC→北京时间）
│  ├─ update_cookie.py        # 手动粘贴 Cookie 更新指定账号
│  ├─ probe_login_dom.py      # 登录页 DOM 结构探测（调试）
│  ├─ probe_slider.py         # 滑块验证码端到端测试（假账号；当前脚本仍引用已删除的 make_track，运行会报错，见 FAQ）
│  └─ start_after_acc3.ps1    # 等待 acc3 登录完成的辅助脚本
├─ 1.边缘算法.py / 2.图像差异比较.py   # ddddocr 识别方案学习示例
├─ run_spider.ps1             # PowerShell 前台启动
├─ requirements.txt
└─ README.md
```

---

## 安装

要求：Python 3.12、可用的 MongoDB。登录使用 CloakBrowser 的 stealth Chromium（`requirements.txt` 已包含 `cloakbrowser>=0.8.1`），首次启动会把浏览器内核下载到 `~/.cloakbrowser`，**不再需要本机安装 Chrome**。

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
> 登录使用 CloakBrowser 的 stealth Chromium 和每个账号独立的持久化 profile。首次登录会创建 `data/profiles/<账号>/`（其中 `.cloakbrowser-seed` 是指纹种子），**不要删除**（删除 = 换新设备）。
>
> **首次使用需授权**：运行 `cloakbrowser login` 领取/保存 key，或设置 `CLOAKBROWSER_LICENSE_KEY`（也会自动读取 `~/.cloakbrowser/license.key`）。免费 key 同一时间只允许 1 个浏览器会话；无 key 的登录子进程会直接报 `CloakBrowserLicenseError`（登录结果记为 `config_error`，退出码 2）。浏览器内核缓存在 `~/.cloakbrowser`，可用 `CLOAKBROWSER_CACHE_DIR` 覆盖。
>
> `playwright` 是 `cloakbrowser` 的传递依赖，`requirements.txt` 中的 `playwright>=1.53` 用于锁定兼容区间（`cloakbrowser 0.8.1` 要求 `<1.66`）。

滑块方案依赖 `ddddocr`/`opencv-python`；点选方案依赖超级鹰账号（见下方环境变量）。若启用 `VIP_CLOAK_GEOIP=1`，还需 `pip install "cloakbrowser[geoip]"`（安装 `geoip2`/`socksio`）。

---

## 配置

### 1. 账号池

复制示例并填入示例账号（可按需增删）：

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
      "geoip": false,
      "cloakbrowser_license_key": "",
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
      "locale": "zh-CN",
      "timezone": "Asia/Shanghai",
      "accept_language": "zh-CN,zh;q=0.9",
      "geoip": false,
      "cloakbrowser_license_key": "",
      "enabled": true
    }
  ]
}
```

- `cookie_file` 相对项目根目录，每个账号独立保存，互不覆盖
- `profile_dir` 每个账号独立的 CloakBrowser 持久化 profile；不填默认 `data/profiles/<id>`。删除 profile = 换新设备（指纹种子会重新生成）
- `proxy` 可填字符串（`socks5://host:port` 或 `http://user:pass@host:port`）或对象；**浏览器和取数请求共用同一个出口**
- `locale` / `timezone` / `accept_language` 应与代理出口地区一致（中国大陆住宅 IP → `zh-CN` / `Asia/Shanghai` / `zh-CN,zh;q=0.9`）
- `geoip` 可选：`true` 时允许 CloakBrowser 解析代理出口 IP（用于 WebRTC）。主程序总会注入非空 `locale`/`timezone`，因此它**不会**自动改时区/语言；并且当前 `load_accounts()` 尚未透传账号级 `geoip`，请优先使用环境变量 `VIP_CLOAK_GEOIP`
- `cloakbrowser_license_key` 可选：账号级 CloakBrowser 授权 key；不填则用 `CLOAKBROWSER_LICENSE_KEY` 或 `~/.cloakbrowser/license.key`（当前同样未透传，建议用环境变量）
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
   - 登录态过期 → 调 `vip_login.py` 登录（CloakBrowser 持久 profile + 预热 + humanize 拟人）→ 再验证
   - 登录/取数遇到 TFS → **默认硬停**，不再换号重放
4. 全部账号不可用但只是普通冷却 → 等待解封；TFS / 人工处理 → 退出
5. 任务失败退出码 1；单实例锁冲突退出码 2；登录脚本内部状态码 0/2/10–16 记录在 `data/login_results/<账号>.json`，具体原因写入日志

### 运行中的风控处理（新策略）

- TFS `11000` / HTTP `920` / `921` / `Captcha by TFS` / `VERIFY by TFS`
  → 当前账号标记 `tfs_punish`，**本轮立即停止**；不换号、不重登、不自动打码
- 普通登录失效 → 最多恢复 1 次：先尝试登录当前账号；仍失败且存在其他有有效 cookies 的账号时，会切换到备用账号继续（TFS 除外）
- 默认关闭定时轮换（`VIP_ACCOUNT_ROTATE_SECONDS=0`）；如启用，只在分类入口与品牌阶段入口检查（分页中途绝不换号；同一分类边界会重复检查一次，属幂等冗余）
- 请求间隔 5–15 秒（对数正态，中位数 5 秒）+ 8% 概率额外叠加 25–75 秒长停顿（单次理论最长约 90 秒）
- 被风控账号在人工确认解封后，运行 `scripts/clear_account_risk.py --account <id>` 清除本地状态

> 为什么不再“换号硬闯”：日志显示三个账号曾在 6–10 秒内对同一 URL/参数依次重放，
> 并在 85 秒内连续强制登录三次。TFS 不需要任何浏览器检测，仅凭同 IP、同设备、
> 同请求就能把账号画成一张账号图。继续换号只会加速升级惩罚。

---

## 间隔与节流参数

> 所有时间参数均可用环境变量覆盖；默认值来自当前代码，单位除注明外均为秒。

### 取数请求

| 参数 | 默认值 | 行为 |
|---|---|---|
| `VIP_MIN_REQUEST_INTERVAL` / `VIP_MAX_REQUEST_INTERVAL` | `5` / `15` | 对数正态（中位数 5、σ=0.55）生成目标间隔并夹到 [5,15]；按上次请求开始到本次的已过时间补 sleep；`VIP_MAX_REQUEST_INTERVAL<=0` 关闭全部请求节奏 |
| `VIP_LONG_PAUSE_PROB` | `0.08` | 每次请求 8% 概率在夹取后的间隔上**额外**叠加 25–75 秒，单次理论最长约 90 秒 |
| `VIP_LONG_PAUSE_MIN` / `VIP_LONG_PAUSE_MAX` | `25` / `75` | 长停顿范围 |
| `VIP_CHUNK_SLEEP_MIN` / `VIP_CHUNK_SLEEP_MAX` | `1.0` / `2.0` | 每批 50 个商品 ID 请求后的停顿 |
| `VIP_PAGE_SLEEP_MIN` / `VIP_PAGE_SLEEP_MAX` | `0.8` / `1.5` | 每页 120 条完成后的停顿 |
| `VIP_BRAND_SLEEP_MIN` / `VIP_BRAND_SLEEP_MAX` | `0.5` / `1.0` | 品牌/分类边界、跳过已完成品牌时的停顿 |

节奏计算：每个请求（含重试）先走 `pace_request()`；满页 120 条 = 1 次 `get_id` + 3 次 `get_products`，共 4 次请求。

### 重试与退避

| 场景 | 默认行为 |
|---|---|
| 单次请求 | 最多 3 次尝试，单次超时 20 秒 |
| 网络异常 | 重试前 3–8 秒 |
| HTTP 429 | 优先 `Retry-After`，缺失则 20–40 秒，最终夹到 5–120 秒；最后一次尝试也会先睡眠再退出 |
| 非 JSON / HTTP 非 200 / 返回格式异常 | 2–5 秒后重试 |
| 登录失效 | 最多恢复 1 次；TFS 默认直接硬停（不重试、不换号） |

### 登录节流

| 参数 | 默认值 | 行为 |
|---|---|---|
| `VIP_LOGIN_COOLDOWN` | `60` | 同一账号两次登录最小间隔 |
| `VIP_LOGIN_GLOBAL_GAP_SECONDS` | `1800` | 任意账号两次登录最小间隔；`force` 可绕过，但绕不过每日上限 |
| `VIP_LOGIN_DAILY_LIMIT` | `1` | 每账号每日自动登录上限，按北京时间日期计数 |
| `VIP_POST_LOGIN_GRACE_SECONDS` | `45` | 登录成功后先停顿再业务验证 |
| `VIP_LOGIN_TIMEOUT` | `600` | 登录子进程超时；超时后 `taskkill /F /T` 杀进程树并按网络错误冷却 1800 秒 |
| `VIP_LOGIN_WAIT_SECONDS` | `120` | 提交后等待强登录态 cookie（0.8 秒轮询） |
| `VIP_MANUAL_LOGIN_TIMEOUT` | `900` | 人工登录最长等待（1 秒轮询）；必须小于 `VIP_LOGIN_TIMEOUT`，否则会被主程序强杀 |
| `VIP_PROFILE_LOCK_WAIT_SECONDS` | `30` | 同一账号 profile 被占用时的等待（1 秒重试） |

### 账号冷却

| 状态 | 默认冷却 | 说明 |
|---|---|---|
| `tfs_punish` / `tfs_captcha` / `tfs_verify` | 24 小时 | 到期也不自动解除（`VIP_AUTO_UNBLOCK_TFS=0`） |
| `sms_required` | 7 天 | 需人工处理 |
| `needs_manual` | 24 小时 | 需人工登录 |
| `bad_credentials` | 7 天 | 账号或密码错误 |
| `captcha_failed` | 6 小时 | 验证码识别失败 |
| `timeout` / `network_error` | 30 分钟 | 登录超时/网络错误 |
| `failure` | 30 分钟 | 普通登录失败 |

`VIP_LOGIN_FAILURE_BLOCK_SECONDS`（默认 `600`）用于启动验证/恢复流程失败后的再次冷却，会把 `captcha_failed`、`timeout`、`failure` 等更长的冷却覆盖成 10 分钟；当前版本存在这个问题。`VIP_ACCOUNT_RECHECK_WAIT`（默认 `300`）是全部账号冷却时每轮重新检查的等待上限；`VIP_ACCOUNT_MAX_WAIT_SECONDS`（默认 `4200`）是累计上限，按 300 秒轮询粒度实际可到约 4500 秒。`VIP_ACCOUNT_ROTATE_SECONDS` 默认 `0`（关闭），开启后只在分类/品牌阶段入口检查，无候选时 60 秒后再查。

### 浏览器拟人 / 预热

| 参数 | 默认值 | 行为 |
|---|---|---|
| 预热总时长 | 新 profile 60–150；普通 30–90 | **是上限**：只访问首页 + 类目页，逛完即结束，实际通常十几秒 |
| `VIP_WARMUP` | `1` | 关预热设 `0` |
| 页内停顿 | 1.8–4.2 + 1.2–3.2 | 每页；滚动 1–3 次 |
| 鼠标移动（未 humanize 时） | 0.28–0.95 秒/次 | 12–60 步；长距离 35% 概率再停 40–120ms |
| 点击 | 70–220 / 55–150 / 120–380 ms | 移动前/按住/松开后 |
| 键盘 | 点击后 150–420ms；字符中位 0.11 秒（0.04–0.55）；4.5% 额外 0.3–0.9 秒 | `VIP_CLOAK_HUMANIZE=1` 时仍走原始 `keyboard.type` |
| `VIP_CLOAK_HUMANIZE` | `1` | 鼠标 move/click/dblclick 交给 CloakBrowser；`0/false/no` 才用项目自带贝塞尔 |
| `VIP_CLOAK_HUMAN_PRESET` | `careful` | `careful` 的键盘参数只在走 CloakBrowser 键盘时生效 |
| 滚动 | 1–3 次、±180–620px、间隔 280–900ms | 25% 概率移动鼠标 |

### 验证码

| 阶段 | 默认值 |
|---|---|
| 提交登录后确认验证码 | 固定 1.2 秒；轮询 25 秒（500ms） |
| 等待强登录态 | 120 秒（`VIP_LOGIN_WAIT_SECONDS`），0.8 秒轮询 |
| 滑动：等待控件/拼图/图片 | 20 / 30 / 60 秒；悬停后 300ms + 1200ms |
| 滑动拖动 | 探测 35–55px（4–8 步，每步 10–28ms）；主拖动每步 9–26ms；55% 过冲 2–6px；松手前 220–520ms |
| 滑动结果 | 等待 1.2–1.8 秒；失败刷新后每 1 秒轮询最多 15 秒（仅 `VIP_CAPTCHA_MAX_ATTEMPTS>1`） |
| 点选 | trigger/popup/图片/截图各 20/15/15/15 秒；每点 180/70/550ms；结束 1.8 秒 |
| `VIP_CAPTCHA_MAX_ATTEMPTS` | `1`（只作用于滑动；点选固定 1 次） |
| 人工兜底 | 900 秒（`VIP_MANUAL_LOGIN_TIMEOUT`），仅覆盖等待超时/缺少强登录态 |

> 吞吐换算见下文「吞吐」一节。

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
| `VIP_FORCE_RELOGIN_ON_ALL_BLOCKED` | `0` | 仅兼容保留：当前版本该开关未接入运行流程，请勿依赖 |
| `VIP_LOGIN_DAILY_LIMIT` | `1` | 每账号每日自动登录次数上限，按北京时间日期计数；`force=True` 也不能绕过 |
| `VIP_LOGIN_GLOBAL_GAP_SECONDS` | `1800` | 两次登录（任意账号）之间的最小间隔；`force=True` 可绕过，但绕不过每日上限 |
| `VIP_POST_LOGIN_GRACE_SECONDS` | `45` | 登录成功后停顿多久再做业务验证 |
| `VIP_LOGIN_TIMEOUT` | `600` | 单次登录脚本超时（秒）；必须大于“预热 + 验证码等待 + 登录等待 + 人工兜底”的总预算，否则人工登录会被强杀 |
| `VIP_LOGIN_COOLDOWN` | `60` | 同一账号两次登录的最小间隔 |
| `VIP_LOGIN_WAIT_SECONDS` | `120` | 提交登录后等待强登录态 cookie（`PASSPORT_ACCESS_TOKEN`/`VipLID`）的最长秒数，0.8 秒轮询 |
| `VIP_LOGIN_FAILURE_BLOCK_SECONDS` | `600` | 启动验证/恢复流程失败后的再次冷却；会覆盖更长的状态冷却（见“间隔与节流参数”） |
| `VIP_RISK_BLOCK_SECONDS` | `1800` | 旧 TFS 自动恢复路径的单次风控冷却（仅 `VIP_TFS_AUTO_RECOVER=1` 生效） |
| `VIP_TFS_RELOGIN_BLOCK_SECONDS` | `3600` | 旧路径：重登后仍 TFS 的冷却（仅 `VIP_TFS_AUTO_RECOVER=1` 生效） |
| `VIP_FORCE_REFRESH_COOLDOWN` | `600` | 旧路径：强制刷新 cookies 的最小间隔 |
| `VIP_TFS_SWITCH_THRESHOLD` | `2` | 旧路径：连续 TFS 达到该次数才换号 |
| `VIP_ACCOUNT_STICKY_SECONDS` | `120` | 旧路径：最近成功取数后的粘性窗口 |
| `VIP_ACCOUNT_RECHECK_WAIT` | `300` | 全部账号冷却时每轮重新检查的等待上限（秒，最少 5） |
| `VIP_ACCOUNT_MAX_WAIT_SECONDS` | `4200` | 普通冷却时的累计等待上限；按 300 秒轮询粒度实际最多约 4500 秒 |
| `VIP_ACCOUNT_RECHECK_ROUNDS` | `8` | 预留：代码只读取，未参与等待逻辑 |
| `VIP_LOGIN_FAILURE_WINDOW` / `VIP_LOGIN_FAILURE_LIMIT` | `3` / `2` | 最近 N 次登录失败 M 次则换号 |
| `VIP_RESUME` / `VIP_FORCE_RECRAWL` | `1` / `0` | 断点续爬 / 忽略进度全量重抓 |
| `VIP_SEED_FROM_DB` | `1` | 启动时若数据库已有该品牌商品数达到接口总数，直接标记完成并跳过 |
| `VIP_HEADLESS` | `0` | 登录浏览器是否无头（**不建议**，有验证码/短信时必须保持有头） |
| `VIP_FORCE_CAPTCHA` | 空 | 强制验证码方案：`slider` / `click` |
| `VIP_LOGIN_MODE` | `auto` | `auto` / `manual`（手动登录，适合已风控账号） |
| `VIP_MANUAL_FALLBACK` | `0` | 仅在“等待强登录态超时/缺少强登录态”时转人工；验证码失败、TFS、密码错误不会转人工 |
| `VIP_MANUAL_LOGIN_TIMEOUT` | `900` | 手动登录最长等待秒数 |
| `VIP_CAPTCHA_MAX_ATTEMPTS` | `1` | 滑动验证码最多尝试次数（点选固定 1 次）；默认失败即停 |
| `VIP_DEBUG_CAPTCHA` | `0` | 点选验证码保存带标注截图；滑动调试图不受该开关控制，始终写入 `data/` |
| `VIP_WARMUP` | `1` | 登录前站点预热 |
| `VIP_WARMUP_MIN_SECONDS` / `VIP_WARMUP_MAX_SECONDS` | `30` / `90` | 普通预热的**时长上限**；只访问首页 + 类目页，逛完即结束，实际通常十几秒 |
| `VIP_WARMUP_FIRST_RUN_MIN_SECONDS` / `VIP_WARMUP_FIRST_RUN_MAX_SECONDS` | `60` / `150` | 新 profile 首次预热的时长上限（同上，不是最短时长） |
| `VIP_PROFILE_ROOT` | `data/profiles` | profile 根目录 |
| `VIP_PROFILE_DIR` | 空 | 覆盖当前账号 profile 目录。主程序会按账号注入，**不要在系统环境全局设置**，否则所有账号共用一个 profile，且与按账号的 profile 锁不匹配 |
| `VIP_LOCALE` / `VIP_TIMEZONE` / `VIP_ACCEPT_LANGUAGE` | `zh-CN` / `Asia/Shanghai` / `zh-CN,zh;q=0.9` | 独立运行 `vip_login.py` 时使用；主程序按账号配置注入 |
| `VIP_ACCOUNT_PROXY` | 空 | 独立运行 `vip_login.py` 时的代理 JSON（主程序按账号生成） |
| `VIP_COOKIE_FILE` | `data/cookies/vip_cookies.json` | 独立登录的 cookies 输出路径；主程序按账号路径注入 |
| `VIP_STORAGE_FILE` | `data/cookies/vip_storage_state.json` | storage_state 输出路径；主程序按账号生成 `vip_storage_state_<id>.json` |
| `VIP_LOGIN_SCRIPT` | `vip_login.py` | 主程序调用的登录脚本路径 |
| `VIP_LOGIN_URL` | passport 登录页 | 登录入口点击失败时直接打开的地址 |
| `VIP_PROFILE_LOCK_WAIT_SECONDS` | `30` | profile 锁等待 |
| `CLOAKBROWSER_LICENSE_KEY` | 空（`cloakbrowser login` 或 `~/.cloakbrowser/license.key`） | CloakBrowser 授权密钥；免费 key 同一时间仅 1 个浏览器会话 |
| `CLOAKBROWSER_CACHE_DIR` | `~/.cloakbrowser` | 浏览器内核与 license 缓存目录（由 CloakBrowser 读取） |
| `CLOAKBROWSER_GEOIP_TIMEOUT_SECONDS` | `20` | GeoIP/出口 IP 解析超时（由 CloakBrowser 读取） |
| `VIP_CLOAK_HUMANIZE` | `1` | 启用 CloakBrowser 拟人交互层；仅 `0/false/no` 关闭 |
| `VIP_CLOAK_HUMAN_PRESET` | `careful` | CloakBrowser 拟人预设：`careful` / `default`，非法值回退 `careful` |
| `VIP_CLOAK_GEOIP` | `0` | 允许 CloakBrowser 解析代理出口 IP（用于 WebRTC）。主流程始终传入非空 `locale`/`timezone`，因此**不会**按出口自动改时区/语言；账号字段 `geoip` 当前也未透传 |
| `VIP_WINDOW_SIZE` | 空 | 传给 CloakBrowser 的 `--window-size`，如 `1600,900`；设置后不再自动最大化 |
| `VIP_PROXY_MODE` | `account` | `account` 使用账号代理；`off` 关闭 |
| `VIP_HTTP_BACKEND` | `curl_cffi` | `curl_cffi` / `requests` |
| `VIP_IMPERSONATE` | `chrome` | curl_cffi 模拟目标 |
| `VIP_TRUST_ENV_PROXY` | `0` | 是否使用 shell 的 `HTTP_PROXY/HTTPS_PROXY`；默认关闭，避免浏览器直连而请求层走代理导致出口 IP 不一致 |
| `VIP_USERNAME` / `VIP_PASSWORD` / `VIP_ACCOUNT_ID` | 空 | 由主程序调用登录脚本时自动传入；**单独运行 `vip_login.py`（含手动登录）必须手动设置**，另需 `VIP_COOKIE_FILE`/`VIP_PROFILE_DIR`（或账号代理） |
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
- 不要用 Playwright 官方下载的裸 Chromium 或本机 Chrome 替换 CloakBrowser；本项目使用 CloakBrowser 自带源码级补丁的 stealth Chromium。不要手动固定 viewport（本项目未传 viewport，CloakBrowser 会保持真实 `screen/inner/outer` 关系）。
- 不要用 headless 完成需要人工验证码/短信/扫码的登录；`VIP_HEADLESS` 保持 `0`。
- 不要在 RDP 断开/锁屏/服务会话里跑有头 CloakBrowser；visibility/GPU 状态会异常。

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
| `products` | 商品；按 `pid` + `category_id` + `brand_id` 复合唯一键 upsert，同一商品在不同分类/品牌下各存一条 |
| `brands` | 品牌 |
| `categories` | 分类树 |
| `crawl_progress` | 品牌级断点（`next_offset` / `status` / `goods_count`） |
| `scrape_runs` | 每次运行统计（商品数、页数、换号、重登、错误等） |

> 时间字段按**北京时间墙上时间**写入，`scrape_runs` / `crawl_progress` 带 `timezone=Asia/Shanghai` 标记；`scripts/migrate_beijing_time.py` 可迁移历史数据。

---

## 吞吐

按当前代码参数估算：每页 120 条 → 1 次 `get_id` + `ceil(120/50)=3` 次 `get_products`，共 4 次请求；每个请求平均约 11 秒（对数正态中位数 5 秒、上限 15 秒，8% 概率额外 25–75 秒），再加批间 3×1–2 秒、页后 0.8–1.5 秒，典型约 50–55 秒/页。单账号典型吞吐约 **7,800–8,600 商品/小时**；请求间隔贴近下限时理论可达约 15,000，长停顿密集或小品牌占比高时会明显低于 5,000。

> 每品牌还有 1 次总数请求（`get_goods_count`）和品牌间 0.5–1 秒停顿，品牌越小，固定开销占比越高。
> 旧的 7,500–9,000 商品/小时是在 2–4 秒均匀间隔 + 三账号 30 分钟轮换下测得的，也正是那套节奏让三个账号被关联。不要用提高频率来弥补账号损失。

---

## 安全说明

以下文件包含账号、密码或登录态，**默认已被 `.gitignore` 排除，请勿提交或外发**：

- `config/vip_accounts.json`（账号密码）
- `config/vip_account_state.json`（账号状态）
- `data/cookies/`（登录 cookies / storage_state）
- `data/profiles/`（**CloakBrowser 持久化 profile，含登录态/localStorage/指纹种子，切勿外发或备份到公共位置**）
- `data/login_results/`（登录状态与探针结果，不含 cookie 值）
- `logs/`、`data/`（运行日志与调试截图）

源码中的账密与打码平台凭据已改为**仅从环境变量读取**。若 cookies 泄露，请立即在唯品会修改密码使登录态失效。

---

## 常见问题

**Q：登录时一直提示「所有账号暂不可用」？**
A：新版默认 TFS 硬停，不再逐个强制重登。查看 `logs/` 和 `data/login_results/<账号>.json`：
若是 `tfs_punish`，说明账号在服务端惩罚期，换号/等解封后才能继续；
若是 `captcha_failed`，`VIP_MANUAL_FALLBACK=1` 不会在验证码失败时转人工（它只覆盖“等待登录超时/缺少强登录态”），请改用 `VIP_LOGIN_MODE=manual` 手动完成一次，或调大 `VIP_CAPTCHA_MAX_ATTEMPTS` 后重试。

**Q：登录显示成功，但接口马上 `code 11000 Forbidden by TFS`？**
A：登录成功不等于 TFS 信任。账号/设备/IP 已在风控画像里，新 cookie 也会被拒。
不要再连续重登或换号重放；先停用该账号，按「风控与隐蔽性」章节换环境或等解封。

**Q：怎么手动登录？**
A：PowerShell 下设置 `$env:VIP_LOGIN_MODE='manual'`，并设置 `VIP_USERNAME`、`VIP_PASSWORD`、`VIP_ACCOUNT_ID`、`VIP_COOKIE_FILE`（单独运行 `vip_login.py` 不会读取 `config/vip_accounts.json`），再运行 `.\.venv\Scripts\python.exe vip_login.py`；或在主程序上设置 `$env:VIP_LOGIN_MODE='manual'`，由主程序按账号透传。在弹出的 CloakBrowser 窗口里完成账号密码/短信/扫码；成功后 cookies 会写入该账号的 `cookie_file`。之后不要删除 `data/profiles/<账号>`（删除等于换新设备）。

**Q：启动报 `CloakBrowserLicenseError` / `license key is invalid/expired/missing` / `session limit reached`？**
A：CloakBrowser 需要授权：运行 `cloakbrowser login` 领取免费 key（或 `cloakbrowser login <key>` 保存），或设置 `CLOAKBROWSER_LICENSE_KEY`（也支持 `~/.cloakbrowser/license.key`）。免费 key 同一时间只允许 1 个浏览器会话，多账号请串行登录并在结束时关闭上下文。登录脚本会把该错误记为 `config_error`（退出码 2），不会按账号失败冷却；`scripts/probe_*`、`check_env.py`、`vip_login_huadong.py` 没有捕获这个异常，会直接打印 traceback。

**Q：开启 `VIP_CLOAK_GEOIP=1` 后启动变慢或报 `geoip2` 缺失？**
A：`geoip` 需要 `pip install "cloakbrowser[geoip]"`（安装 `geoip2`/`socksio`）。当前登录链路总会传入非空 `locale`/`timezone`，`geoip` 只会解析代理出口 IP（用于 WebRTC，最长等 `CLOAKBROWSER_GEOIP_TIMEOUT_SECONDS`，默认 20 秒），不会自动改时区/语言。SOCKS5 代理缺少 `socksio` 时出口 IP 解析会记一条 warning 并返回 None，不中断登录。

**Q：拟人轨迹/键盘节奏和以前不一样？**
A：`VIP_CLOAK_HUMANIZE=1`（默认）时，`page.mouse.move` 由 CloakBrowser 的拟人引擎接管（Fitts 轨迹），项目自带的贝塞尔轨迹只在 `VIP_CLOAK_HUMANIZE=0` 时使用。CloakBrowser 只接管 `Mouse.move/click/dblclick` 与 `Keyboard.type`，`wheel/down/up` 仍是原生调用；`vip_stealth.human_type` 仍用原始 `keyboard.type` 逐字符输入，所以 `careful` 预设的键盘错误模拟不会作用于它（避免账号被锁）。

**Q：从旧版本（本机 Chrome + channel=chrome）升级后报错？**
A：1) 重新 `pip install -r requirements.txt`（含 `cloakbrowser>=0.8.1`，并确认 `playwright>=1.53,<1.66`）；2) 运行 `cloakbrowser login` 授权；3) 确认不再设置已废弃的 `VIP_CHROME_CHANNEL`；4) 旧 profile 目录仍可作为 `user_data_dir` 使用，但 CloakBrowser 会写入 `.cloakbrowser-seed`，首次迁移后设备画像会变化，不要把它当成迁移前的同一设备；5) 独立脚本请改用 `vip_stealth.launch_cloak_browser()`，登录链路已不再使用 `async_playwright()`。

**Q：`curl_cffi` 没安装会怎样？**
A：`vip_http.py` 会自动回退 `requests`，功能不受影响，但 TLS/JA3 仍是 Python/OpenSSL，
与登录浏览器的 CloakBrowser（Chromium）指纹不一致，更容易被 TFS 关联。建议 `pip install curl_cffi`。

**Q：点选验证码报「未配置超级鹰账号」？**
A：设置 `CHAOJIYING_USER` / `CHAOJIYING_PASSWORD` / `CHAOJIYING_SOFT_ID` 后重试。

**Q：滑块验证码一直识别失败？**
A：滑动调试图固定写入 `data/captcha_debug_piece_raw.png`、`captcha_debug_bg.png`、`captcha_debug_piece_crop.png`、`captcha_debug_match.png`（不受 `VIP_DEBUG_CAPTCHA` 控制）；点选调试图在 `data/screenshots/captcha_with_rule.png`（需 `VIP_DEBUG_CAPTCHA=1`）。`scripts/probe_slider.py` 当前仍调用已删除的 `make_track`，运行会 `AttributeError`，修复前请用 `python vip_login_huadong.py`（假账号端到端滑块测试）或主流程排障。

**Q：`onnxruntime` 导入崩溃？**
A：使用 `requirements.txt` 中固定的版本组合（`onnxruntime==1.17.3` + `numpy==1.26.4`）。
