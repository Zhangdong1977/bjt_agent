"""预发布库测试残留清理（按 users.id 精确删除，不用 username 模式）。

背景：2026-11-28 07:44–08:01 并行实现期间，子代理跑既有 pytest 时经 conftest 的 DB fixture 往共享预发布库
写入了 50 个 test_user_*（每个带 1–2 个 projects/bid_wizards）。此前库里没有该模式残留。
不用 tool/cleanup_pre_release_test_users.py：它按 username LIKE 批量删，会误删别的会话正在跑的测试。

两段式：
  1) plan  ：只读。列出「今天 07:20 之后创建 + username LIKE test_user_%」的用户，写出 id 清单与将受影响的行数。
  2) apply ：按清单里的 id 删 users（projects/bid_wizards 等对 users 是 CASCADE，随用户带走），
              外键拦住的子表先删。每条 DELETE 独立事务，最多 3 趟。只删清单内 id。

在预发布机上运行：
  cd /home/sales-deploy/apps/bjt-agent && PYTHONIOENCODING=utf-8 PYTHONPATH=. \
    /home/sales-deploy/runtime/miniconda3/bin/python /home/sales-deploy/incoming/opt20261128/opt_cleanup_residue.py plan
  同上 ... apply /home/sales-deploy/incoming/opt20261128/residue_ids.json
"""
import asyncio
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg

SINCE = datetime(2026, 11, 28, 7, 20, tzinfo=timezone(timedelta(hours=8)))


def db_url() -> str:
    from backend.config import get_settings

    return get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")


async def plan(conn) -> list[dict]:
    rows = await conn.fetch(
        "SELECT id, username, created_at FROM users "
        "WHERE username LIKE 'test\\_user\\_%' ESCAPE '\\' AND created_at >= $1 ORDER BY created_at",
        SINCE,
    )
    out = []
    for r in rows:
        uid = str(r["id"])
        out.append({
            "id": uid,
            "username": r["username"],
            "created": r["created_at"].isoformat(),
            "projects": await conn.fetchval("SELECT count(*) FROM projects WHERE user_id = $1", uid),
            "wizards": await conn.fetchval("SELECT count(*) FROM bid_wizards WHERE user_id = $1", uid),
            "review_tasks": await conn.fetchval(
                "SELECT count(*) FROM review_tasks WHERE project_id IN (SELECT id FROM projects WHERE user_id = $1)", uid),
            "usage": await conn.fetchval("SELECT count(*) FROM ai_usage_records WHERE local_user_id = $1", uid),
            "consumption": await conn.fetchval("SELECT count(*) FROM consumption_records WHERE user_id = $1", uid),
        })
    return out


async def apply(conn, ids: list[str]) -> dict:
    for i in ids:
        uuid.UUID(i)  # 每个都必须是合法 uuid，防注入/防误传
    stats = {"deleted_users": 0, "rounds": 0, "errors": []}
    pending = list(ids)
    for _ in range(3):
        if not pending:
            break
        stats["rounds"] += 1
        still = []
        for uid in pending:
            try:
                async with conn.transaction():
                    # 子表先于父表（users 的 CASCADE 应带走 projects，个别表可能没有 CASCADE）
                    await conn.execute(
                        "DELETE FROM ai_usage_records WHERE local_user_id = $1 OR project_id IN (SELECT id FROM projects WHERE user_id = $1)", uid)
                    await conn.execute("DELETE FROM ai_usage_task_summary WHERE local_user_id = $1", uid)
                    await conn.execute("DELETE FROM consumption_records WHERE user_id = $1", uid)
                    await conn.execute("DELETE FROM bid_wizards WHERE user_id = $1", uid)
                    await conn.execute("DELETE FROM projects WHERE user_id = $1", uid)
                    await conn.execute("DELETE FROM users WHERE id = $1", uid)
                stats["deleted_users"] += 1
            except Exception as exc:  # noqa: BLE001
                still.append(uid)
                stats["errors"].append({"id": uid, "err": str(exc)[:160]})
        pending = still
    stats["left"] = pending
    return stats


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "plan"

    async def run():
        conn = await asyncpg.connect(db_url())
        try:
            if mode == "plan":
                items = await plan(conn)
                path = sys.argv[2] if len(sys.argv) > 2 else "/home/sales-deploy/incoming/opt20261128/residue_ids.json"
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({"generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(), "items": items}, fh, ensure_ascii=False, indent=1)
                tot = {k: sum(x[k] for x in items) for k in ("projects", "wizards", "review_tasks", "usage", "consumption")}
                print(f"PLAN users={len(items)}  totals={tot}")
                print("window:", items[0]["created"] if items else None, "->", items[-1]["created"] if items else None)
                print("plan file:", path)
                return 0
            if mode == "apply":
                path = sys.argv[2]
                data = json.load(open(path, encoding="utf-8"))
                ids = [x["id"] for x in data["items"]]
                # 双保险：清单里的 id 现在仍然满足 plan 的条件（时间窗 + 用户名模式），否则不删
                ok = []
                for uid in ids:
                    r = await conn.fetchrow(
                        "SELECT username, created_at FROM users WHERE id = $1 AND username LIKE 'test\\_user\\_%' ESCAPE '\\' AND created_at >= $2",
                        uid, SINCE)
                    if r is not None:
                        ok.append(uid)
                print(f"apply: {len(ok)} of {len(ids)} ids re-verified")
                res = await apply(conn, ok)
                print("APPLY", json.dumps({k: v for k, v in res.items() if k != "errors"}, ensure_ascii=False))
                for e in res["errors"][:10]:
                    print("  ERR", e)
                left = await conn.fetchval(
                    "SELECT count(*) FROM users WHERE username LIKE 'test\\_user\\_%' ESCAPE '\\' AND created_at >= $1", SINCE)
                print("remaining test_user_ since window:", left)
                return 0 if not res["left"] else 2
            print("usage: plan [out.json] | apply <ids.json>")
            return 1
        finally:
            await conn.close()

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
