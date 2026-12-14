"""Production WSGI entry point for Waitress."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app import create_app


def create_production_app():
    try:
        database = make_url(os.environ.get("BMS_DATABASE_URI", ""))
    except ArgumentError:
        raise ValueError("BMS_DATABASE_URI must point to an initialized SQLite file.") from None
    if (
        database.drivername not in {"sqlite", "sqlite+pysqlite"}
        or not database.database
        or database.query
        or not Path(database.database).is_absolute()
        or not Path(database.database).is_file()
    ):
        raise ValueError("BMS_DATABASE_URI must point to an existing SQLite file by absolute path.")

    application = create_app({"ENVIRONMENT": "production", "DEBUG": False})
    application.config["TRUSTED_HOSTS"] = [urlsplit(application.config["PUBLIC_BASE_URL"]).hostname]
    return application


app = create_production_app()
