from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL, Connection

from app.config import Settings
from app.models import Base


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


def migrate(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=database_url(),
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        migrate(connection)
    else:
        engine = create_engine(database_url(), poolclass=pool.NullPool)
        try:
            with engine.connect() as connection:
                migrate(connection)
        finally:
            engine.dispose()
