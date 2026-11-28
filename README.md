# 水表鸡 · WT Insights

简体中文 · [English](README.en.md) · [Русский](README.ru.md)

水表鸡是一套可自行部署的《战争雷霆》战绩站。它按玩家、载具和游戏模式展示出击、胜负、击杀、银狮、经验及可用的改装进度，支持玩家对比和站内排行榜。Windows 配套程序 Companion 可以在对局中识别计分板，并打开实时对局面板。

站点和 Companion 本机面板均支持简体中文、英语和俄语。可在各自页面上切换，也可在页面地址后加上 `?lang=zh-CN`、`?lang=en` 或 `?lang=ru`。站点初次访问时参考浏览器语言，之后用 Cookie 记住选择。Companion 启动器和命令行帮助也可通过 `WT_COMPANION_LANG` 选择语言。玩家昵称保留原样，载具名称取决于安装的载具目录。

## 工作原理

### 逐车战绩

1. 输入数字玩家 ID 可直接打开对应资料页。按昵称搜索会先查 SQLite，登录且具有抓取权限时还会向上游查询候选玩家。
2. 服务端从账号池借用可用账号，获取或复用上游令牌。登录使用 TLS 证书校验。账号池控制全局和每个账号的请求间隔，在令牌临近过期时刷新，多次失败的账号会暂时退出轮换。
3. 战绩数据由 Gaijin 的《战争雷霆》客户端后端返回。项目使用游戏客户端协议，能否抓取取决于上游协议、登录状态和限流。网站及 Companion 无需从第三方战绩站抓数据。
4. 解码器将 FAT BLK 二进制还原为嵌套数据块，从 `userstat/<mode>/total/<vehicle>` 提取逐车战绩，并读取玩家资料和改装记录。模式键 `arcade`、`historical` 和 `simulation` 分别对应街机、历史和全真模式。
5. 导入层把记录规范化后批量写入 SQLite，并保存统计快照。资料页、对比页、图表和排行榜读取缓存。默认六小时后视为过期，由后台任务按批次刷新，单次请求失败时已有快照仍可展示。

排行榜只计算本站数据库里已有的玩家。历史趋势从实例开始采集快照时逐步累积。可选的载具目录用于把内部载具键补全为显示名、国家、兵种、等级和各模式的战斗评级（BR）。FAT BLK 解码参考 [wt_blk](https://github.com/Warthunder-Open-Source-Foundation/wt_blk) 的格式说明。项目参考了 [thunderinsights](https://github.com/djandDK/thunderinsights) 的设计。

### 实时对局

```text
Windows 上运行的游戏
  → Companion 轮询本机 127.0.0.1:8111，判定对局开始和结束
  → 本地 JSON 或计分板 OCR 提供双方名单
  → 通过 HTTPS 上报实时对局 API
  → 服务端解析玩家 ID、按需补抓缓存并计算指标
  → 已登录浏览器通过 SSE（服务端推送事件）接收更新
```

本机 8111 端口提供检测信号。名单由独立来源生成。检测器用连续正信号及离场宽限时间处理重生等短暂中断。带有效数字 ID 的名单行可直接查战绩。昵称处理会先查缓存，再把上游前缀搜索的候选与规范化姓名进行匹配。找不到玩家或存在歧义时，面板会标明对应状态。

实时面板根据所选战斗类型和模式，把历史统计汇总成估计分和分档。数据不足的玩家可以显示为等待或不可用。分档反映历史记录，无法推断玩家当前使用的载具、战术角色或本局表现。实时面板可以独立于 AI 服务运行。`app/ai/` 另有版本化提示词、结构化输出校验，以及调用兼容 OpenAI 接口的可选模块。接入模型前需要明确发送的数据范围和服务端配置。

## 使用网站

- 首页可按昵称或数字 ID 查战绩。玩家详情页可按模式、兵种、等级和国家筛选载具，点击表头可排序。BR 热力图需要已应用的载具目录。胜率按胜场除以任务数（胜场加败场）计算，出击数可能包含同一场战斗中的多次重生。
- 打开 `/compare`，输入两位玩家的数字 ID，可以按模式看汇总差值，并查看双方都用过的载具。
- 在 `/leaderboard` 选择模式，设置最低出击次数，也可以按载具筛选。这个页面只使用本站数据库。
- 在 `/live` 查看当前有权访问的对局。在 `/account` 管理自己的设备令牌和对局记录。

## 启动服务端

服务端使用 Python 3.12、FastAPI、Uvicorn 和 SQLite。实时队列和限速状态驻留在进程内，每个实例运行**一个 Uvicorn worker**，并将数据目录放在持久化存储上。

```bash
git clone https://github.com/kakusantesu-boop/wt-insights.git
cd wt-insights
```

### 本机开发

在项目根目录执行下列命令，会启动一个空站点。

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py init-db
python -m uvicorn app.api.main:app --host 127.0.0.1 --port 8010 --workers 1
```

Windows PowerShell 可用 `py -3.12 -m venv .venv` 创建环境，随后通过 `& .\.venv\Scripts\python.exe` 执行上述 Python 命令。浏览器打开 `http://127.0.0.1:8010/`，并访问 `/api/health` 查看服务状态。空站点可以先不配上游账号。若还要测试账号功能，请在启动前将下文的 `WT_ADMIN_USER` 和 `WT_ADMIN_PASSWORD` 导出到本机服务进程的环境。直接运行 Uvicorn 时，它不会自动读取 Compose 的 `.env`。通过本机 HTTP 测试登录时，在启动前设置 `WT_INSECURE_COOKIES=1`，且只监听回环地址。正式部署使用 HTTPS 和默认的安全 Cookie。

### Docker Compose 部署

1. 将 [accounts.yaml.example](accounts.yaml.example) 复制为 `accounts.yaml`。需要在线抓取时，填写你有权使用的游戏账号。程序需要从上游登录响应获得 JWT，无法完成交互式双因素验证。主账号应继续保留双因素保护。仅展示已有数据库时，可将文件内容设为 `accounts: []`。
2. 首次启动前，在受保护的部署 `.env` 中设置 `WT_ADMIN_USER` 和 `WT_ADMIN_PASSWORD`。为此站点使用独立密码。数据库中没有同名账号时，服务会创建管理员。如果账号已经存在，修改环境变量不会重置其密码。示例值需要替换后再启动。

   ```dotenv
   WT_ADMIN_USER=site_admin
   WT_ADMIN_PASSWORD=replace-with-a-unique-password
   ```
3. 构建并启动，检查回环端口。

```bash
docker compose up -d --build
curl --fail http://127.0.0.1:8010/api/health
docker compose logs --tail=100 api
```

4. 将反向代理指向 `127.0.0.1:8010`，配置自己的域名和 HTTPS。Caddy 可用 [deploy/Caddyfile.wt](deploy/Caddyfile.wt) 作模板，修改其上游端口并保留 SSE 的即时转发。Uvicorn 端口继续只监听回环地址。
5. 打开 `/login` 以管理员身份登录。在 `/account` 创建一次性邀请码，供普通用户在 `/register` 注册。每台 Companion 的设备令牌可在 `/account` 单独签发和撤销，令牌明文只显示一次。

Compose 将 `./data` 挂载为 SQLite 和载具目录的持久化存储，并以只读方式挂载 `./accounts.yaml`。也可以按自己的服务用户、项目目录和环境文件改写 [systemd 单元](deploy/wt-insights.service)。启动配置和反向代理必须使用同一个上游端口。

| 变量 | 作用 |
| --- | --- |
| `WT_DB` | 直接安装时的 SQLite 路径，默认 `data/wt.sqlite3` |
| `ACCOUNTS_FILE` | 游戏账号配置文件，默认 `accounts.yaml` |
| `WT_TTL_HOURS` | 缓存新鲜期，默认 6 小时 |
| `WT_DAILY_QUOTA` | 新注册普通用户的每日抓取配额 |
| `WT_LIVE_RETENTION_DAYS` | 已结束或失去心跳的实时对局保留天数，默认 7 天 |
| `WT_LOOKUP_API_KEYS` | 独立批量查询 API 可选的客户端令牌 |
| `API_PORT` | Docker Compose 的主机回环端口，默认 8010 |

变量需传入服务进程。使用 Compose 时，以 [docker-compose.yml](docker-compose.yml) 已声明的变量为准，其他变量可按需加入服务的环境配置。站点账号与上游游戏账号各自独立。实时对局上报需要专用设备令牌。

### 导入、刷新和备份

管理命令应连接与服务端相同的数据库。下面的 `123456` 是示例，将它换成有权查询的玩家 ID。

```bash
python manage.py fetch 123456
python manage.py stats
python manage.py refresh --limit 40
python tools/build_catalog.py --download
python manage.py apply-catalog
python backup.py --keep 14
```

`python fetch.py 123456 --top 20` 输出逐车战绩表，`python manage.py import-sample <本地文件>` 可把已有的 FAT BLK 响应导入数据库。目录构建脚本下载外部载具数据并写入 `data/vehicles.json`。导入玩家后可执行 `apply-catalog`，为 SQLite 里已有载具补齐元数据。备份使用 SQLite 在线备份接口，内部含运行数据。为备份设置访问权限，并在测试实例验证恢复。

## 安装 Windows Companion

1. 在站点登录，进入 `/account` 创建一个以 `wtd_` 开头的设备令牌并复制。令牌丢失或疑似泄露时，可在同一页面撤销。
2. 在项目根目录打开 PowerShell。复制配置后，将 `companion.yaml` 中的 `server.base_url` 改为你部署的 HTTPS 站点地址。在同一台电脑上测试时，可以使用 `http://127.0.0.1:8010`。
3. 建议先试文件名单模式。用同意参与测试的玩家名替换 `roster.json` 里的人名，以便查询结果。进入对局时更新该文件，程序会用更新时间区分本局和上一局的名单。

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

默认会打开本机设置和诊断面板，未自动打开时可以查看程序输出的回环地址。进入游戏对局后等待检测成功，再从本机面板打开服务器上的实时对局页。浏览器需要登录对应站点。通过本机面板保存的设置可以覆盖 YAML 中的 OCR 选项，`reset-local-settings` 子命令用于清除这些覆盖项。

### 启用计分板 OCR

在 Windows 游戏电脑上安装 OCR 依赖。将 `companion.yaml` 里的 `roster.provider` 改为 `ocr`。在 `roster.ocr.battle` 中将 `domain` 设为 `air`、`ground` 或 `naval`，将 `mode` 设为 `arcade`、`historical` 或 `simulation`。8111 信号无法可靠区分模式，所以应按实际玩法配置。使用 Windows 分发包时，也要核对配置中的站点地址，再通过启动器配置设备令牌和依赖。

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt
& .\.venv\Scripts\python.exe -m companion validate-ocr --config companion.yaml
& .\.venv\Scripts\python.exe -m companion run --config companion.yaml
```

- 可先让显示器、分辨率、界面缩放和校准档位保持自动。仓库提供的参考布局对应 2560×1600 下的 75% 和 100% 缩放。其他分辨率需要派生坐标，只有识别框全部在屏幕内才会生成候选。应在实际显示器和游戏界面上核对选中的布局。
- 进入对局后，把游戏窗口保持在前台，并覆盖整个物理显示器。按住配置的计分板键，默认是 **Tab**。满足捕捉条件时，程序只抓取包含昵称识别框的最小矩形，随后给候选布局评分。连续读数稳定才提交名单，松开按键会保留上一份已确认的名单。
- 如果游戏计分板显示的是玩家数字 ID，可启用 `roster.ocr.scoreboard_shows_userid`。能确认的 ID 会跳过昵称搜索，难以辨认的行可以按昵称查找。
- 手工校准可从 [ocr-calibration.example.yaml](ocr-calibration.example.yaml) 开始。逐行核对归一化坐标，检查通过后设置 `calibrated: true`，并把 `roster.ocr.calibration_file` 指向校准文件。如需主动截一张校准图，可在显示计分板时执行下面的命令。它会**保存整块所选显示器**的画面，截取前请关闭私人窗口和通知。

```powershell
& .\.venv\Scripts\python.exe -m companion capture-scoreboard --monitor 1 --output data/ocr-recordings/scoreboard.png --confirm-private-screen
```

[参考校准说明](calibrations/scoreboard-2560x1600-validation.md)记录了布局。Windows 分发包构建脚本为 [packaging/build_package.py](packaging/build_package.py)，环境需具备 PyInstaller 及拉丁字母、西里尔字母的 RapidOCR 模型。从源码运行可直接使用上述 PowerShell 步骤。分发包内也提供[简体中文](packaging/使用教程.txt)、[英语](packaging/Guide.en.txt)和[俄语](packaging/Guide.ru.txt)使用说明。

## 权限和隐私

- 访客可以浏览已缓存的战绩。通过网站新增或更新战绩时使用站点账号的抓取权限。实例会保存玩家标识和战绩。站点密码使用 Argon2 哈希，会话和设备令牌只在数据库存哈希。登录会话还会记录 IP 和浏览器 User-Agent。
- 实时对局归属于签发设备令牌的站点用户。默认可见性为 `members`，任意已登录成员可以在列表里看到进行中的对局并进入。房主可将对局改为 `private`，此时仅房主能看。打开分享链接仍需登录并满足可见性规则，上报 API 则使用设备令牌。
- 实时服务会收到上报的双方名单、昵称或数字 ID、阵营、行号、名单置信度字段、战斗类型和模式、可用的地图信息、客户端版本、本机设备标识及简化后的检测信号。日常实时流程不上传截图、坐标、分辨率或 8111 原始响应，也不保存 OCR 实时帧。主动截取的校准图、录制文件及本机状态文件应留在私有位置。
- 私有批量查询 API 与实时对局 API 独立。调用端提交统计范围和昵称批次，持有 Bearer 令牌，定期查询结果并在使用完成后删除任务。该接口的输入没有阵营、地图、设备或截图字段。详见 [私有批量查询 API](docs/private-lookup-api.md)。
- 真实 `.env`、`accounts.yaml`、`companion.yaml`、`token.txt`、数据库、原始样本、日志和备份应放在发布范围之外。Windows 启动器可将设备令牌保存在 `token.txt`。开放多人上传前，设置好日志和备份的访问权限及保留期限。启用上游协议调用或分发计分板工具前，请查看游戏和服务的现行使用规则。

## 故障排查

| 现象 | 检查方法 |
| --- | --- |
| 网站能打开，玩家资料不存在 | 确认以具有抓取权限的用户登录，检查上游账号是否启用，重新核对完整昵称或数字 ID。 |
| 本机登录后又回到登录页 | 确认账号已创建。本机 HTTP 开发检查 `WT_INSECURE_COOKIES`，正式环境检查 HTTPS 和 Cookie。 |
| `probe` 显示离线 | 确认游戏和 Companion 在同一台电脑，进入一场对局后再试。8111 端口留在游戏电脑本机。 |
| 已检测到战局，名单一直为空 | 文件模式检查 `roster.json` 是否在本局更新。OCR 模式检查前台窗口、计分板快捷键、显示器、布局和依赖。 |
| 客户端上报返回 HTTP 401 | 检查该进程的 `WT_COMPANION_TOKEN`、配置的服务地址，以及令牌是否被撤销。 |
| 看不到实时页或更新有延迟 | 登录对应站点，查看会话可见性，确保代理即时转发 SSE，并使用单个 Uvicorn worker。 |
| 载具显示内部键，或没有历史曲线 | 应用可选目录并等待采集多次快照。目录缺项时可能显示内部载具键。 |

## 测试与目录

```bash
python -m pip install pytest httpx
python -m pytest -q
```

测试覆盖解码、导入、鉴权、实时会话、私有查询和 Companion，可以在没有游戏凭据或真实玩家响应的情况下运行。健康检查在 `/api/health`，接口说明在 `/api/docs`。

部署后可用专用站点账号和设备令牌做一次冒烟测试。通过进程环境提供 `WT_COMPANION_TOKEN`、`WT_LIVE_SMOKE_USERNAME` 和 `WT_LIVE_SMOKE_PASSWORD`，将示例地址替换为实际站点后运行 `python tools/smoke_live.py --base-url https://stats.example.com`。脚本会创建并结束一个空名单会话，检查登录读权限和 SSE 推送。

| 目录 | 内容 |
| --- | --- |
| `app/accounts/`、`app/gaijin/` | 上游登录、令牌、账号池和查询 |
| `app/decode/`、`app/ingest/`、`sql/` | FAT BLK 解码、记录提取和 SQLite 存储 |
| `app/web/`、`app/api/` | 网站、账号页、实时对局和 JSON 接口 |
| `app/live/`、`app/lookup/` | 实时状态处理和独立私有批量查询 |
| `companion/`、`calibrations/`、`packaging/` | 本机对局检测、名单识别和 Windows 打包 |

## 开源许可

本项目采用 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源。你可以自由使用、自部署和修改；如果向网络用户提供修改后的服务端或重新分发修改版本，需按 AGPL-3.0 协议公开对应的完整源代码。
