"""Fail-closed merge-preflight guard for hash chains and batch receipts.

Revision ID: 0014_merge_preflight_guard

Forward-only remediation for the destructive project merges in
``0008_project_path_identity`` / ``0009_project_path_codec_identity``.  This
migration changes no schema and mutates no rows: its upgrade runs the
read-only preflight in ``allbrain.storage.merge_preflight`` first and
aborts (leaving the database at ``0013_canonical_key``) when any event
hash chain is broken, when completed/claimed batch receipts or event-ID
claims conflict, or when a would-be merge group carries two hashed chains.
It never reanchors an integrity hash -- in particular a database already
at ``>= 0008`` / live ``0013`` with a seam-broken chain stays broken and
must be remediated manually, not silently rewritten here.

Canonical chain: ``0011_message_receipts`` ->
``0012_receipt_schema_validation`` -> ``0013_canonical_key`` ->
``0014_merge_preflight_guard`` (this revision).

``init_db`` additionally runs the same preflight before Alembic may cross
``0008``/``0009`` so an unsafe merge is refused before any mutation.

Downgrade is a no-op: the guard created nothing, so there is nothing to
undo (and downgrading must never appear to repair a broken chain).
"""

from __future__ import annotations

from alembic import op

from allbrain.storage.merge_preflight import run_merge_preflight

revision = "0014_merge_preflight_guard"
down_revision = "0013_canonical_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_merge_preflight(op.get_bind())


def downgrade() -> None:
    pass
