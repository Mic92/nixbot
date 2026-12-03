from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from .proc import LogWrite


@dataclass
class EffectsOptions:
    """Everything one effect run needs, passed by value.

    The CLI fills these from its file-based flags, the daemon directly.
    """

    # Repository / revision the effects are evaluated for.
    path: Path = field(default_factory=Path.cwd)
    repo: str = ""
    rev: str | None = None
    branch: str | None = None
    url: str | None = None
    tag: str | None = None
    # Take the tag from the commit when `tag` is unset. Local runs want
    # that; the daemon names the tag it runs for, and a tag pushed after
    # a branch run was queued must not turn it into a tag run.
    detect_tag: bool = True
    # "github", "gitea" or "gitlab": primaryRepo.forgeType.
    forge_type: str | None = None
    locked_url: str | None = None
    default_branch: str | None = None
    # Credentials and secrets, as values.
    secrets: dict[str, Any] | None = None
    git_token: str | None = None
    task_token: str | None = None
    # For nix's downloader while evaluating, which fetches e.g. the Git LFS
    # objects of a flake with inputs.self.lfs. Never given to the effect.
    netrc_file: Path | None = None
    # Hercules state API + project metadata.
    api_base_url: str | None = None
    # Called with the audiences the effect declares via idTokenAudiences,
    # once its derivation is evaluated. The daemon uses it to authorize
    # the run's task token for the id-token endpoint.
    bind_id_token_audiences: Callable[[list[str]], None] | None = None
    project_id: str | None = None
    project_path: str | None = None
    # Sandbox configuration.
    mountables_file: Path | None = None
    extra_nix_options: list[tuple[str, str]] = field(default_factory=list)
    extra_sandbox_paths: list[Path] = field(default_factory=list)
    # Runner-prepared pushable clone, mounted at the effect's
    # __nixbot_effect_checkout path.
    effect_checkout: Path | None = None
    # onEvent delivery: (kind, payload). Exposed as /run/event.json
    # and NIXBOT_* variables inside the sandbox.
    event: tuple[str, dict[str, Any]] | None = None
    # Line-wise sink for all child output (nix eval, bwrap, the effect).
    log: LogWrite | None = None
    debug: bool = False
    # Refresh flake metadata by default so remote flake refs always resolve
    # to the latest revision instead of a stale cached one.
    refresh: bool = True
