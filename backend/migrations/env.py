from alembic import context
from app.core.config import Settings
from app.core.db import create_db_engine
from app.models import Base

config = context.config
url = config.get_main_option("sqlalchemy.url") or Settings().database_url


def run():
    if context.is_offline_mode():
        context.configure(
            url=url,
            target_metadata=Base.metadata,
            render_as_batch=True,
            literal_binds=True,
        )
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_db_engine(url)
    try:
        with engine.connect() as conn:
            is_sqlite = conn.dialect.name == "sqlite"
            if is_sqlite:
                raw_cur = conn.connection.dbapi_connection.cursor()
                try:
                    raw_cur.execute("PRAGMA foreign_keys=OFF")
                finally:
                    raw_cur.close()
            try:
                with conn.begin():
                    context.configure(
                        connection=conn,
                        target_metadata=Base.metadata,
                        render_as_batch=True,
                    )
                    with context.begin_transaction():
                        context.run_migrations()
                    if is_sqlite:
                        broken = conn.exec_driver_sql(
                            "PRAGMA foreign_key_check"
                        ).fetchall()
                        if broken:
                            raise RuntimeError(
                                f"SQLite foreign_key_check failed after migration: {broken}"
                            )
            finally:
                if is_sqlite:
                    raw_cur = conn.connection.dbapi_connection.cursor()
                    try:
                        raw_cur.execute("PRAGMA foreign_keys=ON")
                    finally:
                        raw_cur.close()
    finally:
        engine.dispose()


run()
