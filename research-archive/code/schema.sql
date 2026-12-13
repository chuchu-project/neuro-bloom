-- NeuroBloom 训练档案库 · SQLite 表结构
-- 设计目标：用最少 5 张表承载"长周期精细化管理"的三件事
--   ① 逐次训练的行为记录（依从性指标从哪来）
--   ② 逐段状态与干预记录（个性化引导的依据）
--   ③ 逐日汇总（趋势、基线、周报、主动预警的数据源）
-- 建库方式： sqlite3 data/neurobloom.db < schema.sql
--           或在 Python 里执行 storage.init_db()

PRAGMA foreign_keys = ON;

-- 使用者（不是患者：全套材料与代码库都不使用"患者"一词）
CREATE TABLE IF NOT EXISTS subject (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    code                TEXT    NOT NULL UNIQUE,          -- 匿名代号，如 S001；不存真实姓名
    display_name        TEXT,                             -- 演示用昵称，可为空
    created_at          TEXT    NOT NULL,
    baseline_ratio      REAL    NOT NULL DEFAULT 1.50,    -- 个体 α/β 基线（在线校准，ADR-06）
    baseline_updated_at TEXT,
    baseline_samples    INTEGER NOT NULL DEFAULT 0,       -- 基线已累积多少样本
    notes               TEXT
);

-- 一次训练（一个 session = 用户坐下来练一次）
CREATE TABLE IF NOT EXISTS session (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id      INTEGER NOT NULL REFERENCES subject(id),
    started_at      TEXT    NOT NULL,
    ended_at        TEXT,
    scene           TEXT    NOT NULL,                     -- relax / focus / anxiety
    carrier         TEXT    NOT NULL,                     -- plane(平面关卡) / vr / console
    source_type     TEXT    NOT NULL,                     -- sim / replay / moabb / device
    planned_minutes INTEGER NOT NULL DEFAULT 15,
    actual_seconds  INTEGER NOT NULL DEFAULT 0,
    completed       INTEGER NOT NULL DEFAULT 0,           -- 是否完成本轮训练（依从性指标）
    replay          INTEGER NOT NULL DEFAULT 0,           -- 是否主动重玩（依从性指标）
    notes           TEXT
);

-- 状态采样：每秒/每几秒一条。这是"趋势"和"周报"的原始素材
CREATE TABLE IF NOT EXISTS state_sample (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES session(id),
    ts          TEXT    NOT NULL,
    alpha       REAL    NOT NULL,
    beta        REAL    NOT NULL,
    ratio       REAL    NOT NULL,                         -- alpha / beta
    z_dev       REAL    NOT NULL,                         -- 相对个体基线的偏离度
    label       TEXT    NOT NULL,                         -- relax / focus / anxiety / unknown
    confidence  REAL    NOT NULL                          -- 0–1，低于阈值的采样不触发干预
);
CREATE INDEX IF NOT EXISTS idx_sample_session ON state_sample(session_id);
CREATE INDEX IF NOT EXISTS idx_sample_ts      ON state_sample(ts);

-- 干预记录：每次大模型/降级档生成一段引导语，都记在这里（可解释性 + 复盘依据）
CREATE TABLE IF NOT EXISTS intervention (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES session(id),
    ts            TEXT    NOT NULL,
    trigger_reason TEXT   NOT NULL,                       -- 为什么这次调用：状态切换/偏离超阈值/区间续写
    state_label   TEXT    NOT NULL,
    confidence    REAL    NOT NULL,
    degrade_level INTEGER NOT NULL,                       -- 0=API 1=缓存 2=模板 3=纯本地
    provider      TEXT,
    model         TEXT,
    latency_ms    INTEGER,
    text          TEXT    NOT NULL,
    cache_hit     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_interv_session ON intervention(session_id);

-- 使用者对这次引导的自评（复盘闭环的输入，也是"精细化管理"的证据）
CREATE TABLE IF NOT EXISTS feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    intervention_id INTEGER NOT NULL REFERENCES intervention(id),
    ts              TEXT    NOT NULL,
    self_report     INTEGER,                              -- 1–5 分，主观感受
    followed        INTEGER,                              -- 是否照做了引导
    note            TEXT
);

-- 逐日汇总：每次训练结束后由程序写入。趋势、周报、主动预警都读这张表
CREATE TABLE IF NOT EXISTS daily_metric (
    subject_id      INTEGER NOT NULL REFERENCES subject(id),
    day             TEXT    NOT NULL,                     -- YYYY-MM-DD
    sessions        INTEGER NOT NULL DEFAULT 0,
    minutes         REAL    NOT NULL DEFAULT 0,
    avg_ratio       REAL,
    dominant_label  TEXT,
    avg_confidence  REAL,
    completion_rate REAL,
    replay_count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subject_id, day)
);

-- 便于出图的宽表视图（多日趋势）
CREATE VIEW IF NOT EXISTS v_trend AS
SELECT  d.subject_id,
        d.day,
        d.sessions,
        ROUND(d.minutes, 1)          AS minutes,
        ROUND(d.avg_ratio, 3)        AS avg_ratio,
        d.dominant_label,
        ROUND(d.completion_rate, 2)  AS completion_rate,
        d.replay_count
FROM    daily_metric d
ORDER BY d.day;
