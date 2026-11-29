# 水表鸡 · WT Insights —《战争雷霆》多语言逐车战绩站与实时查水表套件

简体中文 · [English](README.en.md) · [Русский](README.ru.md)

![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)
![Python: 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)
![Stack: FastAPI + SQLite](https://img.shields.io/badge/Server-FastAPI%20%2B%20SQLite-199e70.svg)
![Companion: Windows + RapidOCR](https://img.shields.io/badge/Companion-Windows%20%2B%20RapidOCR-d95926.svg)
![Languages: 中文 | EN | RU](https://img.shields.io/badge/i18n-%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87%20%7C%20EN%20%7C%20RU-6c5ce7.svg)

**水表鸡（WT Insights）**是一套面向《战争雷霆》（*War Thunder*）玩家与联队的**自部署战绩分析站 + Windows 实时对局查水表套件**。

服务端通过游戏客户端协议直接拉取并解码玩家数据，无需抓取第三方战绩网站，即可按街机（AB）、历史（RB）和全真（SB）模式展示逐车出击、胜负、击杀、银狮、经验与改装精英进度，提供 **BR × 国系热力图**、**胜率历史趋势**、**玩家对比**与**站内载具排行**。配合 Windows 端的 **Companion** 配套程序，在对局中按住 `Tab` 即可本地 OCR 识别计分板，并通过 SSE 在浏览器里实时查看双方玩家历史战绩与相对威胁分档。

**快速导航**：[核心特性](#核心特性) · [界面与功能展示](#界面与功能展示) · [架构与工作原理](#架构与工作原理) · [使用网站](#使用网站) · [启动服务端](#启动服务端) · [安装 Windows Companion](#安装-windows-companion) · [权限和隐私](#权限和隐私) · [故障排查](#故障排查) · [测试与目录](#测试与目录) · [开源许可](#开源许可)

---

## 核心特性

| 模块 | 能力说明 |
| --- | --- |
| **直连后端与本地缓存** | 通过游戏客户端协议获取并解码 FAT BLK 二进制数据；账号池负责限速、令牌续期与失败隔离，SQLite 持久化存储时间序列快照（默认 6 小时保鲜期 + 后台分批刷新）。 |
| **多维逐车战绩分析** | 玩家总览含 AB / RB / SB 三模式战力卡、兵种战力、各系拥有与精英率、主力载具及历史胜率折线图；支持 **BR × 国系热力图**（K/D、胜率、场次、K/R）与多维逐车筛选排序。 |
| **实时对局查水表** | Windows Companion 轮询游戏本机 `127.0.0.1:8111` 自动检测开局和结束；按住 `Tab` 使用本机 RapidOCR（或 JSON 文件 / 数字 ID 模式）抓取双方名单，经 HTTPS 上报后通过 SSE 推送至实时战况页。 |
| **玩家对比与站内排行** | `/compare` 按模式逐项对照两位玩家战绩差值并列出共同使用过的载具；`/leaderboard` 支持按模式、载具与最低出击门槛生成站内榜单。 |
| **三语原生与深浅主题** | 网站与 Companion 本机面板均完整支持**简体中文、英语和俄语**（页面切换 / `?lang=zh-CN\|en\|ru` / `WT_COMPANION_LANG`），支持深色优先与浅色主题一键切换。 |
| **细粒度权限与隐私边界** | 支持邀请码注册、Argon2 密码哈希、独立可撤销的设备令牌（`wtd_`）及实时对局可见性上锁（`members` / `private`）；日常实时流程**仅上传名单与状态，不上传任何截图像素**。 |

---

## 界面与功能展示

> 以下展示图均采集自本地运行的演示实例，图中的玩家昵称、联队、ID 与战绩均为**虚构测试数据**，不包含任何真实玩家或线上实例信息。

### 1. 实时对局战况面板（`/live`）

进入对局后，Companion 自动检测开局并识别计分板名单，服务端按所选战斗类型与模式汇总双方历史数据并计算 `S / A / B / C` 相对分档，浏览器通过 SSE 实时刷新进度条、双队指标与统一排序；房主可随时将对局切换为仅自己可见，服务端也预留了可选的 AI 战局简报区。

![实时对局战况面板](docs/images/live-match-dashboard.png)

### 2. 玩家总览与胜率趋势（`/p/<userid>`）

集中呈现玩家在街机（AB）、历史（RB）、全真（SB）三个模式的胜率、K/D、K/R 与出击占比，并排展示兵种战力、各系拥有量与精英率、主力载具卡片，以及随多轮快照自动累积的内联 SVG 胜率趋势折线图。

![玩家总览与胜率趋势](docs/images/player-overview.png)

### 3. BR × 国系战绩热力图（`/p/<userid>#heatmap`）

按游戏内 ±1.0 匹配池对应的 BR 分档与科技树国系聚合数据，一键切换 **K/D**、**胜率**（以 50% 为中性点的双色分歧色阶）、**场次**与 **K/R**，并可切换 AB / RB / SB 模式，一眼定位玩家在不同权重与国系的优势区间和短板区间。

![BR × 国系战绩热力图](docs/images/player-heatmap.png)

### 4. 逐车战绩明细与多维筛选（`/p/<userid>#vehicles`）

支持按关键词搜索载具中英俄名称或内部键，展开多维筛选抽屉按**模式、兵种、科技等级、国籍**组合过滤，点击任意表头即可按任务数、出击数、胜率、击杀、K/D、K/R 或银狮收益即时排序与分页浏览。

![逐车战绩明细与多维筛选](docs/images/player-vehicles.png)

### 5. 双人战绩对比与共同载具（`/compare`）

输入两位玩家的数字 ID，自动按模式逐项计算胜率、出击、K/D、击杀与死亡差值并高亮优劣，下方同步列出双方都使用过的共同载具并排数据，方便车队复盘与载具表现横向对比。

![双人战绩对比与共同载具](docs/images/player-compare.png)

### 6. Windows Companion 本机诊断与 OCR 设置面板

Companion 启动后仅在 `127.0.0.1` 回环地址提供本机控制台，实时显示 `8111` 遥测连通性、计分板已识别人数与服务端上报状态，一键直达当前实时对局页；同时展示当前生效的分辨率、缩放档位与快捷键配置，支持在网页中直接保存下次启动的 OCR 覆盖设置及切换三语界面。

![Windows Companion 本机诊断与 OCR 设置面板](docs/images/companion-dashboard.png)

---

## 架构与工作原理

![水表鸡 · WT Insights 系统双链路工作流架构](docs/images/architecture-overview.png)

### 逐车战绩

1. 输入数字玩家 ID 可直接打开对应资料页。按昵称搜索会先查 SQLite，登录且具有抓取权限时还会向上游查询候选玩家。
2. 服务端从账号池借用可用账号，获取或复用上游令牌。登录全程校验 TLS 证书。账号池控制全局和单号请求间隔，在令牌临近过期时自动刷新，多次连续失败的账号会暂时退出轮换。
3. 战绩数据由 Gaijin 的《战争雷霆》客户端后端返回。项目使用游戏客户端协议，能否抓取取决于上游协议、登录状态和限流，网站及 Companion 无需从第三方战绩站抓数据。
4. 解码器将 FAT BLK 二进制还原为嵌套数据块，从 `userstat/<mode>/total/<vehicle>` 提取逐车战绩，并读取玩家资料与改装记录。模式键 `arcade`、`historical` 和 `simulation` 分别对应街机、历史和全真模式。
5. 导入层把记录规范化后批量写入 SQLite，并保存时间序列快照。资料页、对比页、图表和排行榜均直接读取本地缓存。默认 6 小时后视为过期，由后台任务按批次刷新，单次请求失败时已有快照仍可正常展示。

排行榜只计算本站数据库里已有的玩家；历史趋势从实例开始采集多轮快照后逐步累积。可选的载具目录用于把内部载具键补全为多语显示名、国家、兵种、等级和各模式战斗评级（BR）。FAT BLK 解码参考 [wt_blk](https://github.com/Warthunder-Open-Source-Foundation/wt_blk) 的格式说明，整体思路参考了 [thunderinsights](https://github.com/djandDK/thunderinsights) 的设计。

### 实时对局

```text
Windows 上运行的游戏
  → Companion 轮询本机 127.0.0.1:8111，判定对局开始和结束
  → 本地 JSON 或计分板 OCR 提供双方名单
  → 凭设备令牌（wtd_）通过 HTTPS 上报实时对局 API
  → 服务端解析玩家 ID、按需补抓缓存并计算相对分档
  → 已登录浏览器通过 SSE（服务端推送事件）实时接收更新
```

本机 `8111` 端口提供对局检测信号，双方名单由独立来源生成。检测器使用连续正信号及离场宽限时间平滑处理重生等短暂中断。带有效数字 ID 的名单行可直接查战绩；昵称模式则先查本地缓存，再将上游前缀搜索候选与规范化昵称匹配，未找到或存在歧义的行会在面板中明确标注状态。

实时面板根据所选战斗类型和模式，将历史统计汇总成启发式估计分和 `S / A / B / C` 分档，数据不足的玩家会显示为等待或不可用。需要说明的是，分档仅反映历史统计记录，无法推断玩家当前所开载具、战术角色或本局实际发挥。实时面板可完全独立于 AI 服务运行；`app/ai/` 另提供版本化提示词、结构化输出校验及兼容 OpenAI 接口的可选模块，接入模型前请先明确发送的数据范围与服务端配置。

### 多语言支持

站点和 Companion 本机面板均支持简体中文、英语和俄语。可在各自页面右上角直接切换，也可在地址后附加 `?lang=zh-CN`、`?lang=en` 或 `?lang=ru`。站点首次访问时参考浏览器语言偏好，之后通过 Cookie 记住选择；Companion 启动器和命令行帮助也可通过环境变量 `WT_COMPANION_LANG` 指定语言。玩家昵称保留原样，载具显示名取决于是否应用了载具目录。

---

## 使用网站

- **战绩查询与详情（`/`、`/p/<userid>`）**：首页支持按昵称或数字 ID 查询。玩家详情页可在「总览 / 热力图 / 载具」三块视图间切换，逐车表支持按模式、兵种、等级与国籍筛选并点击表头排序。BR 热力图需要已应用的载具目录。胜率按 `胜场 ÷ 任务数（胜场 + 败场）` 计算，出击数因单局可多次重生而可能大于任务数。
- **玩家对比（`/compare`）**：输入两位玩家的数字 ID，按模式查看各项指标差值，并对比双方都使用过的共同载具。
- **站内排行（`/leaderboard`）**：选择游戏模式，设置最低出击门槛，也可按指定载具筛选；排行仅统计本站数据库已收录的玩家。
- **实时对局与账号管理（`/live`、`/account`）**：在 `/live` 浏览当前有权查看的进行中对局；在 `/account` 管理个人配额、邀请码（管理员）、设备令牌与历史对局记录。

---

## 启动服务端

服务端使用 Python 3.12、FastAPI、Uvicorn 和 SQLite。实时队列与限速状态驻留在进程内存中，请确保每个实例运行**单个 Uvicorn worker**，并将数据目录放在持久化存储上。

```bash
git clone https://github.com/kakusantesu-boop/wt-insights.git
cd wt-insights
```

### 本机开发

在项目根目录执行下列命令，即可启动一个空站点：

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py init-db
python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8010 --workers 1
```

Windows PowerShell 可用 `py -3.12 -m venv .venv` 创建环境，随后通过 `& .\.venv\Scripts\python.exe` 执行上述命令。浏览器打开 `http://127.0.0.1:8010/`，访问 `/api/health` 检查服务健康状态。空站点可以先不配置上游账号；如需测试账号登录功能，请在启动前将下文的 `WT_ADMIN_USER` 和 `WT_ADMIN_PASSWORD` 导出到当前服务进程环境（直接运行 Uvicorn 不会自动读取 Compose 的 `.env`）。通过本机 HTTP 测试登录时，在启动前设置 `WT_INSECURE_COOKIES=1`，且仅监听回环地址；正式部署务必使用 HTTPS 和默认安全 Cookie。

### Docker Compose 部署

1. 将 [accounts.yaml.example](accounts.yaml.example) 复制为 `accounts.yaml`。需要在线抓取时，填写你有权使用的游戏账号。客户端协议登录需要从上游登录响应获取 JWT，无法完成交互式双因素验证，请务必继续为主账号保留双因素保护。若仅用于展示已有数据库，可将文件内容设为 `accounts: []`。
2. 首次启动前，在受保护的部署 `.env` 中设置 `WT_ADMIN_USER` 和 `WT_ADMIN_PASSWORD`，并为此站点使用独立密码。数据库中不存在同名账号时服务会自动创建管理员；账号已存在后，修改环境变量不会重置其密码。请替换下方示例值后再启动：

   ```dotenv
   WT_ADMIN_USER=site_admin
   WT_ADMIN_PASSWORD=replace-with-a-unique-password
   ```

3. 构建并启动服务，检查回环端口：

   ```bash
   docker compose up -d --build
   curl --fail http://127.0.0.1:8010/api/health
   docker compose logs --tail=100 api
   ```

4. 将反向代理指向 `127.0.0.1:8010`，配置自己的域名和 HTTPS。使用 Caddy 时可参考 [deploy/Caddyfile.wt](deploy/Caddyfile.wt)，将上游端口改为实际端口并保持 SSE 响应即时转发（不缓冲）。Uvicorn 端口继续只监听回环地址。
5. 访问 `/login` 以管理员身份登录，在 `/account` 创建一次性邀请码供普通用户在 `/register` 注册。每台 Companion 的设备令牌也可在 `/account` 单独签发和撤销，明文仅展示一次。

Compose 将 `./data` 挂载为 SQLite 与载具目录的持久化存储，并以只读方式挂载 `./accounts.yaml`。也可按自己的服务用户、项目目录和环境文件改写 [systemd 单元](deploy/wt-insights.service)。应用启动配置与反向代理必须使用一致的上游端口。

| 变量 | 作用 |
| --- | --- |
| `WT_DB` | 直接安装时的 SQLite 路径，默认 `data/wt.sqlite3` |
| `ACCOUNTS_FILE` | 游戏账号配置文件，默认 `accounts.yaml` |
| `WT_TTL_HOURS` | 缓存新鲜期，默认 6 小时 |
| `WT_DAILY_QUOTA` | 新注册普通用户的每日抓取配额 |
| `WT_LIVE_RETENTION_DAYS` | 已结束或失去心跳的实时对局保留天数，默认 7 天 |
| `WT_LOOKUP_API_KEYS` | 独立批量查询 API 可选的客户端令牌 |
| `API_PORT` | Docker Compose 的主机回环端口，默认 8010 |

环境变量需传入服务进程。使用 Compose 时以 [docker-compose.yml](docker-compose.yml) 已声明的变量为准，其他变量可按需加入环境配置。站点账号与上游游戏账号完全独立，实时对局上报需要专用设备令牌。

### 导入、刷新和备份

管理命令应连接与服务端相同的数据库。下面的 `123456` 为示例 ID，请替换为有权查询的玩家 ID：

```bash
python manage.py fetch 123456
python manage.py stats
python manage.py refresh --limit 40
python tools/build_catalog.py --download
python manage.py apply-catalog
python backup.py --keep 14
```

`python fetch.py 123456 --top 20` 可直接输出逐车战绩表而不写入数据库；`python manage.py import-sample <本地文件>` 可导入已有的 FAT BLK 响应文件。目录构建脚本下载外部载具数据并写入 `data/vehicles.json`，导入玩家后运行 `apply-catalog` 即可为 SQLite 中已有载具补齐多语名称、等级、兵种与各模式 BR。备份使用 SQLite 在线备份接口并包含运行数据，请妥善限制备份文件访问权限并在测试实例上验证恢复流程。

---

## 安装 Windows Companion

1. 登录站点并进入 `/account`，创建一个以 `wtd_` 开头的设备令牌并妥善复制。令牌丢失或疑似泄露时可随时在同一页面撤销。
2. 在项目根目录打开 PowerShell。复制示例配置后，将 `companion.yaml` 中的 `server.base_url` 改为你部署的 HTTPS 站点地址（本机联调支持 `http://127.0.0.1:8010`）。
3. 建议先用文件名单模式跑通链路：将 `roster.json` 中的示例名字替换为同意参与测试的玩家名，进入对局后更新该文件，程序会通过文件更新时间区分当前对局和上一局名单。

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements-client.txt
Copy-Item companion.yaml.example companion.yaml
Copy-Item roster.example.json roster.json
$env:WT_COMPANION_TOKEN = 'replace-with-your-device-token'
$env:WT_COMPANION_LANG = 'zh-CN'
& .\.venv\Scripts\python.exe -m companion validate-roster roster.json
& .\.venv\Scripts\python.exe -m companion probe
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

启动后默认会自动打开本机设置与诊断面板；如未自动打开，可查看终端输出的回环地址。进入对局待检测成功后，即可从本机面板一键打开服务器上的实时对局页（浏览器需已登录对应站点）。通过本机面板保存的设置会覆盖 YAML 中的 OCR 选项，`reset-local-settings` 子命令可清除这些覆盖项。

### 启用计分板 OCR

在 Windows 游戏电脑上安装 OCR 依赖，将 `companion.yaml` 中的 `roster.provider` 改为 `ocr`，并在 `roster.ocr.battle` 中将 `domain` 设为 `air`、`ground` 或 `naval`，将 `mode` 设为 `arcade`、`historical` 或 `simulation`（`8111` 信号无法可靠区分战斗模式，请按实际玩法填写）。若使用打包好的 Windows 分发版，请同样核对配置中的站点地址，并通过启动器配置设备令牌和依赖。

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt
& .\.venv\Scripts\python.exe -m companion validate-ocr --config companion.yaml
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

- **自动适配布局**：建议先保持显示器、分辨率、界面缩放和校准档位为自动。仓库内置的参考布局对应 2560×1600 下的 75% 和 100% 缩放，其他分辨率会在识别框全部落入屏幕内时自动派生坐标，建议在实际显示器和游戏界面上核对一次。
- **对局中触发抓取**：进入对局后保持游戏窗口位于前台并覆盖整块物理显示器，按住配置的计分板键（默认 **Tab**）。满足条件时，程序只抓取覆盖昵称识别框的最小矩形并对候选布局评分，待连续多帧读数稳定后提交名单；松开按键仍保留最近一份已确认名单。
- **数字 ID 模式**：如果游戏计分板开启了显示玩家数字 ID，可启用 `roster.ocr.scoreboard_shows_userid`。已确认的 ID 会直接跳过昵称搜索，难以辨认的行则自动回退按昵称查找。
- **手工校准**：可从 [ocr-calibration.example.yaml](ocr-calibration.example.yaml) 出发逐行核对归一化坐标，检查通过后设置 `calibrated: true` 并将 `roster.ocr.calibration_file` 指向校准文件。如需主动截取校准图，可在显示计分板时执行下列命令——注意该命令会**保存整块所选显示器**画面，截取前请关闭私人窗口与通知：

```powershell
& .\.venv\Scripts\python.exe -m companion capture-scoreboard --monitor 1 --output data/ocr-recordings/scoreboard.png --confirm-private-screen
```

参考几何说明见 [calibrations/scoreboard-2560x1600-validation.md](calibrations/scoreboard-2560x1600-validation.md)。Windows 分发包构建脚本为 [packaging/build_package.py](packaging/build_package.py)（构建环境需具备 PyInstaller 及拉丁/西里尔字母 RapidOCR 模型）。分发包内同步附带[简体中文](packaging/使用教程.txt)、[英语](packaging/Guide.en.txt)和[俄语](packaging/Guide.ru.txt)使用教程。

---

## 权限和隐私

- **站点访问与凭据安全**：访客可浏览已缓存战绩；通过网站新增或刷新战绩使用登录账号的抓取权限与每日配额。Companion 实时对局与私有批量查询经设备令牌触发的上游抓取同样计入令牌所属用户的每日配额（管理员不计；昵称解析只在仍有配额时进行，不单独扣次）。登录与注册按来源 IP 限速，密码哈希限制并发。站点密码使用 Argon2 哈希，会话与设备令牌在数据库中均只保存哈希，登录会话记录 IP 与浏览器 User-Agent。
- **实时对局可见性**：每场实时对局归属于签发设备令牌的站点用户。默认可见性为 `members`（所有已登录成员可见并可进入），房主可一键切换为 `private`（仅房主可见）。打开分享链接仍需登录并满足可见性规则，上报 API 则独立使用设备令牌鉴权。
- **实时数据上传边界**：服务端仅接收双方名单、昵称或数字 ID、阵营、行号、识别置信度、战斗类型与模式、可用地图名、客户端版本、本机设备标识及简化后的检测信号。**日常实时流程不上传截图像素、屏幕坐标、分辨率或 8111 原始响应，也不保存 OCR 实时帧。**主动截取的校准图、录制文件与本机状态文件请妥善保存在私有位置。
- **独立私有批量查询 API**：与实时对局 API 完全隔离。调用方持 Bearer 令牌提交统计范围和昵称批次、轮询结果并在完成后删除任务，请求体不包含阵营、地图、设备或截图字段。详见 [私有批量查询 API](docs/private-lookup-api.md)。
- **发布前保密与合规提醒**：真实的 `.env`、`accounts.yaml`、`companion.yaml`、`token.txt`、数据库、原始样本、日志和备份切勿纳入公开发布范围（Windows 启动器可能将设备令牌保存至 `token.txt`）。向多人开放前请设置好日志与备份的权限及保留周期；启用上游协议调用或分发计分板工具前，请核查游戏与服务的现行使用规则。

---

## 故障排查

| 现象 | 检查方法 |
| --- | --- |
| 网站能打开，但查不到玩家资料 | 确认已使用具有抓取权限的账号登录，检查上游账号是否启用，并核对完整昵称或数字 ID。 |
| 本机登录后又跳回登录页 | 确认管理员/用户账号已创建；本机 HTTP 开发检查 `WT_INSECURE_COOKIES=1`，正式环境检查 HTTPS 与安全 Cookie。 |
| `probe` 显示游戏离线 | 确认游戏与 Companion 运行在同一台 Windows 电脑上，并进入一场对局后再试；`8111` 端口需留在游戏本机。 |
| 已检测到对局，但名单一直为空 | 文件模式检查 `roster.json` 是否在本局更新；OCR 模式核对前台窗口、计分板快捷键、显示器编号、布局与 OCR 依赖。 |
| Companion 上报返回 HTTP 401 | 检查当前进程的 `WT_COMPANION_TOKEN`、配置的站点地址以及该设备令牌是否已被撤销。 |
| 看不到实时页或数据更新延迟 | 登录对应站点并确认会话可见性，确保反向代理对 SSE 关闭响应缓冲，且服务端只运行单个 Uvicorn worker。 |
| 载具显示内部键或没有胜率趋势 | 运行 `tools/build_catalog.py` 与 `manage.py apply-catalog` 应用目录，并等待采集多次快照（趋势线需至少 2 次快照）。 |

---

## 测试与目录

```bash
python -m pip install pytest httpx
python -m pytest -q
```

测试套件覆盖 FAT BLK 解码、数据导入、权限与隐私、实时对局会话、私有批量查询和 Companion，无需游戏凭据或真实玩家样本即可直接运行。服务端健康检查位于 `/api/health`，接口文档位于 `/api/docs`。

部署完成后，可使用专用测试站点账号与设备令牌运行冒烟测试：在进程环境中提供 `WT_COMPANION_TOKEN`、`WT_LIVE_SMOKE_USERNAME` 和 `WT_LIVE_SMOKE_PASSWORD`，并将示例地址替换为实际站点后执行 `python tools/smoke_live.py --base-url https://stats.example.com`，脚本会创建并结束一个空名单测试会话，验证登录读权限与 SSE 推送。

| 目录 | 内容 |
| --- | --- |
| `app/accounts/`、`app/gaijin/` | 上游登录、令牌续期、账号池与查询客户端 |
| `app/decode/`、`app/ingest/`、`sql/` | FAT BLK 解码、数据提取与 SQLite 模式及持久化 |
| `app/web/`、`app/api/` | 三语网页站点、账号管理、实时对局与 JSON/SSE 接口 |
| `app/live/`、`app/lookup/` | 实时战局状态处理、威胁分档与独立私有批量查询 |
| `app/ai/` | 可选的版本化 AI 战局简报提示词与结构化输出校验 |
| `companion/`、`calibrations/`、`packaging/` | 本机 `8111` 战局检测、计分板 OCR 识别与 Windows 打包脚本 |
| `docs/`、`tools/`、`tests/` | 私有接口文档、展示图片、载具目录/冒烟工具与自动化测试 |

---

## 开源许可

本项目采用 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源。你可以自由使用、自部署和修改；如果向网络用户提供修改后的服务端或重新分发修改版本，需按 AGPL-3.0 协议公开对应的完整源代码。
