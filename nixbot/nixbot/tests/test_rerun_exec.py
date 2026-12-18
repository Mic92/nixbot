"""Tests for rerun_exec without a database."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from nixbot import rerun_exec

if TYPE_CHECKING:
    import pytest


async def test_rerun_names_tolerates_json_null_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check-effect rows store deps as JSON ``null`` (#326); restarting one
    push effect walked every row and called ``set(None)``. It must treat that
    as no dependencies instead of raising TypeError."""
    rows = [
        SimpleNamespace(name="push.default", status="succeeded", deps='["check/schedule.foo"]'),
        SimpleNamespace(name="check/schedule.foo", status="pending", deps="null"),
    ]

    async def fake_effects_for_build(pool: object, *, build_id: int) -> list[SimpleNamespace]:
        _ = (pool, build_id)
        return rows

    monkeypatch.setattr(rerun_exec.builds_q, "effects_for_build", fake_effects_for_build)
    o = SimpleNamespace(pool=None)
    build = SimpleNamespace(id_=1)
    names = await rerun_exec._rerun_names(o, build, "push.default")  # noqa: SLF001
    assert names == ["push.default"]
