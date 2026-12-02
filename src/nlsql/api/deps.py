"""Request dependencies: who is calling.

Every data endpoint takes `user: CurrentUser`. The token comes from the
`Authorization: Bearer <token>` header (returned by POST /auth/login). The organisation and
user id used for tenant isolation always come from here, never from the request body.

Endpoints that need a permission (core/permissions.py) take `Depends(require("..."))` instead,
which is the same user, or 403.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

import anyio
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from nlsql.core.accounts import User, user_for_token
from nlsql.core.permissions import Permission

_bearer = HTTPBearer(auto_error=False)


async def bearer_token(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    if creds is None or not creds.credentials:
        raise HTTPException(401, "log in first", headers={"WWW-Authenticate": "Bearer"})
    return creds.credentials


async def current_user(token: Annotated[str, Depends(bearer_token)]) -> User:
    user = await anyio.to_thread.run_sync(user_for_token, token)
    if user is None:
        raise HTTPException(
            401, "session expired, log in again", headers={"WWW-Authenticate": "Bearer"}
        )
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require(permission: Permission) -> Callable[..., Awaitable[User]]:
    """Dependency: the current user, if they hold `permission`; else 403."""

    async def dep(user: CurrentUser) -> User:
        if not user.can(permission):
            raise HTTPException(403, f"you need the '{permission}' permission for this")
        return user

    return dep
