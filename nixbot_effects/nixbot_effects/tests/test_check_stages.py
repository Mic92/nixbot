"""Check-stage callbacks for push, event and scheduled effect checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nixbot_effects import eval as effects_eval
from nixbot_effects.options import EffectsOptions

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("checker", ["push", "event", "scheduled"])
async def test_check_effect_reports_evaluating_and_building_stages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    checker: str,
) -> None:
    stages: list[str] = []

    async def fake_effect_function(_opts: object) -> str:
        return "{}"

    async def fake_scheduled_effect_function(_opts: object) -> str:
        return "{}"

    async def fake_event_effect_function(_opts: object, _kind: str) -> str:
        return "{}"

    async def fake_instantiate_deps(
        _binding: str, _opts: object, _gcroot: object
    ) -> str:
        return "/nix/store/fake.drv"

    async def fake_build(_drv_path: str, _opts: object) -> None:
        return None

    monkeypatch.setattr(effects_eval, "effect_function", fake_effect_function)
    monkeypatch.setattr(
        effects_eval,
        "scheduled_effect_function",
        fake_scheduled_effect_function,
    )
    monkeypatch.setattr(
        effects_eval, "event_effect_function", fake_event_effect_function
    )
    monkeypatch.setattr(effects_eval, "instantiate_effect_deps", fake_instantiate_deps)
    monkeypatch.setattr(effects_eval, "build_derivation", fake_build)
    opts = EffectsOptions(path=tmp_path, on_stage=stages.append)
    if checker == "push":
        await effects_eval.check_effect(opts, "deploy")
    elif checker == "event":
        await effects_eval.check_event_effect(opts, "pull_request", "deploy")
    else:
        await effects_eval.check_scheduled_effect(opts, "nightly", "deploy")
    assert stages == ["evaluating", "building"]
