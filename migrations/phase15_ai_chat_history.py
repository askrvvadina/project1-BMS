"""Create the persistent AI conversation and message tables in SQLite."""

import argparse
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from app.models import AIConversation, AIMessage


def migrate(database_path: Path):
    path = database_path.resolve()
    if not path.is_file():
        raise ValueError("The existing SQLite database was not found.")
    engine = create_engine(URL.create("sqlite", database=str(path)), connect_args={"timeout": 30})
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            for model in (AIConversation, AIMessage):
                model.__table__.create(connection, checkfirst=True)
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    migrate(parser.parse_args().database)
