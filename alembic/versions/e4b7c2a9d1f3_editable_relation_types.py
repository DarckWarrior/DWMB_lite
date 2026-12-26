"""редактируемые типы связей

Revision ID: e4b7c2a9d1f3
Revises: c7a1e4f2b9d0
Create Date: 2026-12-25 22:30:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "e4b7c2a9d1f3"
down_revision: str | None = "c7a1e4f2b9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORK_TEMPLATES = ["movie", "series", "episode", "clip", "book", "audiobook", "song"]
VIDEO_TEMPLATES = ["movie", "series", "episode", "clip"]
BOOK_TEMPLATES = ["book", "audiobook"]

DEFAULT_RELATION_TYPES = [
    {
        "code": "related_to",
        "forward_label": "связано с",
        "reverse_label": "связано с",
        "hierarchical": False,
        "allowed_from": None,
        "allowed_to": None,
        "allowed_pairs": None,
        "description": "Произвольная связь",
        "sort_order": 0,
    },
    {
        "code": "contains",
        "forward_label": "содержит",
        "reverse_label": "входит в",
        "hierarchical": True,
        "allowed_from": ["album", "franchise", "series"],
        "allowed_to": [
            "audiobook",
            "book",
            "clip",
            "episode",
            "franchise",
            "movie",
            "series",
            "song",
        ],
        "allowed_pairs": [
            ["album", "song"],
            ["franchise", "audiobook"],
            ["franchise", "book"],
            ["franchise", "clip"],
            ["franchise", "episode"],
            ["franchise", "franchise"],
            ["franchise", "movie"],
            ["franchise", "series"],
            ["series", "episode"],
        ],
        "description": "Иерархия: коллекция → произведения, сериал → эпизоды, альбом → песни",
        "sort_order": 1,
    },
    {
        "code": "adaptation_of",
        "forward_label": "является экранизацией",
        "reverse_label": "имеет экранизацию",
        "hierarchical": False,
        "allowed_from": VIDEO_TEMPLATES,
        "allowed_to": BOOK_TEMPLATES,
        "allowed_pairs": None,
        "description": "Экранизация книги",
        "sort_order": 2,
    },
    {
        "code": "variant_of",
        "forward_label": "является вариантом",
        "reverse_label": "имеет вариант",
        "hierarchical": True,
        "allowed_from": ["audiobook"],
        "allowed_to": ["book"],
        "allowed_pairs": None,
        "description": "Аудиокнига является вариантом книги",
        "sort_order": 3,
    },
    {
        "code": "follows",
        "forward_label": "следует за",
        "reverse_label": "предшествует",
        "hierarchical": False,
        "allowed_from": WORK_TEMPLATES,
        "allowed_to": WORK_TEMPLATES,
        "allowed_pairs": None,
        "description": "Хронологическое продолжение",
        "sort_order": 4,
    },
    {
        "code": "spin_off_of",
        "forward_label": "является спин-оффом",
        "reverse_label": "имеет спин-офф",
        "hierarchical": False,
        "allowed_from": WORK_TEMPLATES,
        "allowed_to": WORK_TEMPLATES,
        "allowed_pairs": None,
        "description": "Спин-офф произведения",
        "sort_order": 5,
    },
    {
        "code": "member_of",
        "forward_label": "состав",
        "reverse_label": "входит в состав",
        "hierarchical": False,
        "allowed_from": ["artist"],
        "allowed_to": ["person"],
        "allowed_pairs": None,
        "description": "Участник группы или исполнительского коллектива",
        "sort_order": 6,
    },
    {
        "code": "performed_by",
        "forward_label": "исполняется",
        "reverse_label": "исполняет",
        "hierarchical": False,
        "allowed_from": ["album", "clip", "song"],
        "allowed_to": ["artist"],
        "allowed_pairs": None,
        "description": "Исполнитель альбома, песни или клипа",
        "sort_order": 7,
    },
    {
        "code": "directed_by",
        "forward_label": "снят режиссёром",
        "reverse_label": "режиссёр",
        "hierarchical": False,
        "allowed_from": VIDEO_TEMPLATES,
        "allowed_to": ["artist", "person"],
        "allowed_pairs": None,
        "description": "Режиссёр фильма, сериала или эпизода",
        "sort_order": 8,
    },
    {
        "code": "written_by",
        "forward_label": "написан сценаристом",
        "reverse_label": "сценарист",
        "hierarchical": False,
        "allowed_from": VIDEO_TEMPLATES,
        "allowed_to": ["artist", "person"],
        "allowed_pairs": None,
        "description": "Сценарист",
        "sort_order": 9,
    },
    {
        "code": "authored_by",
        "forward_label": "написан",
        "reverse_label": "автор",
        "hierarchical": False,
        "allowed_from": BOOK_TEMPLATES,
        "allowed_to": ["artist", "person"],
        "allowed_pairs": None,
        "description": "Автор книги",
        "sort_order": 10,
    },
    {
        "code": "starring",
        "forward_label": "в ролях",
        "reverse_label": "снимался в",
        "hierarchical": False,
        "allowed_from": VIDEO_TEMPLATES,
        "allowed_to": ["artist", "person"],
        "allowed_pairs": None,
        "description": "Актёрский состав",
        "sort_order": 11,
    },
    {
        "code": "narrated_by",
        "forward_label": "читает",
        "reverse_label": "диктор",
        "hierarchical": False,
        "allowed_from": ["audiobook"],
        "allowed_to": ["artist", "person"],
        "allowed_pairs": None,
        "description": "Диктор аудиокниги",
        "sort_order": 12,
    },
]


def upgrade() -> None:
    op.create_table(
        "relation_types",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("forward_label", sa.Text(), nullable=False),
        sa.Column("reverse_label", sa.Text(), nullable=False),
        sa.Column("hierarchical", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("allowed_from", JSONB(), nullable=True),
        sa.Column("allowed_to", JSONB(), nullable=True),
        sa.Column("allowed_pairs", JSONB(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_relation_types")),
        sa.UniqueConstraint("code", name=op.f("uq_relation_types_code")),
    )
    bind = op.get_bind()
    insert_sql = sa.text(
        """
        INSERT INTO relation_types
            (code, forward_label, reverse_label, hierarchical, allowed_from, allowed_to,
             allowed_pairs, description, is_system, sort_order)
        VALUES
            (:code, :forward_label, :reverse_label, :hierarchical, CAST(:allowed_from AS jsonb),
             CAST(:allowed_to AS jsonb), CAST(:allowed_pairs AS jsonb), :description, true, :sort_order)
        ON CONFLICT (code) DO NOTHING
        """
    )
    for item in DEFAULT_RELATION_TYPES:
        bind.execute(
            insert_sql,
            {
                "code": item["code"],
                "forward_label": item["forward_label"],
                "reverse_label": item["reverse_label"],
                "hierarchical": item["hierarchical"],
                "allowed_from": (
                    json.dumps(item["allowed_from"]) if item["allowed_from"] is not None else None
                ),
                "allowed_to": json.dumps(item["allowed_to"]) if item["allowed_to"] is not None else None,
                "allowed_pairs": (
                    json.dumps(item["allowed_pairs"]) if item["allowed_pairs"] is not None else None
                ),
                "description": item["description"],
                "sort_order": item["sort_order"],
            },
        )


def downgrade() -> None:
    op.drop_table("relation_types")
