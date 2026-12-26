from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session

from app.config import Settings


def database_url() -> URL:
    settings = Settings()
    return URL.create(
        "postgresql+psycopg",
        username=settings.postgres_user,
        password=(
            settings.postgres_password.get_secret_value()
            if settings.postgres_password is not None
            else None
        ),
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )


@lru_cache(maxsize=1)
def get_engine(url: URL) -> Engine:
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)


def get_session() -> Iterator[Session]:
    with Session(get_engine(database_url())) as session:
        yield session


DatabaseSession = Annotated[Session, Depends(get_session)]
