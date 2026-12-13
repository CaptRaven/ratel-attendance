"""merge media posts and overtime heads

Revision ID: r2s3t4u5v6w7
Revises: m0e1d2i3a4p5, q1r2s3t4u5v6
Create Date: 2026-12-13 00:00:00.000000

"""
from typing import Union
from alembic import op

revision: str = 'r2s3t4u5v6w7'
down_revision: Union[tuple, None] = ('m0e1d2i3a4p5', 'q1r2s3t4u5v6')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
