"""Create the project, API key, and trace graph tables.

Span-to-span references (parent, root, link endpoints) are not foreign keys so
that batches can arrive out of order; spans and links cascade from traces.

Revision ID: kan_40_initial
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "kan_40_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("owner_user_id", sa.Text(), nullable=False),
        sa.Column(
            "capture_policy", sa.Text(), server_default="metadata-only", nullable=False
        ),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "capture_policy IN ('metadata-only', 'sampled', 'full')",
            name="ck_projects_capture_policy",
        ),
        sa.CheckConstraint("retention_days > 0", name="ck_projects_retention_days"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_api_keys_project_id", "api_keys", ["project_id"])
    op.create_table(
        "traces",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("external_trace_id", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), server_default="incomplete", nullable=False),
        sa.Column("health", sa.Text(), server_default="unknown", nullable=False),
        sa.Column("root_span_id", sa.String(length=16), nullable=True),
        sa.Column("total_latency_ms", sa.Double(), nullable=True),
        sa.Column("total_input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("total_output_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "estimated_cost_usd", sa.Numeric(precision=12, scale=6), nullable=True
        ),
        sa.Column("pipeline_version", sa.Text(), nullable=True),
        sa.Column("git_commit", sa.Text(), nullable=True),
        sa.Column(
            "tags",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("feedback_status", sa.Text(), server_default="none", nullable=False),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "feedback_status IN ('none', 'flagged', 'reviewed')",
            name="ck_traces_feedback_status",
        ),
        sa.CheckConstraint(
            "health IN ('healthy', 'degraded', 'failed', 'unknown')",
            name="ck_traces_health",
        ),
        sa.CheckConstraint("id ~ '^[0-9a-f]{32}$'", name="ck_traces_id_format"),
        sa.CheckConstraint(
            "status IN ('ok', 'error', 'incomplete')", name="ck_traces_status"
        ),
        sa.CheckConstraint("ended_at >= started_at", name="ck_traces_timing"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_traces_project_id_started_at", "traces", ["project_id", "started_at"]
    )
    op.create_index("ix_traces_started_at", "traces", ["started_at"])
    op.create_table(
        "spans",
        sa.Column("trace_id", sa.String(length=32), nullable=False),
        sa.Column("id", sa.String(length=16), nullable=False),
        sa.Column("parent_span_id", sa.String(length=16), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("component_key", sa.Text(), nullable=True),
        sa.Column("type", sa.Text(), server_default="custom", nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("latency_ms", sa.Double(), nullable=False),
        sa.Column("status", sa.Text(), server_default="ok", nullable=False),
        sa.Column("input_ref", sa.Text(), nullable=True),
        sa.Column("output_ref", sa.Text(), nullable=True),
        sa.Column("prompt_ref", sa.Text(), nullable=True),
        sa.Column("raw_response_ref", sa.Text(), nullable=True),
        sa.Column("model_provider", sa.Text(), nullable=True),
        sa.Column("model_name", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("component_version", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "estimated_cost_usd", sa.Numeric(precision=12, scale=6), nullable=True
        ),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "attributes",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint("id ~ '^[0-9a-f]{16}$'", name="ck_spans_id_format"),
        sa.CheckConstraint(
            "status IN ('ok', 'error', 'timeout', 'cancelled')", name="ck_spans_status"
        ),
        sa.CheckConstraint(
            "type IN ('llm', 'retrieval', 'reranker', 'tool', 'agent', 'transform', 'guardrail', 'custom')",
            name="ck_spans_type",
        ),
        sa.CheckConstraint(
            "ended_at >= started_at AND latency_ms >= 0", name="ck_spans_timing"
        ),
        sa.CheckConstraint("estimated_cost_usd >= 0", name="ck_spans_cost"),
        sa.CheckConstraint("input_tokens >= 0", name="ck_spans_input_tokens"),
        sa.CheckConstraint("output_tokens >= 0", name="ck_spans_output_tokens"),
        sa.CheckConstraint("parent_span_id <> id", name="ck_spans_not_own_parent"),
        sa.ForeignKeyConstraint(
            ["trace_id"],
            ["traces.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("trace_id", "id"),
    )
    op.create_index("ix_spans_trace_id_started_at", "spans", ["trace_id", "started_at"])
    op.create_table(
        "span_links",
        sa.Column("trace_id", sa.String(length=32), nullable=False),
        sa.Column("from_span_id", sa.String(length=16), nullable=False),
        sa.Column("to_span_id", sa.String(length=16), nullable=False),
        sa.Column(
            "relation", sa.Text(), server_default="consumes_output_of", nullable=False
        ),
        sa.CheckConstraint(
            "relation IN ('consumes_output_of', 'retries', 'follows')",
            name="ck_span_links_relation",
        ),
        sa.CheckConstraint("from_span_id <> to_span_id", name="ck_span_links_not_self"),
        sa.ForeignKeyConstraint(
            ["trace_id"],
            ["traces.id"],
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("trace_id", "from_span_id", "to_span_id", "relation"),
    )
    op.create_index(
        "ix_span_links_trace_id_to_span_id", "span_links", ["trace_id", "to_span_id"]
    )


def downgrade() -> None:
    op.drop_table("span_links")
    op.drop_table("spans")
    op.drop_table("traces")
    op.drop_table("api_keys")
    op.drop_table("projects")
