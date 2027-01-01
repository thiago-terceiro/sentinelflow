"""Add unique constraint to audit_records (investigation_id, sequence_no).

Revision ID: 20261022_000005
Revises: 20260902_000004
Create Date: 2026-10-22 00:00:05
"""

from __future__ import annotations

from alembic import op

# revision identifiers, used by Alembic.
revision = "20261022_000005"
down_revision = "20260902_000004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            WITH dup_investigations AS (
                SELECT investigation_id
                FROM audit_records
                GROUP BY investigation_id, sequence_no
                HAVING COUNT(*) > 1
            ),
            renumbered AS (
                SELECT
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY investigation_id
                        ORDER BY sequence_no ASC, created_at ASC, id ASC
                    ) AS new_seq
                FROM audit_records
                WHERE investigation_id IN (SELECT investigation_id FROM dup_investigations)
            )
            UPDATE audit_records AS a
            SET sequence_no = r.new_seq
            FROM renumbered AS r
            WHERE a.id = r.id AND a.sequence_no IS DISTINCT FROM r.new_seq
            """
        )
    op.create_unique_constraint(
        "uq_audit_records_investigation_sequence",
        "audit_records",
        ["investigation_id", "sequence_no"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_audit_records_investigation_sequence",
        "audit_records",
        type_="unique",
    )
