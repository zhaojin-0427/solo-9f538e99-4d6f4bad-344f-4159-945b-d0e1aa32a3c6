"""数据库引擎与会话管理。

数据库地址由环境变量 ``DATABASE_URL`` 决定，默认使用项目 ``data/`` 下的
SQLite 文件；Docker Compose 中指向容器内 ``/app/data/shenyin.db``。
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


def default_database_url() -> str:
    data_dir = Path(__file__).resolve().parent.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{data_dir / 'shenyin.db'}"


def database_url() -> str:
    return os.environ.get("DATABASE_URL") or default_database_url()


class Base(DeclarativeBase):
    pass


def make_engine(url: str | None = None):
    url = url or database_url()
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_engine(url, connect_args=connect_args, future=True)
    return engine


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True,
                        expire_on_commit=False)
