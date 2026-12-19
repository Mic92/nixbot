"""Service configuration models.

Ported from nixbot.models with all buildbot couplings removed:
no `Interpolate.to_buildbot`, no buildbot step construction, no
master/worker options. nixbot is a single service, so options that
only made sense for the buildbot master/worker split are gone.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping  # noqa: TC003
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    PrivateAttr,
    field_validator,
    model_validator,
)
from pydantic_core import CoreSchema, core_schema


class ConfigError(Exception):
    """Raised on invalid or inconsistent configuration."""


@dataclass
class RepoFilters:
    repo_allowlist: list[str] | None = None
    user_allowlist: list[str] | None = None
    topic: str | None = None


def read_secret_file(secret_file: Path) -> str:
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory is None:
        return secret_file.read_text().rstrip()
    return Path(directory).joinpath(secret_file).read_text().rstrip()


def resolve_credential_path(path: Path | None) -> Path | None:
    """Relative secret paths are systemd LoadCredential names. Resolve
    them against $CREDENTIALS_DIRECTORY (mirrors read_secret_file)."""
    if path is None or path.is_absolute():
        return path
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory is None:
        return path
    return Path(directory) / path


# Note that serialization isn't correct, as there is no way to *rename* the
# field `nix_type` to `_type`. One must always specify `by_alias=True`, such
# as `model_dump(by_alias=True)`. Relevant issue:
# https://github.com/pydantic/pydantic/issues/8379
class Interpolate(BaseModel):
    """A string with placeholder interpolation, set from repo config.

    Kept for config-format compatibility with the buildbot-era
    `Interpolate` (`{"_type": "interpolate", "value": ...}`). The service
    substitutes placeholders itself when running post-build steps.
    """

    model_config = ConfigDict(populate_by_name=True)

    nix_type: str = Field(alias="_type")
    value: str

    def __init__(self, value: str, **kwargs: Any) -> None:  # noqa: ARG002
        super().__init__(nix_type="interpolate", value=value)


class TokenForgeConfig(BaseModel):
    """Shared token/OAuth/SSH options for token-authenticated forges
    (Gitea, GitLab). Subclasses only differ in defaults and the config
    key used in error messages."""

    _config_key: ClassVar[str]

    filters: RepoFilters = Field(default_factory=RepoFilters)

    token_file: Path

    oauth_id: str | None = None
    oauth_secret_file: Path | None = None

    ssh_private_key_file: Path | None = None
    ssh_known_hosts_file: Path | None = None

    @property
    def token(self) -> str:
        return read_secret_file(self.token_file)

    @property
    def oauth_secret(self) -> str:
        if self.oauth_secret_file is None:
            msg = (
                f"{self._config_key}.oauth_id is set but "
                f"{self._config_key}.oauth_secret_file is missing"
            )
            raise ConfigError(msg)
        return read_secret_file(self.oauth_secret_file)

    model_config = ConfigDict(
        extra="forbid",
        ignored_types=(property,),
    )


class GiteaConfig(TokenForgeConfig):
    _config_key: ClassVar[str] = "gitea"

    instance_url: str
    token_file: Path = Field(default=Path("gitea-token"))


class GitlabConfig(TokenForgeConfig):
    _config_key: ClassVar[str] = "gitlab"

    instance_url: str = "https://gitlab.com"
    token_file: Path = Field(default=Path("gitlab-token"))


class PullBasedRepository(BaseModel):
    name: str
    default_branch: str
    url: str
    poll_interval: int = 60

    ssh_private_key_file: Path | None = None
    ssh_known_hosts_file: Path | None = None


class PullBasedConfig(BaseModel):
    repositories: dict[str, PullBasedRepository]
    poll_spread: int | None = None


class GitHubConfig(BaseModel):
    """GitHub App configuration (App auth only. Token mode was dropped)."""

    id: int
    secret_key_file: Path
    # Overridable for GitHub Enterprise and integration tests.
    api_url: str = "https://api.github.com"
    webhook_secret_file: Path = Field(default=Path("github-webhook-secret"))

    filters: RepoFilters = Field(default_factory=RepoFilters)

    oauth_id: str | None = None
    oauth_secret_file: Path | None = None

    @property
    def webhook_secret(self) -> str:
        return read_secret_file(self.webhook_secret_file)

    @property
    def oauth_secret(self) -> str:
        if self.oauth_secret_file is None:
            msg = "github.oauth_id is set but github.oauth_secret_file is missing"
            raise ConfigError(msg)
        return read_secret_file(self.oauth_secret_file)

    model_config = ConfigDict(
        extra="forbid",
        ignored_types=(property,),
    )


class OIDCMappingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Identity claim for admin/viewer matching. Defaults to the stable
    # "sub": a mutable claim like preferred_username would let a user
    # who can edit it hijack someone else's admin entry.
    username: str = "sub"
    groups: str | None = None


class OIDCConfig(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        ignored_types=(property,),
    )

    name: str
    discovery_url: str
    client_id: str
    scope: list[str]
    mapping: OIDCMappingConfig = Field(default_factory=OIDCMappingConfig)

    client_secret_file: Path = Field(default=Path("oidc-client-secret"))

    @property
    def client_secret(self) -> str:
        return read_secret_file(self.client_secret_file)


class WorkloadIdentityConfig(BaseModel):
    """nixbot as OIDC issuer for effect workload identity
    (docs/WORKLOAD_IDENTITY.md)."""

    model_config = ConfigDict(extra="forbid")

    enable: bool = True
    # Operator-provided PEM RSA private key; auto-generated and rotated
    # in the state dir when unset.
    signing_key_file: Path | None = None
    token_ttl: int = 300
    # Rotation interval for the auto-generated key, in days.
    key_rotation_days: int = 30


class BuildStoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    oidc_audience: str | None = None
    # Environment variable that carries the token file path to nix.
    credential_env: str = "NIX_GRPC_TOKEN_FILE"

    # Repositories this store serves, as "owner/repo" or an fnmatch
    # pattern ("owner/*"). Empty means every repository.
    repos: list[str] = []

    def serves(self, repo: str) -> bool:
        if not self.repos:
            return True
        return any(fnmatch.fnmatchcase(repo, pattern) for pattern in self.repos)


class PrApprovalConfig(BaseModel):
    """Hold pull requests from outside contributors until a maintainer
    approves them (docs/GITHUB.md). GitHub only: the decision uses the
    webhook's `author_association`."""

    model_config = ConfigDict(extra="forbid")

    enable: bool = False
    trusted_associations: list[str] = [
        "OWNER",
        "MEMBER",
        "COLLABORATOR",
        "CONTRIBUTOR",
    ]


class PostBuildStep(BaseModel):
    name: str
    environment: Mapping[str, str | Interpolate]
    command: list[str | Interpolate]
    warn_only: bool = False


class UploaderConfig(BaseModel):
    """Binary-cache push command receiving batches of store paths
    (built intermediates and final outputs) on argv or stdin."""

    model_config = ConfigDict(extra="forbid")

    name: str
    command: list[str | Interpolate]
    environment: Mapping[str, str | Interpolate] = {}
    paths_via: Literal["argv", "stdin", "stream"] = "argv"


def glob_to_regex(glob: str) -> re.Pattern:
    return re.compile(glob.replace("*", ".*").replace("?", "."))


class BranchConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    match_glob: str = Field(
        validation_alias="matchGlob", serialization_alias="matchGlob"
    )
    register_gcroots: bool = Field(
        validation_alias="registerGCRoots", serialization_alias="registerGCRoots"
    )
    update_outputs: bool = Field(
        validation_alias="updateOutputs", serialization_alias="updateOutputs"
    )

    match_regex: re.Pattern | None = Field(default=None, exclude=True)

    def model_post_init(self, __context: dict | None = None, /) -> None:
        self.match_regex = glob_to_regex(self.match_glob or "")

    def __or__(self, other: BranchConfig) -> BranchConfig:
        # A branch may match several globs; OR the boolean settings.
        # The first config's match_glob is kept (lookups already happened).
        return BranchConfig(
            match_glob=self.match_glob,
            register_gcroots=self.register_gcroots or other.register_gcroots,
            update_outputs=self.update_outputs or other.update_outputs,
        )


class BranchConfigDict(dict[str, BranchConfig]):
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls, handler(dict[str, BranchConfig])
        )

    def lookup_branch_config(self, branch: str | None) -> BranchConfig | None:
        if branch is None:
            return None
        ret = None
        for branch_config in self.values():
            if (
                branch_config.match_regex is not None
                and branch_config.match_regex.fullmatch(branch)
            ):
                if ret is None:
                    ret = branch_config
                else:
                    ret |= branch_config
        return ret

    def check_lookup(
        self,
        default_branch: str,
        branch: str | None,
        fn: Callable[[BranchConfig], bool],
    ) -> bool:
        branch_config = self.lookup_branch_config(branch)
        return branch == default_branch or (
            branch_config is not None and fn(branch_config)
        )

    def do_run(self, default_branch: str, branch: str | None) -> bool:
        return self.check_lookup(default_branch, branch, lambda _: True)

    def do_register_gcroot(self, default_branch: str, branch: str | None) -> bool:
        return self.check_lookup(default_branch, branch, lambda bc: bc.register_gcroots)

    def do_update_outputs(self, default_branch: str, branch: str | None) -> bool:
        return self.check_lookup(default_branch, branch, lambda bc: bc.update_outputs)


class GatedEffectLane(BaseModel):
    """One admission lane for effect checks."""

    model_config = ConfigDict(extra="forbid")

    pattern: str
    # How many checks matching `pattern` may run at once. 1 serializes them.
    concurrency: int = Field(default=1, ge=1)
    _compiled_pattern: re.Pattern[str] = PrivateAttr()

    @property
    def compiled_pattern(self) -> re.Pattern[str]:
        return self._compiled_pattern

    @model_validator(mode="after")
    def _compile_pattern(self) -> GatedEffectLane:
        try:
            self._compiled_pattern = re.compile(self.pattern)
        except re.error as e:
            msg = f"invalid regex {self.pattern!r}: {e}"
            raise ValueError(msg) from e
        return self


class Config(BaseModel):
    """Top-level configuration for the nixbot service."""

    model_config = ConfigDict(extra="forbid", ignored_types=(property,))

    # Either an inline DSN or a file containing it (for remote databases
    # whose password must not land in the world-readable nix store).
    db_url: str | None = None
    db_url_file: Path | None = None
    build_systems: list[str]
    eval_systems: list[str] = []
    # Keep the historic "default." attribute prefix (and the status
    # contexts derived from it) for deployments predating its removal.
    legacy_attr_prefix: bool = False
    url: str

    # Webhook URL may differ from the UI URL (e.g. split ingress).
    webhook_base_url: str | None = None

    @field_validator("url", "webhook_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        # Joined with absolute paths everywhere. A trailing slash
        # produces double-slash URLs (the state API 404s on them).
        return value.rstrip("/") if value is not None else None

    # Directory for persistent clones, worktrees, logs, gc-roots, keys.
    state_dir: Path = Path("/var/lib/nixbot")

    eval_max_memory_size: int = 4096
    admins: list[str] = []
    # Private visibility for non-forge logins. Key/rule syntax in
    # docs/OIDC.md, semantics in auth.can_view_private.
    private_repo_viewers: dict[str, list[str]] = {}
    eval_worker_count: int | None = None
    # Concurrent evaluations (global). Default matches today's global eval lock.
    eval_concurrency: int = 1
    # See EvalSettings.command.
    eval_command: list[str] = ["nix-eval-jobs"]
    # Writable in the eval sandbox and shared by every project, for an
    # evaluator with a persistent cache.
    eval_writable_paths: list[Path] = []
    # Global cap on concurrent attribute builds; None = derive from CPU count.
    build_concurrency: int | None = None
    # Admission lanes alongside eval_concurrency/build_concurrency
    # (not an effects_* runner setting). Regex search is unanchored: use ^/$
    # when needed. First matching lane wins; an empty list disables gating.
    # Slots are process-local to the single work dispatcher.
    gated_effect_lanes: list[GatedEffectLane] = []

    @field_validator("gated_effect_lanes", mode="before")
    @classmethod
    def _expand_lane_strings(cls, lanes: Any) -> Any:
        if isinstance(lanes, list):
            return [
                {"pattern": lane} if isinstance(lane, str) else lane for lane in lanes
            ]
        return lanes

    build_store: BuildStoreConfig | None = None
    # Stores for individual repositories, consulted before `build_store`.
    build_stores: list[BuildStoreConfig] = []

    gitea: GiteaConfig | None = None
    gitlab: GitlabConfig | None = None
    github: GitHubConfig | None = None
    pull_based: PullBasedConfig | None = None
    oidc: OIDCConfig | None = None
    workload_identity: WorkloadIdentityConfig = Field(
        default_factory=WorkloadIdentityConfig
    )
    outputs_path: Path | None = None
    post_build_steps: list[PostBuildStep] = []
    uploaders: list[UploaderConfig] = []
    failed_build_report_limit: int = (
        47  # Default: 50 total - 3 reserved for eval/build/effects
    )
    # Commit status context prefix. Buildbot-nix migrations can set
    # "buildbot" to keep existing branch protection rules working.
    status_context_prefix: str = "nixbot"
    branches: BranchConfigDict = BranchConfigDict({})
    # Outside /nix/var/nix/gcroots (e.g. dev setups) nix-store
    # --add-root registers indirect roots, so any writable dir works.
    gcroots_dir: Path = Path("/nix/var/nix/gcroots/per-user/nixbot")

    effects_per_repo_secrets: dict[str, str] = {}
    effects_extra_sandbox_paths: list[Path] = []
    # JSON file with named mountables effects may request via
    # __hci_effect_mounts: {name: {source, readOnly, condition}}.
    effects_mountables_file: Path | None = None
    # nix options for the effect's private daemon, e.g. allowed-uris.
    effects_extra_nix_options: dict[str, str] = {}
    show_trace_on_failure: bool = False
    pr_approval: PrApprovalConfig = Field(default_factory=PrApprovalConfig)
    cache_failed_builds: bool = False
    allow_unauthenticated_control: bool = False
    # Reverse-proxy auth header for the authenticated username (e.g. X-Remote-User).
    proxy_auth_header: str | None = None
    build_max_silent_time: int = 60 * 20  # stop stuck builds after 20 minutes
    build_timeout: int = 60 * 60 * 3  # 3 hours default for nix build
    # Wall-clock limit for one nix-eval-jobs run. A hung evaluation
    # would otherwise hold the global eval slot forever.
    eval_timeout: int = 60 * 60

    # Per-attribute log size cap in bytes. Head and tail kept on truncation.
    log_size_limit: int = 64 * 1024 * 1024
    # Build/log retention horizon in days.
    retention_days: int = 90
    # Session cookie lifetime in seconds (default 30 days).
    session_lifetime: int = 30 * 24 * 60 * 60
    # TTL for the per-user accessible-repo-set cache in seconds.
    repo_acl_cache_ttl: int = 60 * 60
    # First retry delay for work that failed on a flaky forge, doubled per attempt.
    work_retry_backoff: float = 30

    http_port: int = 8010
    http_unix_socket: Path | None = None
    # Also bind the TCP port when a unix socket is configured. Off by
    # default because the TCP listener would bypass the TLS proxy.
    http_listen: bool = False

    @model_validator(mode="after")
    def _uploaders_need_local_outputs(self) -> Config:
        # Outputs stay in the remote store.
        if (self.build_store is not None or self.build_stores) and self.uploaders:
            msg = "build_store and uploaders cannot be combined"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _per_repo_stores_are_scoped(self) -> Config:
        # A store in `build_stores` without `repos` would shadow every
        # later entry and silently become the default; say so instead.
        for store in self.build_stores:
            if not store.repos:
                msg = "build_stores entries need `repos`; use `build_store` for the default"
                raise ValueError(msg)
        return self

    def store_for(self, repo: str) -> BuildStoreConfig | None:
        """The build store for `repo` ("owner/repo"): the first matching
        entry in `build_stores`, else the instance-wide `build_store`."""
        for store in self.build_stores:
            if store.serves(repo):
                return store
        return self.build_store

    @classmethod
    def load(cls, path: Path) -> Config:
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            msg = f"Failed to load config from {path}: {e}"
            raise ConfigError(msg) from e
        return cls.model_validate(data)


class ScheduleWhen(BaseModel):
    """Hercules CI schedule specification.

    Defines when a scheduled effect should run, similar to cron.
    All times are in UTC.
    """

    minute: int | None = None
    hour: int | list[int] | None = None
    dayOfWeek: list[str] | None = Field(default=None)  # noqa: N815
    dayOfMonth: list[int] | None = Field(default=None)  # noqa: N815

    def resolved(self, schedule_name: str = "") -> dict[str, Any]:
        """Resolve to concrete cron-like fields.

        An unset minute gets a deterministic pseudo-random default
        seeded by the schedule name (thundering-herd avoidance). An
        unset hour means every hour, like Hercules.
        Day-of-week names are normalized to integers (Mon=0 .. Sun=6).
        """
        fields: dict[str, Any] = {}
        seed = int(hashlib.sha256(schedule_name.encode()).hexdigest(), 16)

        fields["minute"] = self.minute if self.minute is not None else seed % 60
        fields["hour"] = self.hour if self.hour is not None else list(range(24))

        if self.dayOfWeek is not None:
            day_map = {
                "Mon": 0,
                "Tue": 1,
                "Wed": 2,
                "Thu": 3,
                "Fri": 4,
                "Sat": 5,
                "Sun": 6,
            }
            fields["dayOfWeek"] = [day_map[d] for d in self.dayOfWeek]

        if self.dayOfMonth is not None:
            fields["dayOfMonth"] = self.dayOfMonth

        return fields


class ScheduledEffectConfig(BaseModel):
    """A scheduled effect definition from the flake."""

    name: str
    when: ScheduleWhen
    effects: list[str]
