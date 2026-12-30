"""归档下线工具（``scripts/archive_bids.py``）单测用的假环境：临时 workspace + 假 asyncpg（SQLite 跑真 SQL）。

环境里没有 PostgreSQL（预发布的库也不能连），而归档工具「哪些文件可以删」的条件全写在 SQL 里。这里把
工具发给 asyncpg 的 SQL 翻译成 SQLite 能执行的写法，在**测试临时目录里的一个 SQLite 文件**上执行：

- ``$N`` 参数按值代入（字符串 / 时间加引号，数字原样）；
- ``col != ALL($n::text[])`` → ``col NOT IN (…)``、``col = ANY($n::text[])`` → ``col IN (…)``；
- ``now() - make_interval(days => $n)`` → 代入按当前时间算好的时间下界；
- ``GREATEST`` 注册成 SQLite 函数；``SELECT row_to_json(t) FROM x t WHERE …`` → ``SELECT t.* FROM x t WHERE …``。

翻译后还残留 PostgreSQL 专有写法（``::``、``$n``、``ANY(``、``ALL(``、``make_interval``）就直接报错，
不悄悄放过。时间列在 SQLite 里是不带时区的字符串，读出时解析成 datetime（UTC）。

**不连接任何数据库服务、不碰真实 workspace**：``NodeCtx`` 读的是临时目录里现写的一份 ``.env``
（``WORKSPACE_DIR`` / ``DATABASE_URL`` 都是测试值），``_import_asyncpg`` 换成返回这里的假连接。
真实 PostgreSQL 上的语法与行为由预发布彩排保证（24 号 runbook §七）。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable, CreateIndex
from sqlalchemy.dialects import postgresql

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation, Document

#: 测试用的归档口令（只进测试进程的环境变量，不是任何真实口令）
PASSPHRASE = "unit-test-passphrase"

_ARRAY = re.compile(r"([\w.]+)\s*(!=|=)\s*(ANY|ALL)\(\s*\$(\d+)::text\[\]\s*\)", re.IGNORECASE)
_INTERVAL = re.compile(r"now\(\)\s*-\s*make_interval\(\s*days\s*=>\s*\$(\d+)\s*\)", re.IGNORECASE)
_ROW_TO_JSON = re.compile(r"SELECT\s+row_to_json\(t\)\s+FROM\s+(\w+)\s+t\s+WHERE\s+(.+)$", re.IGNORECASE | re.DOTALL)
_PARAM = re.compile(r"\$(\d+)")
PG_ONLY_LEFT = ("::", "ANY(", "ALL(", "make_interval", "$")


def _literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, datetime):
        return "'" + value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f") + "'"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


def translate(sql: str, args: Iterable) -> str:
    """asyncpg 风格的 SQL（``$N`` 参数、``text[]`` 数组、``make_interval``）→ SQLite 可执行、无参数的 SQL。"""
    args = list(args)

    def array(match: re.Match) -> str:
        column, op, quantifier, index = match.group(1), match.group(2), match.group(3).upper(), int(match.group(4))
        if quantifier != ("ALL" if op == "!=" else "ANY"):
            # ``col != ANY(数组)`` 在 PostgreSQL 里只要数组有两个不同的值就恒为真（v1.5.0 之前归档工具里有两处
            # 这么写，「不在解析中」「计费已结算」两个条件因此不生效）——再出现就当场报错
            raise AssertionError("「不在集合里」要写成 != ALL、 「在集合里」要写成 = ANY：%s" % match.group(0))
        values = args[index - 1]
        if not isinstance(values, (list, tuple)) or not values:
            raise AssertionError("$%d 应该是非空列表：%r" % (index, values))
        listed = ", ".join(_literal(v) for v in values)
        return "%s NOT IN (%s)" % (column, listed) if op == "!=" else "%s IN (%s)" % (column, listed)

    def interval(match: re.Match) -> str:
        days = args[int(match.group(1)) - 1]
        return _literal(datetime.now(timezone.utc) - timedelta(days=days))

    sql = _ROW_TO_JSON.sub(lambda m: "SELECT t.* FROM %s t WHERE %s" % (m.group(1), m.group(2)), sql)
    sql = _ARRAY.sub(array, sql)
    sql = _INTERVAL.sub(interval, sql)
    sql = _PARAM.sub(lambda m: _literal(args[int(m.group(1)) - 1]), sql)
    leftovers = [token for token in PG_ONLY_LEFT if token in sql]
    if leftovers:
        raise AssertionError("SQL 里有测试翻译器不认识的 PostgreSQL 写法 %s：\n%s" % (leftovers, sql))
    return sql


class Record(dict):
    """asyncpg.Record 的替身：按列名取值；``*_at`` / ``last_activity`` 这些时间列解析成 datetime。"""

    def __init__(self, values: dict) -> None:
        super().__init__(values)

    def parsed(self) -> dict:
        out = {}
        for name, value in self.items():
            if isinstance(value, str) and (name.endswith("_at") or name == "last_activity"):
                try:
                    out[name] = datetime.fromisoformat(value)
                except ValueError:
                    out[name] = value
            else:
                out[name] = value
        return out


class FakeDb:
    """asyncpg 连接的替身：只有归档工具用到的 ``fetch`` / ``fetchrow`` / ``fetchval``（都是只读查询）。"""

    def __init__(self, db_path: Path) -> None:
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        # GREATEST：忽略 NULL（与 PostgreSQL 一致），全空才是 NULL
        self.conn.create_function(
            "GREATEST", -1, lambda *values: max((v for v in values if v is not None), default=None))

    async def fetch(self, sql: str, *args) -> list[Record]:
        cursor = self.conn.execute(translate(sql, args))
        names = [d[0] for d in cursor.description]
        return [Record(zip(names, row)).parsed() for row in cursor.fetchall()]

    async def fetchrow(self, sql: str, *args):
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args):
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def close(self) -> None:
        self.conn.close()


def fake_asyncpg(db_path: Path) -> SimpleNamespace:
    """``import asyncpg`` 的替身模块：``connect(dsn=…, timeout=…)`` 不连任何地方，直接给假连接。"""

    async def connect(**_kwargs) -> FakeDb:
        return FakeDb(db_path)

    return SimpleNamespace(connect=connect)


def _model_ddl(table) -> str:
    """模型表的建表语句：PostgreSQL 方言编译后换掉 SQLite 不认的类型（做法同 tests/blind_check_engine_db.py）。"""
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
    return ddl.replace("JSONB", "TEXT").replace("TIMESTAMP WITH TIME ZONE", "TIMESTAMP").replace("TIMESTAMPTZ", "TIMESTAMP")


def create_schema(engine: Engine) -> None:
    """归档工具的 SQL 会读到的表。四张暗标表按模型建（测试要用 ORM 往里写数据）；项目 / 审查 / 撰写 /
    生成 / 向导五张表工具只读其中几列，这里只建用到的列。"""
    model_tables = (
        Document.__table__, BlindCheckTask.__table__, BlindCheckItemResult.__table__, BlindCheckViolation.__table__,
    )
    bare_tables = (
        ("projects", "id TEXT PRIMARY KEY, user_id TEXT, updated_at TIMESTAMP"),
        ("review_tasks", "id TEXT PRIMARY KEY, project_id TEXT, status TEXT, billing_status TEXT, updated_at TIMESTAMP"),
        ("bid_writing_tasks", "id TEXT PRIMARY KEY, project_id TEXT, status TEXT, billing_status TEXT, updated_at TIMESTAMP"),
        ("bid_draft_tasks", "id TEXT PRIMARY KEY, project_id TEXT, status TEXT, billing_status TEXT, updated_at TIMESTAMP"),
        ("bid_wizards", "id TEXT PRIMARY KEY, project_id TEXT, status TEXT, updated_at TIMESTAMP"),
    )
    with engine.begin() as connection:
        for name, columns in bare_tables:
            connection.exec_driver_sql("CREATE TABLE %s (%s)" % (name, columns))
        for table in model_tables:
            connection.exec_driver_sql(_model_ddl(table))
            for index in sorted(table.indexes, key=lambda one: one.name):
                connection.exec_driver_sql(str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip())


class Sandbox:
    """一套临时环境：假的仓库目录（带一份假 .env）、workspace、暂存区、SQLite 库与访问它的同步会话。"""

    def __init__(self, root: Path, engine: Engine) -> None:
        self.root = root
        self.repo = root / "repo"
        self.ws = root / "workspace"
        self.staging = root / "staging"
        self.db_path = root / "db.sqlite"
        self.engine = engine
        self.session = Session(engine)

    def path(self, user_id: str, *parts: str) -> Path:
        return self.ws.joinpath(str(user_id), *parts)

    def blind_dir(self, user_id: str) -> Path:
        return self.path(user_id, "_blind_check")

    def annotated(self, user_id: str, task_id: str) -> Path:
        """批注件（文件名带格式版本，见 services/blind_check_annotate.py 的 annotated_target_path）。"""
        return self.blind_dir(user_id).joinpath("annotated", "%s.v2.docx" % task_id)

    def write(self, path: Path, data: bytes = b"content", *, age_days: float | None = None) -> Path:
        """写一个文件；``age_days`` 给了就把修改时间设到几天前（清扫与打包按 mtime 判断）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if age_days is not None:
            stamp = datetime.now(timezone.utc).timestamp() - age_days * 86400
            os.utime(path, (stamp, stamp))
        return path


def install_fake_openssl(archive, monkeypatch) -> None:
    """把 openssl 的加解密换成一个可逆的字节变换（只认 ``openssl enc …`` 这一种命令行，其余原样交给真的
    subprocess.run）。口令参与变换：用错口令「解密」得到的是坏 tar，验证这一关就会失败——与真 openssl 一致。"""
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if not (isinstance(cmd, (list, tuple)) and len(cmd) > 3 and list(cmd)[1] == "enc"):
            return real_run(cmd, *args, **kwargs)
        argv = list(cmd)
        operation, source, target = argv[2], Path(argv[argv.index("-in") + 1]), Path(argv[argv.index("-out") + 1])
        secret = (kwargs.get("env") or {}).get(archive.PASS_ENV, "")
        if operation == "-d" and secret != PASSPHRASE:
            return SimpleNamespace(returncode=1)
        key = hashlib.sha256(("archive-unit-test:" + secret).encode()).digest()
        data = source.read_bytes()
        target.write_bytes(bytes(b ^ key[n % len(key)] for n, b in enumerate(data)))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(archive.subprocess, "run", run)


def make_sandbox(tmp_path: Path, monkeypatch, archive) -> Sandbox:
    """建好临时环境并把归档工具的节点上下文指到这里。返回后 ``archive.NodeCtx()`` 读到的全是临时目录。"""
    root = tmp_path / "sandbox"
    repo, ws, staging = root / "repo", root / "workspace", root / "staging"
    (repo / "backend").mkdir(parents=True)
    ws.mkdir()
    staging.mkdir()
    env_file = repo / "backend" / ".env"
    env_file.write_text(
        "WORKSPACE_DIR=%s\nDATABASE_URL=postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none\n" % ws.as_posix(),
        encoding="utf-8",
    )
    monkeypatch.setenv("BJT_ARCHIVE_REPO", str(repo))
    monkeypatch.setenv("BJT_ARCHIVE_STAGING", str(staging))
    monkeypatch.setenv("BJT_ARCHIVE_PASS", PASSPHRASE)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none")
    db_path = root / "db.sqlite"
    engine = create_engine("sqlite:///" + db_path.as_posix(), connect_args={"check_same_thread": False})
    create_schema(engine)
    monkeypatch.setattr(archive, "_import_asyncpg", lambda: fake_asyncpg(db_path))
    sandbox = Sandbox(root, engine)
    ctx = archive.NodeCtx()
    # 保险：上下文真的指向临时目录（否则后面的删除就不是发生在测试目录里了）
    assert Path(ctx.ws_root) == ws.resolve() and Path(ctx.staging) == staging.resolve(), (ctx.ws_root, ctx.staging)
    assert ctx.env.get("WORKSPACE_DIR") == ws.as_posix()
    return sandbox


def days_ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


__all__ = [
    "PASSPHRASE", "FakeDb", "Record", "Sandbox", "create_schema", "days_ago", "fake_asyncpg", "install_fake_openssl",
    "make_sandbox", "translate",
]
