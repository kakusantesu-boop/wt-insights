-- wt-insights 表结构（SQLite）
--
-- 从 MariaDB 版翻译而来。差异点：
--   AUTO_INCREMENT        -> INTEGER PRIMARY KEY（SQLite 的 rowid 别名，自动递增）
--   DATETIME              -> TEXT，存 ISO-8601（'YYYY-MM-DD HH:MM:SS'），可直接字典序比较
--   ON DUPLICATE KEY      -> ON CONFLICT(...) DO UPDATE
--   INSERT IGNORE         -> INSERT OR IGNORE
--   外键默认关闭，连接时必须 PRAGMA foreign_keys=ON
--
-- 快照式：每次抓取插一批新行，靠 datetime 做时间序列。
-- 6 小时 TTL 只决定「要不要重新去 Gaijin 抓」，不删旧快照。

PRAGMA journal_mode = WAL;      -- 读写并发：网站查询不会被写入阻塞
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- 号池

CREATE TABLE IF NOT EXISTS account (
  id              INTEGER PRIMARY KEY,
  label           TEXT NOT NULL UNIQUE,
  email           TEXT NOT NULL,
  password        TEXT NOT NULL,
  enabled         INTEGER NOT NULL DEFAULT 1,
  disabled_until  TEXT,
  disabled_reason TEXT,
  last_used_at    TEXT,
  login_failures  INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS access_token (
  id          INTEGER PRIMARY KEY,
  account_id  INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
  token       TEXT NOT NULL,
  uid_hint    INTEGER NOT NULL,
  obtained_at TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_token_account_exp ON access_token(account_id, expires_at);

-- ---------------------------------------------------------------- 维度表

CREATE TABLE IF NOT EXISTS country    (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS gamemode   (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS unit_class (id INTEGER PRIMARY KEY, class TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS title      (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS frame      (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS background (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);

-- 改装进度码表。码值含义靠交叉验证得出：每国 code=2 的车数在 19 个国家块
-- （2 个样本）里每次都精确等于 numEliteUnits，0+1+2 总数等于 numUnits。
-- 所以 2=精英已证实；0 与 1 的区分无字段可交叉验证，是推断。
CREATE TABLE IF NOT EXISTS modification_status (
  id       INTEGER PRIMARY KEY,
  status   TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0,
  note     TEXT
);
INSERT INTO modification_status (id, status, verified, note) VALUES
  (0, 'owned_unmodified', 0, '拥有但未研发改装件（推断）'),
  (1, 'owned_partial',    0, '拥有且部分改装（推断）'),
  (2, 'elite',            1, '精英/全改装；每国计数精确等于 numEliteUnits')
ON CONFLICT(id) DO UPDATE SET
  status = excluded.status, verified = excluded.verified, note = excluded.note;

CREATE TABLE IF NOT EXISTS clan (
  id       INTEGER PRIMARY KEY,
  tag      TEXT,
  name     TEXT,
  type     TEXT,
  datetime TEXT
);

CREATE TABLE IF NOT EXISTS unit (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL UNIQUE,      -- 载具按名字唯一
  country_id   INTEGER REFERENCES country(id),
  display_name TEXT,
  searchable   INTEGER NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------------- 玩家

CREATE TABLE IF NOT EXISTS user (
  id                  INTEGER PRIMARY KEY,
  clan_id             INTEGER REFERENCES clan(id),
  nickname            TEXT,
  clan_member_role_id TEXT,
  last_day            TEXT,
  register_day        TEXT,
  selected_title_id   INTEGER REFERENCES title(id),
  icon_id             TEXT,
  frame_id            INTEGER REFERENCES frame(id),
  background_id       INTEGER REFERENCES background(id),
  datetime            TEXT,               -- 本行最后刷新时间；6 小时 TTL 看它
  fetch_failed_at     TEXT,               -- 最近一次抓取失败时间，用于退避
  fetch_error         TEXT,
  fetch_fail_count    INTEGER NOT NULL DEFAULT 0  -- 连续失败次数，退避时长按它翻倍
);
CREATE INDEX IF NOT EXISTS idx_user_nickname ON user(nickname);
CREATE INDEX IF NOT EXISTS idx_user_datetime ON user(datetime);

-- ---------------------------------------------------------------- 战绩

CREATE TABLE IF NOT EXISTS unit_stat (
  id            INTEGER PRIMARY KEY,
  datetime      TEXT NOT NULL,
  user_id       INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  unit_id       INTEGER NOT NULL REFERENCES unit(id),
  gamemode_id   INTEGER NOT NULL REFERENCES gamemode(id),
  spawns        INTEGER,
  deaths        INTEGER,
  experience    INTEGER,
  silver_lions  INTEGER,
  ground_kills  INTEGER,
  air_kills     INTEGER,
  naval_kills   INTEGER,
  was_in_lineup INTEGER,
  defeats       INTEGER,
  victories     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_us_lookup ON unit_stat(user_id, datetime);
CREATE INDEX IF NOT EXISTS idx_us_unit   ON unit_stat(unit_id, gamemode_id);

CREATE TABLE IF NOT EXISTS leaderboard_stat (
  id            INTEGER PRIMARY KEY,
  datetime      TEXT NOT NULL,
  user_id       INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  scope         TEXT NOT NULL,
  period        TEXT NOT NULL,
  victories     INTEGER NOT NULL,
  sessions      INTEGER NOT NULL,
  spawns        INTEGER NOT NULL,
  kills         INTEGER NOT NULL,
  deaths        INTEGER NOT NULL,
  score         INTEGER NOT NULL,
  win_rate      REAL,
  kd            REAL,
  kr            REAL,
  average_score REAL
);
CREATE INDEX IF NOT EXISTS idx_ls_lookup
  ON leaderboard_stat(user_id, scope, period, datetime DESC);

CREATE TABLE IF NOT EXISTS general_stat (
  id               INTEGER PRIMARY KEY,
  datetime         TEXT NOT NULL,
  user_id          INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  gametype         TEXT,
  gamemode_id      INTEGER NOT NULL REFERENCES gamemode(id),
  unit_class_id    INTEGER REFERENCES unit_class(id),
  time_played      INTEGER,
  spawns           INTEGER,
  air_kills        INTEGER,
  ground_kills     INTEGER,
  naval_kills      INTEGER,
  air_kills_ai     INTEGER,
  ground_kills_ai  INTEGER,
  naval_kills_ai   INTEGER,
  air_kills_bot    INTEGER,
  ground_kills_bot INTEGER,
  naval_kills_bot  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_gs_user_time ON general_stat(user_id, datetime);

CREATE TABLE IF NOT EXISTS mission_stat (
  id                INTEGER PRIMARY KEY,
  datetime          TEXT NOT NULL,
  user_id           INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  gametype          TEXT,
  gamemode_id       INTEGER NOT NULL REFERENCES gamemode(id),
  missions_complete INTEGER,
  victories         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ms_user_time ON mission_stat(user_id, datetime);

CREATE TABLE IF NOT EXISTS user_modification_status (
  id                     INTEGER PRIMARY KEY,
  datetime               TEXT NOT NULL,
  user_id                INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  unit_id                INTEGER NOT NULL REFERENCES unit(id),
  modification_status_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ums_lookup ON user_modification_status(user_id, unit_id, datetime);

-- ---------------------------------------------------------------- 实时对局

CREATE TABLE IF NOT EXISTS live_session (
  id                TEXT PRIMARY KEY,
  client_session_id TEXT NOT NULL UNIQUE,
  state             TEXT NOT NULL,
  domain            TEXT NOT NULL,
  mode              TEXT NOT NULL,
  map_name          TEXT,
  version           INTEGER NOT NULL DEFAULT 1,
  roster_revision   INTEGER NOT NULL DEFAULT 0,
  roster_hash       TEXT,
  device_id         TEXT,
  companion_version TEXT,
  detection_json    TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  last_seen_at      TEXT,
  ended_at          TEXT,
  owner_user_id     INTEGER REFERENCES account_user(id),
  -- members：登录用户可见并上榜；private：只有房主可见
  visibility        TEXT NOT NULL DEFAULT 'members'
);
CREATE INDEX IF NOT EXISTS idx_live_session_updated ON live_session(updated_at);
-- idx_live_session_owner 不在这里建：老库上 CREATE TABLE IF NOT EXISTS 是空操作，
-- 表里还没有 owner_user_id，这条 CREATE INDEX 会当场报 no such column，而加列的
-- _migrate_live_session_owner 要等 executescript 跑完才轮到它。索引统一由那个
-- 迁移函数在加完列之后建，新库老库都走同一条路。

CREATE TABLE IF NOT EXISTS live_player (
  session_id      TEXT NOT NULL REFERENCES live_session(id) ON DELETE CASCADE,
  side            TEXT NOT NULL,
  row_no          INTEGER NOT NULL,
  raw_name        TEXT NOT NULL,
  normalized_name TEXT NOT NULL,
  ocr_confidence  REAL NOT NULL,
  user_id         INTEGER,
  resolution_state TEXT NOT NULL,
  stats_state     TEXT NOT NULL DEFAULT 'pending',
  last_error      TEXT,
  provider        TEXT,
  captured_at     TEXT,
  PRIMARY KEY (session_id, side, row_no)
);
CREATE INDEX IF NOT EXISTS idx_live_player_user ON live_player(user_id);

-- ---------------------------------------------------------------- 私有批量昵称查询

-- 该接口只接收客户端请求号、榜单范围和昵称条目。战局阵营、地图、设备、
-- 8111/OCR 元数据都不属于这个边界，也不会写入这些表。
CREATE TABLE IF NOT EXISTS lookup_job (
  id                     TEXT PRIMARY KEY,
  client_key_fingerprint TEXT NOT NULL,
  client_request_id      TEXT NOT NULL,
  request_hash           TEXT NOT NULL,
  scope                  TEXT NOT NULL,
  state                  TEXT NOT NULL,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  expires_at             TEXT NOT NULL,
  completed_at           TEXT,
  result_json            TEXT,
  result_hash            TEXT,
  result_generated_at    TEXT,
  -- 设备令牌提交的任务记下所属站点用户，上游抓取按其每日配额计量；共享 key 为 NULL
  owner_user_id          INTEGER REFERENCES account_user(id),
  UNIQUE (client_key_fingerprint, client_request_id)
);
CREATE INDEX IF NOT EXISTS idx_lookup_job_expiry ON lookup_job(expires_at);
CREATE INDEX IF NOT EXISTS idx_lookup_job_owner_state
  ON lookup_job(client_key_fingerprint, state, updated_at);

CREATE TABLE IF NOT EXISTS lookup_entry (
  job_id            TEXT NOT NULL REFERENCES lookup_job(id) ON DELETE CASCADE,
  ordinal           INTEGER NOT NULL,
  entry_id          TEXT NOT NULL,
  nickname          TEXT NOT NULL,
  user_id           INTEGER,
  resolution_state  TEXT NOT NULL,
  stats_state       TEXT NOT NULL,
  refresh_state     TEXT NOT NULL,
  last_error        TEXT,
  updated_at        TEXT NOT NULL,
  PRIMARY KEY (job_id, entry_id),
  UNIQUE (job_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_lookup_entry_pending
  ON lookup_entry(job_id, resolution_state, stats_state);

-- ---------------------------------------------------------------- 用户体系
-- 邀请码注册（A 方案）+ 客户端设备令牌（C 方案）。
-- 存在的核心目的不是「认人」，而是把触发抓取的权限收回来：
-- 抓取会消耗真实战雷账号去打 Gaijin，匿名可触发等于开放代理，
-- 会被脚本枚举烧光配额并导致封号。

CREATE TABLE IF NOT EXISTS account_user (
  id            INTEGER PRIMARY KEY,
  username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,        -- argon2id，绝不与号池的战雷密码同源
  role          TEXT NOT NULL DEFAULT 'user',   -- user / admin
  daily_quota   INTEGER NOT NULL DEFAULT 50,    -- 每日可触发抓取次数
  disabled      INTEGER NOT NULL DEFAULT 0,
  invited_by    INTEGER REFERENCES account_user(id),
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS invite_code (
  code       TEXT PRIMARY KEY,
  created_by INTEGER REFERENCES account_user(id),
  used_by    INTEGER REFERENCES account_user(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  used_at    TEXT,
  expires_at TEXT
);

-- 服务端会话。选 session 而非 JWT：有登出、封禁、配额，
-- JWT 的撤销问题在这里是纯负担。
CREATE TABLE IF NOT EXISTS user_session (
  id         TEXT PRIMARY KEY,        -- 随机 token 的 sha256，明文只存在 Cookie 里
  user_id    INTEGER NOT NULL REFERENCES account_user(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at TEXT NOT NULL,
  user_agent TEXT,
  ip         TEXT
);
CREATE INDEX IF NOT EXISTS idx_session_user ON user_session(user_id, expires_at);

-- 配额账本。按 (用户, 日期) 计数，天然按天重置，不需要定时任务清零。
CREATE TABLE IF NOT EXISTS fetch_quota (
  user_id INTEGER NOT NULL REFERENCES account_user(id) ON DELETE CASCADE,
  day     TEXT NOT NULL,
  used    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id, day)
);

-- 客户端设备令牌（C 方案）。与网页会话是两套凭据：
-- 设备令牌泄露不该等于账号被登录，反之亦然。
CREATE TABLE IF NOT EXISTS device_token (
  id           INTEGER PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES account_user(id) ON DELETE CASCADE,
  token_hash   TEXT NOT NULL UNIQUE,  -- 同样只存哈希
  label        TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now')),
  last_used_at TEXT,
  revoked_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_device_user ON device_token(user_id);
