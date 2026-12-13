"""数据库访问层（SQLite）。

为什么用 SQLite：
  - 零部署、单文件、一个文件拷走就是全部数据 → 演示、备份、答辩都方便
  - Python 标准库自带 sqlite3，不需要装任何东西
  - 数据量级：一个人每天 1 次训练、每次几百条采样，跑一年也不到 10 万行，完全够用
  - 上线时换 PostgreSQL 只需改这个文件（上层不拼 SQL，这是刻意的）

约定：所有 SQL 只出现在本文件，业务代码调用函数。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import config

SCHEMA_PATH = config.SCHEMA_PATH


def now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).isoformat(timespec="seconds")


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """建表（可重复执行，IF NOT EXISTS 不会覆盖已有数据）。"""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()


# ---------------------------------------------------------------- subject

def ensure_subject(conn: sqlite3.Connection, code: str, display_name: str | None = None) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM subject WHERE code = ?", (code,)).fetchone()
    if row:
        return row
    conn.execute(
        "INSERT INTO subject (code, display_name, created_at, baseline_ratio) VALUES (?,?,?,?)",
        (code, display_name, now_iso(), config.BASELINE_INIT_RATIO),
    )
    conn.commit()
    return conn.execute("SELECT * FROM subject WHERE code = ?", (code,)).fetchone()


def update_baseline(conn: sqlite3.Connection, subject_id: int, new_ratio: float, samples: int) -> None:
    conn.execute(
        "UPDATE subject SET baseline_ratio = ?, baseline_updated_at = ?, baseline_samples = ? WHERE id = ?",
        (round(new_ratio, 4), now_iso(), samples, subject_id),
    )
    conn.commit()


# ---------------------------------------------------------------- session

def start_session(
    conn: sqlite3.Connection,
    subject_id: int,
    scene: str,
    carrier: str = "plane",
    source_type: str = "sim",
    planned_minutes: int = 15,
    started_at: datetime | None = None,
) -> int:
    cur = conn.execute(
        """INSERT INTO session
           (subject_id, started_at, scene, carrier, source_type, planned_minutes)
           VALUES (?,?,?,?,?,?)""",
        (subject_id, now_iso(started_at), scene, carrier, source_type, planned_minutes),
    )
    conn.commit()
    return int(cur.lastrowid)


def end_session(
    conn: sqlite3.Connection,
    session_id: int,
    actual_seconds: int,
    completed: bool,
    replay: bool = False,
    ended_at: datetime | None = None,
    notes: str | None = None,
) -> None:
    conn.execute(
        """UPDATE session SET ended_at = ?, actual_seconds = ?, completed = ?, replay = ?, notes = ?
           WHERE id = ?""",
        (now_iso(ended_at), int(actual_seconds), int(completed), int(replay), notes, session_id),
    )
    conn.commit()


# ---------------------------------------------------------------- 采样与干预

def record_sample(
    conn: sqlite3.Connection,
    session_id: int,
    ts: datetime,
    alpha: float,
    beta: float,
    ratio: float,
    z_dev: float,
    label: str,
    confidence: float,
) -> None:
    conn.execute(
        """INSERT INTO state_sample
           (session_id, ts, alpha, beta, ratio, z_dev, label, confidence)
           VALUES (?,?,?,?,?,?,?,?)""",
        (session_id, now_iso(ts), alpha, beta, ratio, z_dev, label, confidence),
    )
    conn.commit()


def log_intervention(
    conn: sqlite3.Connection,
    session_id: int,
    ts: datetime,
    trigger_reason: str,
    state_label: str,
    confidence: float,
    result,                      # llm_client.LLMResult
) -> int:
    cur = conn.execute(
        """INSERT INTO intervention
           (session_id, ts, trigger_reason, state_label, confidence, degrade_level,
            provider, model, latency_ms, text, cache_hit)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            session_id,
            now_iso(ts),
            trigger_reason,
            state_label,
            confidence,
            result.level,
            result.provider,
            result.model,
            result.latency_ms,
            result.text,
            int(result.cache_hit),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def log_feedback(
    conn: sqlite3.Connection,
    intervention_id: int,
    self_report: int | None = None,
    followed: bool | None = None,
    note: str | None = None,
    ts: datetime | None = None,
) -> None:
    conn.execute(
        "INSERT INTO feedback (intervention_id, ts, self_report, followed, note) VALUES (?,?,?,?,?)",
        (intervention_id, now_iso(ts), self_report, None if followed is None else int(followed), note),
    )
    conn.commit()


def recent_interventions(conn: sqlite3.Connection, session_id: int, limit: int = 3) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT i.ts, i.state_label, i.text, i.degrade_level, f.self_report, f.followed
           FROM intervention i LEFT JOIN feedback f ON f.intervention_id = i.id
           WHERE i.session_id = ? ORDER BY i.id DESC LIMIT ?""",
        (session_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def find_recent_text(conn: sqlite3.Connection, label: str, within_minutes: int) -> str | None:
    """降级链第 2 档：找一条最近的、同状态的、由 API 正常生成的引导语复用。"""
    since = now_iso(datetime.now() - timedelta(minutes=within_minutes))
    row = conn.execute(
        """SELECT text FROM intervention
           WHERE state_label = ? AND degrade_level = 0 AND ts >= ?
           ORDER BY id DESC LIMIT 1""",
        (label, since),
    ).fetchone()
    return row["text"] if row else None


# ---------------------------------------------------------------- 汇总与趋势

def rollup_day(conn: sqlite3.Connection, subject_id: int, day: str) -> None:
    """把某一天的 session 与采样汇总成一行 daily_metric（重复执行会覆盖）。"""
    s = conn.execute(
        """SELECT COUNT(*) AS n, COALESCE(SUM(actual_seconds),0)/60.0 AS minutes,
                  COALESCE(SUM(completed),0) AS comp, COALESCE(SUM(replay),0) AS rep
           FROM session WHERE subject_id = ? AND substr(started_at,1,10) = ?""",
        (subject_id, day),
    ).fetchone()
    if not s or s["n"] == 0:
        return
    sample = conn.execute(
        """SELECT AVG(ss.ratio) AS avg_ratio, AVG(ss.confidence) AS avg_conf
           FROM state_sample ss JOIN session se ON se.id = ss.session_id
           WHERE se.subject_id = ? AND substr(ss.ts,1,10) = ?""",
        (subject_id, day),
    ).fetchone()
    dominant = conn.execute(
        """SELECT ss.label, COUNT(*) AS c
           FROM state_sample ss JOIN session se ON se.id = ss.session_id
           WHERE se.subject_id = ? AND substr(ss.ts,1,10) = ? AND ss.label <> 'unknown'
           GROUP BY ss.label ORDER BY c DESC LIMIT 1""",
        (subject_id, day),
    ).fetchone()
    conn.execute(
        """INSERT INTO daily_metric
           (subject_id, day, sessions, minutes, avg_ratio, dominant_label, avg_confidence,
            completion_rate, replay_count)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(subject_id, day) DO UPDATE SET
             sessions=excluded.sessions, minutes=excluded.minutes, avg_ratio=excluded.avg_ratio,
             dominant_label=excluded.dominant_label, avg_confidence=excluded.avg_confidence,
             completion_rate=excluded.completion_rate, replay_count=excluded.replay_count""",
        (
            subject_id,
            day,
            s["n"],
            round(s["minutes"], 2),
            round(sample["avg_ratio"], 4) if sample and sample["avg_ratio"] is not None else None,
            dominant["label"] if dominant else None,
            round(sample["avg_conf"], 4) if sample and sample["avg_conf"] is not None else None,
            round(s["comp"] / s["n"], 3),
            s["rep"],
        ),
    )
    conn.commit()


def trend(conn: sqlite3.Connection, subject_id: int, days: int = 14) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM v_trend WHERE subject_id = ? ORDER BY day DESC LIMIT ?",
        (subject_id, days),
    ).fetchall()


def recent_state_samples(conn: sqlite3.Connection, subject_id: int, limit: int = 200) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT ss.ts, ss.label, ss.confidence, ss.ratio
           FROM state_sample ss JOIN session se ON se.id = ss.session_id
           WHERE se.subject_id = ? ORDER BY ss.id DESC LIMIT ?""",
        (subject_id, limit),
    ).fetchall()


def weekly_digest_payload(conn: sqlite3.Connection, subject_id: int, days: int = 7) -> dict[str, Any]:
    """给大模型做"自然语言周报"用的结构化输入 —— 只给统计结果，不给原始波形。"""
    rows = trend(conn, subject_id, days)
    daily = [
        {
            "日期": r["day"],
            "训练次数": r["sessions"],
            "训练分钟": r["minutes"],
            "α/β 均值": r["avg_ratio"],
            "主要状态": r["dominant_label"],
            "完成率": r["completion_rate"],
            "主动重玩": r["replay_count"],
        }
        for r in rows
    ]
    label_counts: dict[str, int] = {}
    for r in recent_state_samples(conn, subject_id, 500):
        label_counts[r["label"]] = label_counts.get(r["label"], 0) + 1
    return {
        "subject_id": subject_id,
        "window_days": days,
        "daily": daily,
        "state_distribution": label_counts,
        "baseline_ratio": None,   # 由上层填，保持本函数纯粹
    }
