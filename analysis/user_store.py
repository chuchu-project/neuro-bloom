"""简易多使用者档案与本机数据隔离（B5）。

设计口径（刻意做小，别长成账号系统）：
- **没有账号、密码、权限、云同步**：只有本机一份使用者名单 + 当前选中谁。
- 每个使用者一个独立数据目录：会话记录、报告、量表、长周期记忆都按人分开。
- 默认使用者的目录就是原来的 `sessions/`，**已有数据不迁移、不丢、路径不变**。
- 名单与当前选择放在 `.data/users.json`（已被 .gitignore 排除，不进仓库）。

为什么不用数据库：项目本来就是"追加写 JSONL + 报告脚本"的单机形态，
引入 Postgres/SQLite 只会多一层要维护的东西；这里只需要"谁在用、数据放哪"。
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / ".data"
USERS_FILE = DATA_DIR / "users.json"

DEFAULT_ID = "u_default"
DEFAULT_NAME = "默认使用者"


def _clean_text(raw: object, limit: int) -> str:
    """姓名/备注只留一行短文本，别让换行和控制字符混进 JSON 界面。"""
    s = "".join(ch for ch in str(raw or "") if ch.isprintable())
    return s.strip()[:limit]


class UserStore:
    def __init__(self, session_dir: Path | str, data_dir: Path | str = DATA_DIR):
        self.session_dir = Path(session_dir)
        self.data_dir = Path(data_dir)
        self.users_file = self.data_dir / "users.json"
        self._ensure()

    # ── 读写 ──────────────────────────────────────────────
    def _ensure(self) -> None:
        d = self._load()
        self._save(d)

    def _load(self) -> dict:
        try:
            d = json.loads(self.users_file.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("users"), list):
                return d
        except Exception:  # noqa: BLE001 —— 文件不存在/坏了都当首次启动
            pass
        return {"active_id": DEFAULT_ID,
                "users": [{"id": DEFAULT_ID, "name": DEFAULT_NAME,
                           "note": "本机原有数据都归在这里", "created_at": None,
                           "archived": False}]}

    def _save(self, d: dict) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.users_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        tmp.replace(self.users_file)   # 原子替换，写一半断电也不会把名单写坏

    # ── 查询 ──────────────────────────────────────────────
    def list_users(self, include_archived: bool = False) -> list[dict]:
        d = self._load()
        out = [u for u in d["users"] if include_archived or not u.get("archived")]
        return [dict(u) for u in out]

    def find(self, uid: str) -> dict | None:
        return next((u for u in self._load()["users"] if u.get("id") == uid), None)

    def active(self) -> dict:
        d = self._load()
        u = next((x for x in d["users"]
                  if x.get("id") == d.get("active_id") and not x.get("archived")), None)
        if u is None:
            u = next((x for x in d["users"] if x.get("id") == DEFAULT_ID), None)
            if u is None:
                u = {"id": DEFAULT_ID, "name": DEFAULT_NAME, "archived": False}
        return dict(u)

    def user_dir(self, uid: str | None = None) -> Path:
        """该使用者的会话/报告/量表目录。默认使用者沿用原来的 sessions/ 根。"""
        uid = uid or self.active().get("id")
        if uid == DEFAULT_ID:
            return self.session_dir
        # uid 只由本模块生成（u_ + hex），这里再兜一层，防止拼出 ../ 之外的地方
        safe = "".join(ch for ch in str(uid) if ch.isalnum() or ch in "_-")
        return self.session_dir / safe

    def memory_file(self, uid: str | None = None) -> Path:
        """长周期记忆路径：默认使用者沿用旧文件，其它人放 .data/memory/<uid>.jsonl。"""
        uid = uid or self.active().get("id")
        if uid == DEFAULT_ID:
            return self.data_dir / "memory.jsonl"
        return self.data_dir / "memory" / f"{uid}.jsonl"

    # ── 变更 ──────────────────────────────────────────────
    def create(self, name: str, note: str = "") -> dict:
        d = self._load()
        nm = _clean_text(name, 24)
        if not nm:
            return {"ok": False, "error": "名字不能为空"}
        if any(u.get("name") == nm and not u.get("archived") for u in d["users"]):
            return {"ok": False, "error": "已有同名使用者"}
        uid = "u_" + uuid.uuid4().hex[:8]
        u = {"id": uid, "name": nm, "note": _clean_text(note, 60),
             "created_at": round(time.time(), 3), "archived": False}
        d["users"].append(u)
        self._save(d)
        return {"ok": True, "user": u}

    def rename(self, uid: str, name: str) -> dict:
        d = self._load()
        u = next((x for x in d["users"] if x.get("id") == uid), None)
        nm = _clean_text(name, 24)
        if u is None or not nm:
            return {"ok": False, "error": "找不到使用者或名字为空"}
        u["name"] = nm
        self._save(d)
        return {"ok": True, "user": dict(u)}

    def archive(self, uid: str) -> dict:
        d = self._load()
        if uid == DEFAULT_ID:
            return {"ok": False, "error": "默认使用者不能归档"}
        u = next((x for x in d["users"] if x.get("id") == uid), None)
        if u is None:
            return {"ok": False, "error": "找不到使用者"}
        u["archived"] = True
        if d.get("active_id") == uid:
            d["active_id"] = DEFAULT_ID     # 归档当前使用者就退回默认，数据不混
        self._save(d)
        return {"ok": True, "archived": uid, "active_id": d["active_id"]}

    def set_active(self, uid: str) -> dict:
        d = self._load()
        u = next((x for x in d["users"]
                  if x.get("id") == uid and not x.get("archived")), None)
        if u is None:
            return {"ok": False, "error": "找不到该使用者"}
        d["active_id"] = uid
        self._save(d)
        return {"ok": True, "active": dict(u), "dir": str(self.user_dir(uid))}

    def snapshot(self) -> dict:
        a = self.active()
        return {"ok": True, "active_id": a.get("id"), "active": a,
                "users": self.list_users(),
                "dir": str(self.user_dir(a.get("id"))),
                "note": "仅本机档案与数据分目录，无账号/权限/云同步"}


def api(store: UserStore, action: str, params: dict) -> dict:
    """给 bridge 的 HTTP 路由用的薄分派：参数都走 query string。"""
    if action in ("", "list"):
        return store.snapshot()
    if action == "create":
        return store.create(params.get("name", ""), params.get("note", ""))
    if action == "rename":
        return store.rename(params.get("uid", ""), params.get("name", ""))
    if action == "archive":
        return store.archive(params.get("uid", ""))
    if action == "active":
        return store.set_active(params.get("uid", ""))
    return {"ok": False, "error": "不认识的操作"}


if __name__ == "__main__":
    import sys
    s = UserStore(ROOT / "sessions")
    print(json.dumps(api(s, sys.argv[1] if len(sys.argv) > 1 else "list", {}),
                     ensure_ascii=False, indent=2))
