"""Fixtures for the safety suite: the whole application over ASGI (real composition root, risk engine, executor, paper broker), offline."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from app.platform.db import models as m
from app.platform.db.session import Database
from tests.stack_rig import TENANT, Rig, make_rig


@pytest.fixture
async def rig(sqlite_db: Database, tmp_path: Path) -> AsyncIterator[Rig]:
    async with make_rig(sqlite_db, tmp_path) as r:
        yield r


async def count(rig: Rig, model: Any) -> int:
    async with rig.stack.db.session(TENANT) as s:
        return int((await s.execute(select(func.count()).select_from(model))).scalar_one())


async def no_orders_anywhere(rig: Rig) -> bool:
    """The strongest form of "nothing was sent": no intent, order or fill row exists and the paper venue holds no position."""
    rows = [await count(rig, model) for model in (m.OrderIntentRow, m.OrderRow, m.FillRow)]
    return rows == [0, 0, 0] and await rig.stack.paper.positions() == []
