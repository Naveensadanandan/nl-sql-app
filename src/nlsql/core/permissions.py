"""What a user may do inside their organisation (table `user_permissions`, see core/app_db.py).

    semantic_layer:view   list the organisation's semantic layer (GET /semantic-layer)
    semantic_layer:edit   add, change, approve and reject terms (implies view)

The user who signs up (and so creates the organisation) gets OWNER_PERMISSIONS. There are no
invites in v0.1, so grants for anyone else go through the admin server
(PUT /admin/permissions). Permissions only gate the semantic-layer screens and API: answers
still use and show every usable definition, because every answer must be explained.
"""

from collections.abc import Iterable
from typing import Any, Literal, get_args

from psycopg import Cursor
from psycopg.rows import dict_row

from nlsql.core import app_db

Permission = Literal["semantic_layer:view", "semantic_layer:edit"]
ALL_PERMISSIONS: tuple[str, ...] = get_args(Permission)
OWNER_PERMISSIONS: tuple[str, ...] = ALL_PERMISSIONS
# Holding the key grants these too (edit without view would be unusable).
IMPLIES: dict[str, tuple[str, ...]] = {"semantic_layer:edit": ("semantic_layer:view",)}


def effective(granted: Iterable[str]) -> frozenset[str]:
    out = set(granted)
    for p in list(out):
        out.update(IMPLIES.get(p, ()))
    return frozenset(out)


def grant_owner(cur: Cursor[Any], user_id: str) -> None:
    """Grant OWNER_PERMISSIONS inside the caller's transaction (used at sign-up)."""
    cur.execute(
        app_db.q(
            "INSERT INTO {s}.user_permissions (user_id, permission, granted_by) "
            "SELECT %s, p, 'signup' FROM unnest(%s::text[]) AS p ON CONFLICT DO NOTHING"
        ),
        (user_id, list(OWNER_PERMISSIONS)),
    )


class UnknownUser(LookupError):
    pass


def set_permission(username: str, permission: str, granted: bool, by: str = "admin") -> None:
    """Grant or revoke one permission (admin server). Raises UnknownUser, ValueError."""
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"permission must be one of: {', '.join(ALL_PERMISSIONS)}")
    with app_db.connection() as conn, conn.cursor() as cur:
        cur.execute(
            app_db.q("SELECT user_id FROM {s}.users WHERE username = %s"),
            (username.strip().lower(),),
        )
        row = cur.fetchone()
        if row is None:
            raise UnknownUser(username)
        if granted:
            cur.execute(
                app_db.q(
                    "INSERT INTO {s}.user_permissions (user_id, permission, granted_by) "
                    "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING"
                ),
                (row[0], permission, by),
            )
        else:
            cur.execute(
                app_db.q("DELETE FROM {s}.user_permissions WHERE user_id = %s AND permission = %s"),
                (row[0], permission),
            )


def list_permissions(organisation_id: str | None = None) -> list[dict[str, object]]:
    """Users with their granted permissions (admin server), optionally for one organisation."""
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            app_db.q(
                "SELECT u.username, u.organisation_id, "
                "COALESCE(array_agg(p.permission ORDER BY p.permission) "
                "  FILTER (WHERE p.permission IS NOT NULL), '{{}}') AS permissions "
                "FROM {s}.users u LEFT JOIN {s}.user_permissions p USING (user_id) "
                "WHERE %s::text IS NULL OR u.organisation_id = %s "
                "GROUP BY u.username, u.organisation_id ORDER BY u.organisation_id, u.username"
            ),
            (organisation_id, organisation_id),
        )
        return list(cur.fetchall())
