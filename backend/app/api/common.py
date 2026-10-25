"""Shared plumbing for the dashboard API: the composed stack, the acting user, typed confirmations, number formatting.

Mutating endpoints take a JSON body (even when it only carries a confirmation). There is no CORS middleware, so a page on another
origin cannot send a JSON ``POST`` to this API from a browser: that is the CSRF defence for the self-host edition, which has no
login. With auth enabled (Module 8) every action is attributed to the signed-in user; with ``auth_mode=none`` to ``user:owner``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.api.deps import tenant_id_dep

if TYPE_CHECKING:
    from app.composition import Stack

OWNER = "user:owner"


def stack_dep(request: Request) -> Stack:
    stack: Stack | None = getattr(request.app.state, "stack", None)
    if stack is None:
        raise HTTPException(status_code=503, detail="the application stack is not configured")
    return stack


def actor_dep(request: Request, _tenant: uuid.UUID = Depends(tenant_id_dep)) -> str:
    principal = getattr(request.state, "principal", None)
    return OWNER if principal is None else str(principal.actor)


class Body(BaseModel):
    """Request bodies reject unknown fields: a typo in a safety setting must be an error, not a silent no-op."""

    model_config = ConfigDict(extra="forbid")


def money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def stamp(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def clean(value: Any) -> Any:
    """JSON-safe copy of stored payloads (Decimals and datetimes become strings)."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [clean(v) for v in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"unknown {what}")
