"""Every revision upgrades, downgrades one step and upgrades again on Postgres (alembic-gauntlet)."""

from __future__ import annotations

import os

import pytest
from alembic.config import Config
from alembic_gauntlet.testing import MigrationConsistencyMixin, MigrationSchemaMixin
from sqlalchemy import MetaData
from sqlmodel import SQLModel

from treg import models  # noqa: F401 - populate SQLModel.metadata
from treg.maintenance import _alembic_config

pytestmark = pytest.mark.skipif(
    not os.environ["TREG_DATABASE_URL"].startswith("postgresql"), reason="Postgres only"
)


@pytest.fixture(scope="session")
def migration_db_url() -> str:
    return os.environ["TREG_DATABASE_URL"]


class TestMigrations(MigrationSchemaMixin, MigrationConsistencyMixin):
    # 0120 builds its index CONCURRENTLY in an autocommit block, which needs Alembic's own transactions.
    migration_transaction_mode = "alembic"

    @pytest.fixture
    def alembic_config(self) -> Config:
        return _alembic_config()

    @pytest.fixture
    def orm_metadata(self) -> MetaData:
        return SQLModel.metadata
