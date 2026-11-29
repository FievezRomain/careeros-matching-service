"""Create engines for the service-owned database and migrations."""

from sqlalchemy import Engine, create_engine


def create_database_engine(database_url: str) -> Engine:
    return create_engine(database_url, pool_pre_ping=True, hide_parameters=True)
