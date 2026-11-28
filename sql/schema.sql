-- wt-insights 表结构
-- 原项目 (djandDK/thunderinsights) 未提供 schema.sql，本文件由其 INSERT/UPDATE
-- 语句反推重建。字段命名沿用原作者，便于对照他的 ingest 代码。

CREATE DATABASE IF NOT EXISTS war_thunder_stats_v1
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE war_thunder_stats_v1;

-- ---------------------------------------------------------------------------
-- 号池：替代原项目的单行 AccessToken 表
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS account (
  id              INT AUTO_INCREMENT PRIMARY KEY,
  label           VARCHAR(64)  NOT NULL UNIQUE,  -- accounts.yaml 里的 label
  email           VARCHAR(255) NOT NULL,
  password        VARCHAR(255) NOT NULL,         -- 明文，本机自用；勿放公网
  enabled         TINYINT(1)   NOT NULL DEFAULT 1,
  disabled_until  DATETIME     NULL,             -- 隔离到期时间
  disabled_reason VARCHAR(255) NULL,
  last_used_at    DATETIME     NULL,             -- LRU 轮换依据
  login_failures  INT          NOT NULL DEFAULT 0,
  created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS access_token (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  account_id  INT      NOT NULL,
  token       TEXT     NOT NULL,
  uid_hint    BIGINT   NOT NULL,                 -- 登录返回的 user_id
  obtained_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  expires_at  DATETIME NOT NULL,                 -- 从 JWT 的 exp claim 读出
  CONSTRAINT fk_token_account FOREIGN KEY (account_id) REFERENCES account(id)
    ON DELETE CASCADE,
  INDEX idx_token_account_exp (account_id, expires_at)
);

-- ---------------------------------------------------------------------------
-- 维度表
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS country (
  id   INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(64) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS gamemode (
  id   INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(32) NOT NULL UNIQUE    -- arcade / realistic / simulation
);

CREATE TABLE IF NOT EXISTS unit_class (
  id    INT AUTO_INCREMENT PRIMARY KEY,
  class VARCHAR(64) NOT NULL UNIQUE   -- fighter / medium_tank / destroyer ...
);

-- 改装进度码表。码值来自游戏原始响应，含义靠交叉验证得出：
-- 每国 code=2 的车数在 19 个国家块（2 个样本）里【每次】都精确等于该国的
-- numEliteUnits，且 0+1+2 的总数精确等于 numUnits，所以 2=精英已证实。
-- 0 与 1 的区分无字段可交叉验证，是按「numUnits 统计的是已拥有车辆」推断的。
CREATE TABLE IF NOT EXISTS modification_status (
  id       INT PRIMARY KEY,
  status   VARCHAR(64) NOT NULL,
  verified TINYINT(1) NOT NULL DEFAULT 0,   -- 含义是否已被数据证实
  note     VARCHAR(255) NULL
);

INSERT INTO modification_status (id, status, verified, note) VALUES
  (0, 'owned_unmodified', 0, '拥有但未研发改装件（推断）'),
  (1, 'owned_partial',    0, '拥有且部分改装（推断）'),
  (2, 'elite',            1, '精英/全改装；每国计数精确等于 numEliteUnits')
ON DUPLICATE KEY UPDATE
  status = VALUES(status), verified = VALUES(verified), note = VALUES(note);

CREATE TABLE IF NOT EXISTS title (
  id   INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS frame (
  id   INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS background (
  id   INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(128) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS clan (
  id       BIGINT PRIMARY KEY,        -- Gaijin clanId
  tag      VARCHAR(32)  NULL,
  name     VARCHAR(128) NULL,
  type     VARCHAR(32)  NULL,
  datetime DATETIME     NULL
);

-- 载具。country_id 可空：逐车战绩里出现的车不一定带国家信息
CREATE TABLE IF NOT EXISTS unit (
  id           INT AUTO_INCREMENT PRIMARY KEY,
  name         VARCHAR(128) NOT NULL,   -- 内部名，如 us_t20
  country_id   INT          NULL,
  display_name VARCHAR(255) NULL,       -- 由 units.json 翻译填充
  searchable   TINYINT(1)   NOT NULL DEFAULT 0,
  CONSTRAINT fk_unit_country FOREIGN KEY (country_id) REFERENCES country(id),
  UNIQUE KEY uq_unit_name_country (name, country_id)
);

-- ---------------------------------------------------------------------------
-- 玩家
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS user (
  id                  BIGINT PRIMARY KEY,   -- Gaijin userid
  clan_id             BIGINT       NULL,
  nickname            VARCHAR(128) NULL,
  clan_member_role_id VARCHAR(64)  NULL,
  last_day            DATETIME     NULL,    -- 最后在线
  register_day        DATETIME     NULL,
  selected_title_id   INT          NULL,
  icon_id             VARCHAR(128) NULL,
  frame_id            INT          NULL,
  background_id       INT          NULL,
  datetime            DATETIME     NULL,    -- 本行最后刷新时间
  CONSTRAINT fk_user_clan  FOREIGN KEY (clan_id)           REFERENCES clan(id),
  CONSTRAINT fk_user_title FOREIGN KEY (selected_title_id) REFERENCES title(id),
  CONSTRAINT fk_user_frame FOREIGN KEY (frame_id)          REFERENCES frame(id),
  CONSTRAINT fk_user_bg    FOREIGN KEY (background_id)     REFERENCES background(id),
  INDEX idx_user_nickname (nickname)
);

-- ---------------------------------------------------------------------------
-- 战绩（快照式：每次抓取插一行，靠 datetime 做时间序列）
-- ---------------------------------------------------------------------------

-- 逐车 × 模式 —— 整个项目的核心表
CREATE TABLE IF NOT EXISTS unit_stat (
  id            BIGINT AUTO_INCREMENT PRIMARY KEY,
  datetime      DATETIME NOT NULL,
  user_id       BIGINT   NOT NULL,
  unit_id       INT      NOT NULL,
  gamemode_id   INT      NOT NULL,
  spawns        INT      NULL,   -- flyouts
  deaths        INT      NULL,
  experience    BIGINT   NULL,   -- online_exp_total
  silver_lions  BIGINT   NULL,   -- wp_total
  ground_kills  INT      NULL,
  air_kills     INT      NULL,
  naval_kills   INT      NULL,
  was_in_lineup INT      NULL,   -- was_in_session
  defeats       INT      NULL,
  victories     INT      NULL,
  CONSTRAINT fk_us_user FOREIGN KEY (user_id)     REFERENCES user(id) ON DELETE CASCADE,
  CONSTRAINT fk_us_unit FOREIGN KEY (unit_id)     REFERENCES unit(id),
  CONSTRAINT fk_us_mode FOREIGN KEY (gamemode_id) REFERENCES gamemode(id),
  INDEX idx_us_lookup (user_id, unit_id, gamemode_id, datetime)
);

-- 按兵种类别的汇总，含 AI / bot 击杀细分
CREATE TABLE IF NOT EXISTS general_stat (
  id               BIGINT AUTO_INCREMENT PRIMARY KEY,
  datetime         DATETIME NOT NULL,
  user_id          BIGINT   NOT NULL,
  gametype         VARCHAR(32) NULL,
  gamemode_id      INT      NOT NULL,
  unit_class_id    INT      NULL,
  time_played      BIGINT   NULL,
  spawns           INT      NULL,
  air_kills        INT      NULL,
  ground_kills     INT      NULL,
  naval_kills      INT      NULL,
  air_kills_ai     INT      NULL,
  ground_kills_ai  INT      NULL,
  naval_kills_ai   INT      NULL,
  air_kills_bot    INT      NULL,
  ground_kills_bot INT      NULL,
  naval_kills_bot  INT      NULL,
  CONSTRAINT fk_gs_user  FOREIGN KEY (user_id)       REFERENCES user(id) ON DELETE CASCADE,
  CONSTRAINT fk_gs_mode  FOREIGN KEY (gamemode_id)   REFERENCES gamemode(id),
  CONSTRAINT fk_gs_class FOREIGN KEY (unit_class_id) REFERENCES unit_class(id),
  INDEX idx_gs_user_time (user_id, datetime)
);

-- 每个模式的总场次/胜场（不分兵种）
CREATE TABLE IF NOT EXISTS mission_stat (
  id                BIGINT AUTO_INCREMENT PRIMARY KEY,
  datetime          DATETIME NOT NULL,
  user_id           BIGINT   NOT NULL,
  gametype          VARCHAR(32) NULL,
  gamemode_id       INT      NOT NULL,
  missions_complete INT      NULL,
  victories         INT      NULL,
  CONSTRAINT fk_ms_user FOREIGN KEY (user_id)     REFERENCES user(id) ON DELETE CASCADE,
  CONSTRAINT fk_ms_mode FOREIGN KEY (gamemode_id) REFERENCES gamemode(id),
  INDEX idx_ms_user_time (user_id, datetime)
);

-- 改装件解锁进度：只在状态变化时插新行（沿用原项目的去重写法）
CREATE TABLE IF NOT EXISTS user_modification_status (
  id                     BIGINT AUTO_INCREMENT PRIMARY KEY,
  datetime               DATETIME NOT NULL,
  user_id                BIGINT   NOT NULL,
  unit_id                INT      NOT NULL,
  modification_status_id INT      NOT NULL,
  CONSTRAINT fk_ums_user FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE,
  CONSTRAINT fk_ums_unit FOREIGN KEY (unit_id) REFERENCES unit(id),
  INDEX idx_ums_lookup (user_id, unit_id, datetime)
);
