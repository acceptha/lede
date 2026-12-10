import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# 모델 등록 — Base.metadata에 모든 테이블이 잡히도록 models를 import한다.
# app.db.session(엔진)은 import하지 않는다 — 마이그레이션은 아래에서 자기 엔진을 만든다.
from app.config import get_settings
from app.db import models  # noqa: F401  (import 부수효과로 테이블 등록)
from app.db.base import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# 접속 URL은 Settings 한 곳에서 읽는다. Settings의 우선순위가 곧
# "DATABASE_URL 환경변수 → .env → 기본값(@postgres)"이라, 환경변수로 덮어쓰는 기존 방식
# (호스트에서 DATABASE_URL=...@localhost:5433, 테스트의 TEST DB 주입)은 그대로 동작한다.
# os.getenv로 따로 읽지 않는 이유: 앱과 읽는 경로가 둘이면 어긋날 수 있고, Settings의
# 드라이버 검증(postgresql+asyncpg만 허용)도 건너뛰게 된다.
# `%`를 두 번 쓰는 이유: ini 값에서 %는 치환 문자라, 비밀번호에 %가 있으면(URL 인코딩) 깨진다.
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# autogenerate가 대상으로 삼을 metadata
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
