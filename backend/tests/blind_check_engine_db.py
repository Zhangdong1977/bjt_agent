"""检查引擎单测用的内存库：没有 aiosqlite，就用同步 SQLite 会话包一层 async 壳。

环境里没有 ``aiosqlite``（预发布的 PG 也不能连），所以需要数据库的测试都在**内存 SQLite** 上跑真 SQL：
建表语句按模型的定义以 PostgreSQL 方言编译，再把 SQLite 不认的类型（JSONB / TIMESTAMPTZ）换掉后执行。
SQLAlchemy 的 JSONB 在读写两端做序列化，换成 TEXT 列后照样能往返。

- ``memory_engine()``：三张表（任务、逐项结果、违规记录）按**模型**建好的引擎
- ``AsyncSessionShim``：同步会话的 async 壳（execute / add / add_all / commit / rollback / refresh / flush），
  签名与引擎、接口用到的 ``AsyncSession`` 子集一致
- ``migration_engine()``：同样三张表，但按**迁移 056 的 SQL** 建（给「迁移与模型一致」的测试用）

SQLite 不支持行锁（``FOR UPDATE`` 被忽略）、不强制外键：这两点由真实的 PG 环境保证，这里只验语句能跑、结果对。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from sqlalchemy import Engine, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable

from backend.models import BlindCheckItemResult, BlindCheckTask, BlindCheckViolation

MIGRATION_056 = Path(__file__).resolve().parents[1] / "migrations" / "056_blind_check_scheme_results.sql"
TABLES = (BlindCheckTask.__table__, BlindCheckItemResult.__table__, BlindCheckViolation.__table__)
RESULT_TABLES = ("blind_check_item_results", "blind_check_violations")


class AsyncSessionShim:
    """同步会话的 async 壳。``session`` 是底层 ``Session``，测试里直接用它查库断言。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    async def execute(self, statement):
        return self.session.execute(statement)

    def add(self, value) -> None:
        self.session.add(value)

    def add_all(self, values: Iterable) -> None:
        self.session.add_all(values)

    async def commit(self) -> None:
        self.session.commit()

    async def rollback(self) -> None:
        self.session.rollback()

    async def refresh(self, value) -> None:
        self.session.refresh(value)

    async def flush(self) -> None:
        self.session.flush()

    async def close(self) -> None:
        self.session.close()


def _sqlite_ddl(table) -> str:
    """模型表的建表语句（PostgreSQL 方言编译 → 换掉 SQLite 不认的类型）。"""
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
    return ddl.replace("JSONB", "TEXT").replace("TIMESTAMP WITH TIME ZONE", "TIMESTAMP").replace("TIMESTAMPTZ", "TIMESTAMP")


def memory_engine(tables: Iterable = TABLES) -> Engine:
    """按模型在内存 SQLite 里建表（含模型上登记的索引）。

    单连接 + 不限线程（``StaticPool`` + ``check_same_thread=False``）：FastAPI TestClient 在别的工作线程里跑
    接口，同一个内存库要跨线程看得到；测试都是串行访问，不会并发用同一个连接。
    """
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as connection:
        for table in tables:
            connection.exec_driver_sql(_sqlite_ddl(table))
            for index in sorted(table.indexes, key=lambda one: one.name):
                connection.exec_driver_sql(
                    str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
                )
    return engine


def migration_statements(sql: str) -> list[str]:
    """迁移 SQL 拆成可逐条执行的语句：去掉 ``COMMENT ON``（SQLite 没有）与 ``--`` 注释，
    换掉 SQLite 不认的类型与函数。"""
    lines = [
        re.sub(r"--[^\n]*", "", line)
        for line in sql.splitlines()
        if not line.lstrip().upper().startswith("COMMENT ON")
    ]
    text = "\n".join(lines).replace("JSONB", "TEXT").replace("TIMESTAMPTZ", "TIMESTAMP")
    text = text.replace("now()", "CURRENT_TIMESTAMP")
    return [part.strip() for part in text.split(";") if part.strip()]


def migration_engine(sql: str | None = None) -> Engine:
    """按迁移 056 的 SQL 在内存 SQLite 里建出逐项结果与违规记录两张表（任务表按模型建，迁移 056 不建它）。"""
    engine = memory_engine((BlindCheckTask.__table__,))
    source = sql if sql is not None else MIGRATION_056.read_text(encoding="utf-8")
    with engine.begin() as connection:
        for statement in migration_statements(source):
            connection.exec_driver_sql(statement)
    return engine


def table_schema(engine: Engine, table: str) -> dict[str, list[tuple]]:
    """一张表在库里的结构：列（名字、类型、非空、是否主键、默认值）、索引（名字、列、是否唯一）、
    外键（列、目标表、目标列、删除规则）。"""
    with engine.connect() as connection:
        # 默认值去掉引号再比：模型写 server_default="true" 编译成 DEFAULT 'true'，迁移写 DEFAULT TRUE，在 PG 上等价
        columns = [
            (row[1], row[2].upper(), bool(row[3]), bool(row[5]), (row[4] or "").strip("'\"").strip("(").strip(")").upper())
            for row in connection.exec_driver_sql("PRAGMA table_info(%s)" % table)
        ]
        indexes = []
        for index in connection.exec_driver_sql("PRAGMA index_list(%s)" % table):
            names = tuple(
                row[2] for row in connection.exec_driver_sql("PRAGMA index_info(%s)" % index[1])
            )
            indexes.append((index[1].lower(), names, bool(index[2])))
        foreign_keys = [
            (row[3], row[2], row[4], (row[6] or "NO ACTION").upper())
            for row in connection.exec_driver_sql("PRAGMA foreign_key_list(%s)" % table)
        ]
    return {"columns": columns, "indexes": sorted(indexes), "foreign_keys": sorted(foreign_keys)}


__all__ = [
    "MIGRATION_056",
    "RESULT_TABLES",
    "TABLES",
    "AsyncSessionShim",
    "memory_engine",
    "migration_engine",
    "migration_statements",
    "table_schema",
]
