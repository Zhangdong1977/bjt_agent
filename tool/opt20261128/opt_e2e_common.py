"""33 号优化方案预发布验证：公共库（测试账号 / HTTP / 只读查库 / 判据记录）。

在预发布机上运行（10.0.3.23，脚本经 scp 放到 /home/sales-deploy/incoming/opt20261128/）：
  cd /home/sales-deploy/apps/bjt-agent && PYTHONIOENCODING=utf-8 PYTHONPATH=/home/sales-deploy/apps/bjt-agent \\
    /home/sales-deploy/runtime/miniconda3/bin/python /home/sales-deploy/incoming/opt20261128/opt_e2e_<场景>.py

测试账号统一前缀 test_opt_（命中 tool/cleanup_pre_release_test_users.py 的清理模式），钱包置 100 万点。
素材从生产只读拉取后放到 /home/sales-deploy/incoming/opt20261128/material/，解析在预发布重做。
本文件只被同目录的场景脚本 import，不单独运行。
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
APP = "/home/sales-deploy/apps/bjt-agent"
if APP not in sys.path:
    sys.path.insert(0, APP)

import requests  # noqa: E402

BASE = "http://127.0.0.1:8000/api"
ROOT = Path("/home/sales-deploy/incoming/opt20261128")
MATERIAL = ROOT / "material"
REPORTS = ROOT / "reports"
POINTS = 1_000_000.0
TERMINAL_DOC = ("parsed", "completed", "failed")
TERMINAL_TASK = ("completed", "failed", "cancelled", "canceled")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Checks:
    """逐条判据记录，最后统一落盘并给出退出码。"""

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.rows: list[dict] = []

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append({"check": name, "ok": bool(ok), "detail": str(detail)[:800]})
        log(("PASS " if ok else "FAIL ") + name + (("  " + str(detail)[:300]) if detail else ""))

    def note(self, key: str, value) -> None:
        self.rows.append({"note": key, "value": value})

    @property
    def failed(self) -> list[dict]:
        return [r for r in self.rows if "check" in r and not r["ok"]]

    def finish(self) -> int:
        REPORTS.mkdir(parents=True, exist_ok=True)
        out = REPORTS / f"{self.scenario}.json"
        out.write_text(json.dumps(self.rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        n_ok = sum(1 for r in self.rows if "check" in r and r["ok"])
        log(f"SUMMARY {self.scenario}: pass={n_ok} fail={len(self.failed)} -> {out}")
        return 0 if not self.failed else 2


def run_isolated(coro_fn):
    """跑一个用到全局 async engine 的协程函数，结束前把连接池清空。

    全局 engine 的池连接绑定在创建它的那个事件循环上；asyncio.run() 每次新建并在结束时关闭循环，
    池里残留的连接到下一次 asyncio.run() 就会报「Event loop is closed」（2026-11-29 付费墙场景
    首跑即中：ensure_user_and_token 一次 run、set_wallet 又一次 run）。
    """
    from backend.models.base import engine

    async def wrapper():
        try:
            return await coro_fn()
        finally:
            await engine.dispose()

    return asyncio.run(wrapper())


def ensure_user_and_token(username: str):
    from sqlalchemy import select

    from backend.api.deps import create_access_token, get_password_hash
    from backend.models import User, UserWallet, async_session_factory

    async def main():
        async with async_session_factory() as session:
            res = await session.execute(select(User).where(User.username == username))
            user = res.scalar_one_or_none()
            if user is None:
                user = User(
                    username=username,
                    email=f"{username}@example.com",
                    password_hash=get_password_hash("Test123!"),
                )
                session.add(user)
                await session.flush()
                await session.refresh(user)
            wres = await session.execute(select(UserWallet).where(UserWallet.user_id == user.id))
            wallet = wres.scalar_one_or_none()
            if wallet is None:
                session.add(UserWallet(user_id=user.id, recharge_balance_points=POINTS))
            else:
                wallet.recharge_balance_points = POINTS
            await session.commit()
            return str(user.id)

    uid = run_isolated(main)
    return uid, create_access_token(data={"sub": uid, "interior_user": False, "concurrency": 2})


def session_with_token(token: str) -> requests.Session:
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {token}"
    return s


def db_rows(sql: str, params: tuple = ()):
    """同步只读查询（asyncpg），供断言用。只允许 SELECT。"""
    assert sql.lstrip().upper().startswith("SELECT"), "db_rows is read-only"
    import asyncpg

    from backend.config import get_settings

    async def main():
        url = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(url)
        try:
            # asyncpg 对 jsonb 列默认返回已序列化的 JSON 字符串；统一在这里解析成对象，
            # 断言代码才能直接 row["arguments"]["snapshot_id"]（2026-11-28 暗标场景第一次跑就栽在这）
            import json

            def _loads(v):
                # asyncpg 的 type codec 解码器必须是同步函数（写成 async 会返回 coroutine）
                return json.loads(v) if isinstance(v, (str, bytes)) else v

            await conn.set_type_codec("jsonb", encoder=lambda v: json.dumps(v, ensure_ascii=False), decoder=_loads, schema="pg_catalog")
            await conn.set_type_codec("json", encoder=lambda v: json.dumps(v, ensure_ascii=False), decoder=_loads, schema="pg_catalog")
            rows = await conn.fetch(sql, *params)
            return [dict(r) for r in rows]
        finally:
            await conn.close()

    return asyncio.run(main())


def upload(s: requests.Session, pid: str, path: Path, doc_type: str, timeout: int = 1800):
    with open(path, "rb") as fh:
        return s.post(
            f"{BASE}/projects/{pid}/documents",
            params={"doc_type": doc_type},
            files={"file": (path.name, fh)},
            timeout=timeout,
        )


def wait_documents(s: requests.Session, pid: str, timeout: int, want: int | None = None):
    deadline = time.time() + timeout
    docs = []
    while time.time() < deadline:
        d = s.get(f"{BASE}/projects/{pid}/documents", timeout=60).json()
        docs = d.get("documents", d) if isinstance(d, dict) else d
        if docs and all(x.get("status") in TERMINAL_DOC for x in docs) and (want is None or len(docs) >= want):
            return docs
        time.sleep(10)
    return docs


def wait_task(s: requests.Session, url: str, timeout: int, keys=("status", "progress", "current_step", "error")):
    deadline = time.time() + timeout
    last = None
    task = {}
    while time.time() < deadline:
        r = s.get(url, timeout=60)
        if r.status_code == 200:
            task = r.json()
            snap = {k: task.get(k) for k in keys}
            if snap != last:
                log(f"task: {json.dumps(snap, ensure_ascii=False, default=str)[:240]}")
                last = snap
            if task.get("status") in TERMINAL_TASK:
                break
        time.sleep(15)
    return task
