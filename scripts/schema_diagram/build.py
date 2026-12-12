#!/usr/bin/env python3
"""Write schema.html, a diagram of the app's tables, from the live Django models.

    uv run python scripts/schema_diagram/build.py
    firefox --headless --no-remote --profile <empty dir> --window-size=5000,2000 \
        --screenshot schema-tables.png file://$PWD/scripts/schema_diagram/schema.html

Append ``#overview`` to the URL for the keys-only overview. The page draws at 2x, so crop the
surrounding whitespace afterwards. Placement is fixed in LAYOUT below; columns, keys, and
constraints come from the models, so the diagram can't drift from the schema.
"""

import json
import os
import sys
from pathlib import Path

import django

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pisa.settings")
os.environ.setdefault("SECRET_KEY", "schema-diagram")
django.setup()

from django.apps import apps  # noqa: E402
from django.db import connection, models  # noqa: E402

# (column, model label, group). Tables stack top to bottom within a column.
LAYOUT = [
    (0, "homework.Course", "roster"),
    (1, "homework.Enrollment", "roster"),
    (1, "homework.Assignment", "content"),
    (2, "auth.User", "roster"),
    (2, "homework.Problem", "content"),
    (3, "homework.ProblemBlock", "content"),
    (3, "homework.ProblemSourceFile", "files"),
    (3, "homework.Submission", "grading"),
    (4, "homework.LeanSourceFile", "files"),
]

# auth_user has more columns than are worth drawing.
USER_COLUMNS = {"id", "username", "email", "first_name", "last_name", "is_staff"}


def _describe_constraint(constraint) -> str:
    if isinstance(constraint, models.UniqueConstraint):
        return f"UNIQUE ({', '.join(constraint.fields)})"
    return f"CHECK {constraint.name}"


def _table(model, column: int, group: str) -> dict:
    meta = model._meta  # noqa: SLF001
    indexed = {name for index in meta.indexes for name in index.fields}
    rows = []
    hidden = 0
    for field in meta.concrete_fields:
        if model is apps.get_model("auth.User") and field.name not in USER_COLUMNS:
            hidden += 1
            continue
        badges = []
        if field.primary_key:
            badges.append("PK")
        if field.is_relation:
            badges.append("FK")
        if field.unique and not field.primary_key:
            badges.append("UQ")
        if field.name in indexed:
            badges.append("IDX")
        rows.append(
            {
                "name": field.column,
                # SQLite stores JSON as text; say what the column means instead.
                "type": (
                    "json"
                    if isinstance(field, models.JSONField)
                    else field.db_type(connection) or ""
                ),
                "badges": badges,
                "null": field.null,
                "fk": (
                    field.related_model._meta.db_table  # noqa: SLF001
                    if field.is_relation
                    else None
                ),
            }
        )
    notes = [_describe_constraint(c) for c in meta.constraints]
    notes += [f"UNIQUE ({', '.join(fields)})" for fields in meta.unique_together]
    notes += [f"INDEX ({', '.join(index.fields)})" for index in meta.indexes]
    if hidden:
        notes.append(f"+ {hidden} more Django auth columns")
    return {
        "table": meta.db_table,
        "model": model.__name__,
        "column": column,
        "group": group,
        "rows": rows,
        "notes": notes,
    }


def main() -> None:
    tables = [
        _table(apps.get_model(label), column, group) for column, label, group in LAYOUT
    ]
    template = (HERE / "template.html").read_text()
    out = template.replace("/*SCHEMA*/[]", json.dumps(tables, indent=1))
    (HERE / "schema.html").write_text(out)
    print(f"Wrote {HERE / 'schema.html'} ({len(tables)} tables)")


if __name__ == "__main__":
    main()
