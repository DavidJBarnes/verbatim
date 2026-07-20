"""migration zero: create the entire Verbatim schema.

Revision ID: 0001
Revises:
Create Date: 2026-07-20

Migration zero creates every table from the declarative metadata using the bound
connection's dialect, so the migration and the ORM models can never drift for
the initial schema. Later schema changes are added as explicit incremental
migrations on top of this one.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from verbatim.core import models  # noqa: F401  (populates metadata)
from verbatim.core.db import Base

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create all tables, enum types, and indexes defined by the models."""
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    """Drop all tables and enum types."""
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
