"""Control endpoint tests: authz gating, CSRF, admin toggle."""

# ruff: noqa: PLR2004 (literal values in test assertions are fine)

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from nixbot.api_tokens import ApiTokenStore
from nixbot.auth import AuthzConfig, User
from nixbot.bootstrap import build_service
from nixbot.config import PostBuildStep
from nixbot.db_gen import builds as builds_q
from nixbot.events import BuildResult, ChangeEvent, NullStatusReporter
from nixbot.executor import attribute_log_path
from nixbot.recovery import settle_already_built
from nixbot.service import RetryingReporter, repo_info
from nixbot.status import StatusPostError, _raise_for_status
from nixbot.visibility import AccessCache, VisibilityService
from nixbot.web.control_routes import (
    create_control_api_router,
    create_control_router,
)
from nixbot.web.token_routes import create_token_router
from nixbot.work_queue import MAX_WORK_ATTEMPTS, work_retry_delay

from .support import (
    WebHarness,
    db_pool,
    insert_build,
    insert_project,
    make_config,
    web_harness,
)
from .test_visibility import FakeFetcher

pytestmark = pytest.mark.usefixtures("fresh_work_queue")

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from fastapi import FastAPI

AUTHZ = AuthzConfig(admins=["github:root"])

ROOT = User(provider="github", username="root")
ALICE = User(provider="github", username="alice")  # PR author
MALLORY = User(provider="gitea", username="alice")  # same name, wrong forge


@dataclass
class FakeBackend:
    restarted: list[int] = field(default_factory=list)
    attr_restarts: list[tuple[int, str]] = field(default_factory=list)
    effect_restarts: list[tuple] = field(default_factory=list)
    effect_cancels: list[tuple] = field(default_factory=list)
    cancelled: list[int] = field(default_factory=list)
    attr_cancels: list[tuple[int, str]] = field(default_factory=list)
    scheduled_runs: list[tuple[int, str, str, str]] = field(default_factory=list)
    refreshes: int = 0
    activated: list[int] = field(default_factory=list)
    approvals: list[tuple[int, int, str | None]] = field(default_factory=list)

    async def approve_pr(
        self, project_id: int, pr_number: int, actor: str | None
    ) -> None:
        self.approvals.append((project_id, pr_number, actor))

    async def restart_build(self, build_id: int) -> None:
        self.restarted.append(build_id)

    async def restart_attribute(self, build_id: int, attr: str) -> None:
        self.attr_restarts.append((build_id, attr))

    async def restart_effects(
        self,
        build_id: int,
        name: str | None = None,
        kind: str = "push",
    ) -> None:
        self.effect_restarts.append(
            (build_id, name) if kind == "push" else (build_id, name, kind)
        )

    async def cancel_effects(
        self, build_id: int, name: str | None = None, kind: str = "push"
    ) -> None:
        self.effect_cancels.append((build_id, name, kind))

    async def cancel_build(self, build_id: int) -> None:
        self.cancelled.append(build_id)

    async def cancel_attribute(self, build_id: int, attr: str) -> None:
        self.attr_cancels.append((build_id, attr))

    async def refresh_projects(self) -> None:
        self.refreshes += 1

    async def project_activated(self, project_id: int) -> None:
        self.activated.append(project_id)

    async def run_scheduled_now(
        self, project_id: int, schedule_name: str, effect: str, when_spec: str
    ) -> int:
        self.scheduled_runs.append((project_id, schedule_name, effect, when_spec))
        return len(self.scheduled_runs)


@pytest.fixture(scope="module")
async def postgres_dsn(postgres_dsn: str) -> str:
    await seed(postgres_dsn)
    return postgres_dsn


async def seed(dsn: str) -> None:
    async with db_pool(dsn) as pool:
        project_id = await insert_project(pool, forge_repo_id="ctl-1")
        build_id = await insert_build(
            pool,
            project_id,
            status="failed",
            pr_number=7,
            pr_author="github:alice",
        )
        await pool.execute(
            """
            INSERT INTO scheduled_effects
                (project_id, schedule_name, effect, when_spec) VALUES
              ($1, 'nightly', 'deploy', '{}')
            """,
            project_id,
        )
        await pool.execute(
            """
            INSERT INTO build_attributes (build_id, attr, system, status) VALUES
              ($1, 'good', 'x', 'succeeded'),
              ($1, 'bad1', 'x', 'failed'),
              ($1, 'bad2', 'x', 'dependency_failed'),
              ($1, 'pkgs/o k?#100%', 'x', 'succeeded')
            """,
            build_id,
        )
        await pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status) "
            "VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'deploy', 'failed')",
            build_id,
        )
        await pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status,"
            " payload) VALUES ((SELECT project_id FROM builds WHERE id = $1),"
            " 'comment', $1, 'apply', 'succeeded', '{}'),"
            " ((SELECT project_id FROM builds WHERE id = $1),"
            " 'comment', $1, 'plan', 'pending', '{}')",
            build_id,
        )
        # Queue for the mass-cancel tests: two pending, one running.
        queued_project = await insert_project(
            pool, name="qwidget", forge_repo_id="ctl-q"
        )
        await insert_build(pool, queued_project, number=1, status="pending")
        await insert_build(pool, queued_project, number=2, status="pending")
        await insert_build(
            pool, queued_project, number=3, status="building", started=True
        )


BACKEND = FakeBackend()


@pytest.fixture(scope="module")
def harness(postgres_dsn: str) -> Iterator[WebHarness]:
    def configure(app: FastAPI) -> None:
        ctx = app.state.web_context
        ctx.authz = AUTHZ
        app.include_router(create_control_router(ctx, BACKEND, AUTHZ, "http://test"))
        app.include_router(
            create_control_api_router(ctx, BACKEND, AUTHZ, "http://test")
        )
        ctx.token_store = ApiTokenStore(ctx.pool)
        app.include_router(create_token_router(ctx, ctx.token_store, "http://test"))

    with web_harness(postgres_dsn, configure=configure) as h:
        yield h


def test_control_buttons_hidden_without_permission(harness: WebHarness) -> None:
    url = "/repos/github/acme/widget/builds/1"
    assert ">restart</button>" not in harness.get(url).text
    assert ">restart</button>" not in harness.get(url, MALLORY).text
    assert ">restart</button>" in harness.get(url, ROOT).text
    assert ">restart</button>" in harness.get(url, ALICE).text


def test_admin_can_restart_and_cancel(harness: WebHarness) -> None:
    assert (
        harness.post("/repos/github/acme/widget/builds/1/restart", ROOT).status_code
        == 303
    )
    assert len(BACKEND.restarted) == 1
    assert (
        harness.post("/repos/github/acme/widget/builds/1/cancel", ROOT).status_code
        == 303
    )
    assert len(BACKEND.cancelled) == 1
    assert (
        harness.post(
            "/repos/github/acme/widget/builds/1/attrs/x86_64-linux.ok/cancel",
            ROOT,
        ).status_code
        == 303
    )
    assert BACKEND.attr_cancels == [(1, "x86_64-linux.ok")]


def test_pr_author_can_control_own_pr(harness: WebHarness) -> None:
    assert (
        harness.post("/repos/github/acme/widget/builds/1/restart", ALICE).status_code
        == 303
    )
    # Same username on another forge: rejected.
    assert (
        harness.post("/repos/github/acme/widget/builds/1/restart", MALLORY).status_code
        == 403
    )


def test_repo_writer_can_control_without_admin_or_authorship(
    harness: WebHarness,
) -> None:
    """A user with forge write access to the repo may restart/cancel even
    when they are neither an instance admin nor the PR author (issue
    #52)."""
    frank = User(provider="github", username="frank")
    grace = User(provider="github", username="grace")  # read-only
    ctx = harness.ctx
    saved_visibility = ctx.visibility
    ctx.visibility = VisibilityService(
        ctx.pool,
        AUTHZ,
        fetcher=FakeFetcher(
            grants={"github:frank": frozenset({"github:ctl-1"})},
            writable_grants={"github:frank": frozenset({"github:ctl-1"})},
        ),
        cache=AccessCache(ttl=3600),
    )
    try:
        BACKEND.restarted.clear()
        # Buttons show for the writer on the build page.
        page = harness.get("/repos/github/acme/widget/builds/1", frank).text
        assert ">restart</button>" in page
        assert "effects/cancel?name=plan&amp;kind=comment" in page
        assert "effects/cancel?name=apply" not in page
        assert "effects/restart?name=apply&amp;kind=comment" in page
        # And the control endpoint accepts the request.
        assert (
            harness.post(
                "/repos/github/acme/widget/builds/1/restart", frank
            ).status_code
            == 303
        )
        assert len(BACKEND.restarted) == 1
        # A user without write access is still rejected.
        assert (
            harness.post(
                "/repos/github/acme/widget/builds/1/restart", grace
            ).status_code
            == 403
        )
    finally:
        ctx.visibility = saved_visibility


def test_approve_pr_requires_writer_not_author(harness: WebHarness) -> None:
    """The PR-author rule that allows restart must not allow approving
    one's own gated PR."""
    ctx = harness.ctx
    project_id = harness.run(
        ctx.pool.fetchval("SELECT id FROM projects WHERE forge_repo_id = 'ctl-1'")
    )
    harness.run(
        ctx.pool.execute(
            "INSERT INTO pr_approvals (project_id, pr_number, pending) VALUES"
            ' ($1, 7, \'{"pr_author": "github:alice", "commit_sha": "abc"}\')',
            project_id,
        )
    )
    try:
        assert (
            "approve CI</button>"
            not in harness.get("/repos/github/acme/widget", ALICE).text
        )
        assert (
            "approve CI</button>" in harness.get("/repos/github/acme/widget", ROOT).text
        )
        url = "/repos/github/acme/widget/pulls/7/approve"
        assert harness.post(url).status_code == 403
        assert harness.post(url, ALICE).status_code == 403
        assert harness.post(url, ROOT).status_code == 303
        assert harness.post(f"/api{url}", ROOT).json() == {
            "pr_number": 7,
            "action": "approve",
        }
        assert BACKEND.approvals == [(project_id, 7, "github:root")] * 2
    finally:
        harness.run(
            ctx.pool.execute(
                "DELETE FROM pr_approvals WHERE project_id = $1", project_id
            )
        )


def test_cancel_all_requires_admin(harness: WebHarness) -> None:
    BACKEND.cancelled.clear()
    assert harness.post("/builds/cancel-all").status_code == 403
    assert harness.post("/builds/cancel-all", ALICE).status_code == 403
    assert BACKEND.cancelled == []


def test_cancel_all_cancels_pending_and_running_builds(harness: WebHarness) -> None:
    BACKEND.cancelled.clear()
    response = harness.post("/builds/cancel-all", ROOT)
    assert response.status_code == 303
    assert response.headers["location"] == "/builds"
    queued = harness.run(
        harness.ctx.pool.fetch(
            "SELECT id FROM builds"
            " WHERE status IN ('pending', 'evaluating', 'building')"
        )
    )
    assert sorted(BACKEND.cancelled) == sorted(r["id"] for r in queued)
    assert len(BACKEND.cancelled) == 3


def test_cancel_all_button_admin_only(harness: WebHarness) -> None:
    assert "cancel all" in harness.get("/builds", ROOT).text
    assert "cancel all" not in harness.get("/builds", ALICE).text
    assert "cancel all" not in harness.get("/builds").text


def test_csrf_cross_origin_rejected(harness: WebHarness) -> None:
    response = harness.post(
        "/repos/github/acme/widget/builds/1/restart",
        ROOT,
        origin="https://evil.example.com",
    )
    assert response.status_code == 403


def test_restart_single_attribute(harness: WebHarness) -> None:
    BACKEND.attr_restarts.clear()
    assert (
        harness.post(
            "/repos/github/acme/widget/builds/1/attrs/bad1/restart", ROOT
        ).status_code
        == 303
    )
    assert [a for _, a in BACKEND.attr_restarts] == ["bad1"]


def test_restart_unknown_attribute_is_404(harness: WebHarness) -> None:
    BACKEND.attr_restarts.clear()
    response = harness.post(
        "/repos/github/acme/widget/builds/1/attrs/ghost/restart", ROOT
    )
    assert response.status_code == 404
    assert BACKEND.attr_restarts == []


def test_restart_attribute_with_special_chars_redirects_encoded(
    harness: WebHarness,
) -> None:
    """Attrs containing / % ? # must match the route and come back
    percent-encoded in the redirect Location header."""
    BACKEND.attr_restarts.clear()
    attr = "pkgs/o k?#100%"
    encoded = "pkgs/o%20k%3F%23100%25"
    response = harness.post(
        f"/repos/github/acme/widget/builds/1/attrs/{encoded}/restart", ROOT
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/logs/{encoded}")
    assert [a for _, a in BACKEND.attr_restarts] == [attr]


def project_enabled(harness: WebHarness) -> bool:
    pool = harness.ctx.pool
    return harness.run(
        pool.fetchval("SELECT enabled FROM projects WHERE forge_repo_id = 'ctl-1'")
    )


def test_admin_project_toggle(harness: WebHarness) -> None:
    # Non-admin rejected.
    assert harness.post("/admin/repos/1/toggle", ALICE).status_code == 403

    before = project_enabled(harness)
    assert harness.post("/admin/repos/1/toggle", ROOT).status_code == 303
    assert project_enabled(harness) != before

    # The dashboard filter survives a toggle.
    response = harness.post("/admin/repos/1/toggle", ROOT, data={"q": "wid get"})
    assert response.status_code == 303
    assert response.headers["location"] == "/?q=wid%20get"


def test_toggle_activates_newly_enabled_project(harness: WebHarness) -> None:
    """Regression for #82: enabling a repo must immediately register
    its webhook and reconcile it, not wait for the next restart."""
    BACKEND.activated.clear()
    # Ensure the project starts disabled.
    if project_enabled(harness):
        assert harness.post("/admin/repos/1/toggle", ROOT).status_code == 303
    BACKEND.activated.clear()

    assert harness.post("/admin/repos/1/toggle", ROOT).status_code == 303
    assert project_enabled(harness) is True
    assert BACKEND.activated == [1]

    # Disabling must not trigger activation.
    assert harness.post("/admin/repos/1/toggle", ROOT).status_code == 303
    assert project_enabled(harness) is False
    assert BACKEND.activated == [1]


def test_run_schedule(harness: WebHarness) -> None:
    url = "/repos/github/acme/widget/schedules/run"
    data = {"schedule": "nightly", "effect": "deploy"}
    # Non-admin rejected.
    assert harness.post(url, ALICE, data=data).status_code == 403
    assert BACKEND.scheduled_runs == []

    response = harness.post(url, ROOT, data=data)
    assert response.status_code == 303
    assert response.headers["location"] == "/repos/github/acme/widget/effects"
    assert BACKEND.scheduled_runs == [(1, "nightly", "deploy", "{}")]

    # Unknown schedule is a 404, not an enqueue.
    assert (
        harness.post(url, ROOT, data={"schedule": "nope", "effect": "x"}).status_code
        == 404
    )
    assert len(BACKEND.scheduled_runs) == 1

    # Cross-origin rejected.
    assert harness.post(url, ROOT, data=data, origin="http://evil").status_code == 403


def test_api_run_schedule(harness: WebHarness) -> None:
    """The JSON twin of the run-now button, with the same rules."""
    url = "/api/repos/github/acme/widget/schedules/nightly/effects/deploy/run"
    before = len(BACKEND.scheduled_runs)
    assert harness.post(url).status_code == 403
    assert harness.post(url, ALICE).status_code == 403
    assert len(BACKEND.scheduled_runs) == before

    response = harness.post(url, ROOT)
    assert response.status_code == 200
    assert response.json() == {"run_id": before + 1, "action": "run"}
    assert BACKEND.scheduled_runs[-1] == (1, "nightly", "deploy", "{}")

    unknown = "/api/repos/github/acme/widget/schedules/nightly/effects/nope/run"
    assert harness.post(unknown, ROOT).status_code == 404
    assert len(BACKEND.scheduled_runs) == before + 1


def test_schedules_are_listed_on_the_effects_page(harness: WebHarness) -> None:
    """The Schedules table and its run-now button live under the effects
    tab, not on the builds page."""
    repo = harness.get("/repos/github/acme/widget", ROOT).text
    effects = harness.get("/repos/github/acme/widget/effects", ROOT).text
    assert "Schedules" not in repo
    assert "run now" not in repo
    assert "Schedules" in effects
    assert "run now" in effects
    assert "run now" not in harness.get("/repos/github/acme/widget/effects").text
    # A filtered list is about runs, not about the schedule definitions.
    filtered = harness.get("/repos/github/acme/widget/effects?status=failed", ROOT)
    assert "Schedules" not in filtered.text


def test_repo_refresh(harness: WebHarness) -> None:
    # Anonymous rejected: discovery hits forge APIs.
    assert harness.post("/admin/repos/refresh").status_code == 403
    assert BACKEND.refreshes == 0

    # Any logged-in user may refresh, not only admins.
    response = harness.post("/admin/repos/refresh", ALICE, data={"q": "wid get"})
    assert response.status_code == 303
    assert response.headers["location"] == "/?q=wid%20get"
    assert BACKEND.refreshes == 1

    # Cross-origin rejected.
    assert (
        harness.post("/admin/repos/refresh", ROOT, origin="http://evil").status_code
        == 403
    )
    assert BACKEND.refreshes == 1


def test_api_enable_disable(harness: WebHarness) -> None:
    assert (
        harness.post("/api/repos/github/acme/widget/disable", ALICE).status_code == 403
    )

    response = harness.post("/api/repos/github/acme/widget/disable", ROOT)
    assert response.status_code == 200
    assert response.json() == {"owner": "acme", "name": "widget", "enabled": False}
    assert project_enabled(harness) is False
    # Idempotent: repeating is fine.
    assert (
        harness.post("/api/repos/github/acme/widget/disable", ROOT).status_code == 200
    )
    BACKEND.activated.clear()
    assert harness.post("/api/repos/github/acme/widget/enable", ROOT).status_code == 200
    assert project_enabled(harness) is True
    # Enabling via the API activates the project (webhook + reconcile).
    assert BACKEND.activated == [1]
    assert harness.post("/api/repos/github/acme/nope/enable", ROOT).status_code == 404


def test_api_restart_and_cancel(harness: WebHarness) -> None:
    BACKEND.restarted.clear()
    BACKEND.cancelled.clear()

    assert (
        harness.post("/api/repos/github/acme/widget/builds/1/restart").status_code
        == 403
    )
    assert BACKEND.restarted == []

    response = harness.post("/api/repos/github/acme/widget/builds/1/restart", ROOT)
    assert response.status_code == 200
    assert response.json() == {"number": 1, "action": "restart"}
    assert len(BACKEND.restarted) == 1

    response = harness.post("/api/repos/github/acme/widget/builds/1/cancel", ROOT)
    assert response.status_code == 200
    assert response.json() == {"number": 1, "action": "cancel"}
    assert len(BACKEND.cancelled) == 1

    assert (
        harness.post(
            "/api/repos/github/acme/widget/builds/99/restart", ROOT
        ).status_code
        == 404
    )


# --- personal API tokens ---------------------------------------------


def test_api_token_lifecycle(harness: WebHarness) -> None:
    pool = harness.ctx.pool
    store = ApiTokenStore(pool)

    async def run() -> None:
        token = await store.create(ALICE, "laptop")
        assert token.startswith("bnix_")
        # Stored only as hash.
        stored = await pool.fetchval(
            "SELECT token_hash FROM api_tokens WHERE name = 'laptop'"
        )
        assert token not in stored
        # Authenticates as owner.
        assert await store.authenticate(token) == ALICE
        assert await store.authenticate("bnix_wrong") is None
        assert await store.authenticate("malformed") is None
        # Expired token rejected.
        expired = await store.create(
            ALICE, "old", expires_at=datetime.now(tz=UTC) - timedelta(days=1)
        )
        assert await store.authenticate(expired) is None
        # Revocation: immediate, owner-only.
        tokens = await store.list_for(ALICE)
        laptop = next(t for t in tokens if t.name == "laptop")
        assert not await store.revoke(ROOT, laptop.id)  # not the owner
        assert await store.revoke(ALICE, laptop.id)
        assert await store.authenticate(token) is None

    harness.run(run())


def test_expired_api_tokens_pruned(harness: WebHarness) -> None:
    """Expired tokens are deleted, not kept forever cluttering
    /settings and the api_tokens table."""
    pool = harness.ctx.pool
    store = ApiTokenStore(pool)

    async def run() -> None:
        stale = await store.create(
            ALICE, "stale", expires_at=datetime.now(tz=UTC) - timedelta(days=1)
        )
        assert await store.authenticate(stale) is None
        assert all(t.name != "stale" for t in await store.list_for(ALICE))
        count = await pool.fetchval(
            "SELECT count(*) FROM api_tokens WHERE name = 'stale'"
        )
        assert count == 0

    harness.run(run())


def test_token_creation_with_expiry(harness: WebHarness) -> None:
    def create(data: dict[str, str]) -> httpx.Response:
        return harness.post("/settings/tokens", ALICE, data=data)

    assert create({"name": "ci", "expires_days": "7"}).status_code == 200
    store = harness.ctx.token_store
    assert store is not None
    tokens = harness.run(store.list_for(ALICE))
    ci = next(t for t in tokens if t.name == "ci")
    assert ci.expires_at is not None
    delta = ci.expires_at - datetime.now(tz=UTC)
    assert timedelta(days=6) < delta <= timedelta(days=7)

    # Expiry stays optional.
    assert create({"name": "forever"}).status_code == 200
    tokens = harness.run(store.list_for(ALICE))
    assert next(t for t in tokens if t.name == "forever").expires_at is None

    # Invalid values rejected.
    assert create({"name": "bad", "expires_days": "x"}).status_code == 400
    assert create({"name": "bad", "expires_days": "-1"}).status_code == 400
    assert create({"name": "bad", "expires_days": "999999999999"}).status_code == 400


def test_proxy_user_can_manage_api_tokens(harness: WebHarness) -> None:
    ctx = harness.ctx
    store = ctx.token_store
    assert store is not None
    old_proxy_auth_header = ctx.proxy_auth_header
    ctx.proxy_auth_header = "X-Remote-User"
    proxy_user = User(provider="proxy", username="alice@example.com")
    headers = {"X-Remote-User": proxy_user.username}
    try:
        settings = harness.get("/settings", headers=headers)
        assert settings.status_code == 200
        assert proxy_user.qualified in settings.text

        created = harness.post(
            "/settings/tokens",
            data={"name": "proxy-client"},
            headers=headers,
        )
        assert created.status_code == 200
        tokens = harness.run(store.list_for(proxy_user))
        token = next(t for t in tokens if t.name == "proxy-client")

        revoked = harness.post(f"/settings/tokens/{token.id}/revoke", headers=headers)
        assert revoked.status_code == 303
        assert all(t.id != token.id for t in harness.run(store.list_for(proxy_user)))
    finally:
        ctx.proxy_auth_header = old_proxy_auth_header


def test_bearer_token_cannot_manage_api_tokens(harness: WebHarness) -> None:
    store = harness.ctx.token_store
    assert store is not None
    token = harness.run(store.create(ALICE, "no-token-chaining"))
    headers = {"Authorization": f"Bearer {token}"}

    assert harness.get("/settings", headers=headers).status_code == 403
    assert (
        harness.post(
            "/settings/tokens", data={"name": "chained"}, headers=headers
        ).status_code
        == 403
    )


def test_api_token_controls_build(harness: WebHarness) -> None:
    ctx = harness.ctx
    store = ApiTokenStore(ctx.pool)
    ctx.token_store = store

    token = harness.run(store.create(ALICE, "api"))
    BACKEND.restarted.clear()
    response = harness.post(
        "/repos/github/acme/widget/builds/1/restart",
        origin="",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 303  # PR author via token
    assert len(BACKEND.restarted) == 1

    bad = harness.post(
        "/repos/github/acme/widget/builds/1/restart",
        origin="",
        headers={"Authorization": "Bearer bnix_invalid"},
    )
    assert bad.status_code == 403


# --- service composition smoke test -----------------------------------


async def test_build_service_composition(postgres_dsn: str, tmp_path: Path) -> None:
    config = make_config(postgres_dsn, tmp_path / "state")
    service, app = await build_service(config)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ci.test"
        ) as client:
            assert (await client.get("/health")).text == "ok"
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/metrics")).status_code == 200
            # Webhooks 404 without forge configuration.
            assert (
                await client.post("/webhooks/github", content=b"{}")
            ).status_code == 404
            # Control endpoints present and gated.
            assert (
                await client.post("/repos/github/acme/widget/builds/1/cancel")
            ).status_code == 403
    finally:
        await service.pool.close()


def skip_reeval(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the restart reset, not the re-evaluation."""

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("nixbot.restart_dispatch._reeval", noop)


async def test_restart_removes_stale_logs(
    postgres_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart drops the previous run's log metadata and on-disk file
    at reset time, so the pending row does not show stale output."""
    skip_reeval(monkeypatch)
    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(pool, forge_repo_id="78", url="http://x")
        build_id = await insert_build(
            pool, project_id, commit_sha="c1", tree_hash="t1", status="failed"
        )
        await pool.execute(
            "INSERT INTO build_attributes (build_id, attr, status, log_size) "
            "VALUES ($1, 'x86_64-linux.a', 'failed', 9)",
            build_id,
        )
        log_file = attribute_log_path(config.state_dir, build_id, "x86_64-linux.a")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_bytes(b"stale log")

        await service.restart_build(build_id)
        await service.drain_work()

        assert (
            await pool.fetchval(
                "SELECT log_size FROM build_attributes WHERE build_id = $1", build_id
            )
            == 0
        )
        assert not log_file.exists()
    finally:
        await pool.close()


async def test_restart_clears_failed_cache(
    postgres_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_reeval(monkeypatch)
    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(pool, forge_repo_id="77", url="http://x")
        build_id = await insert_build(
            pool, project_id, commit_sha="c1", tree_hash="t1", status="failed"
        )
        await pool.execute(
            "INSERT INTO build_attributes (build_id, attr, system, drv_path, "
            "status) VALUES ($1, 'x86_64-linux.a', 'x86_64-linux', "
            "'/nix/store/a.drv', 'failed')",
            build_id,
        )
        await pool.execute(
            "INSERT INTO failed_builds (project_id, derivation, timestamp, url) "
            "VALUES ($1, '/nix/store/a.drv', 1, 'http://old')",
            project_id,
        )

        await service.restart_build(build_id)
        assert (
            await pool.fetchval("SELECT kind FROM work_queue WHERE status = 'pending'")
            == "rerun"
        )
        await service.drain_work()
        assert await pool.fetchval("SELECT count(*) FROM failed_builds") == 0
        assert (
            await pool.fetchval(
                "SELECT status FROM build_attributes WHERE build_id = $1",
                build_id,
            )
            == "pending"
        )
        assert (
            await pool.fetchval("SELECT status FROM builds WHERE id = $1", build_id)
            == "pending"
        )
    finally:
        await pool.close()


def test_webhook_setup_shown_to_admin_only(harness: WebHarness) -> None:
    async def seed() -> None:
        ctx = harness.ctx
        project_id = await insert_project(
            ctx.pool, "locked", forge="gitea", forge_repo_id="wh-1"
        )
        await ctx.pool.execute(
            "INSERT INTO webhook_secrets (project_id, secret)"
            " VALUES ($1, 's3cret') ON CONFLICT (project_id) DO NOTHING",
            project_id,
        )
        ctx.webhook_base_url = "https://ci.example.com"

    harness.run(seed())
    url = "/repos/gitea/acme/locked"
    admin = harness.get(url, ROOT).text
    assert "/webhooks/gitea" in admin
    # The secret is never readable, only rotated and shown once.
    assert "s3cret" not in admin
    assert "regenerate" in admin
    anonymous = harness.get(url).text
    assert "/webhooks/gitea" not in anonymous


def test_webhook_secret_regeneration(harness: WebHarness) -> None:
    async def project_id() -> int:
        ctx = harness.ctx
        return await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'wh-1'"
        )

    pid = harness.run(project_id())
    url = f"/admin/repos/{pid}/webhook-secret"
    assert harness.post(url, ALICE).status_code == 403
    assert harness.post(url, ROOT, origin="https://evil.example.com").status_code == 403
    rotated = harness.post(url, ROOT)
    assert rotated.status_code == 200
    assert "s3cret" not in rotated.text  # old secret replaced

    async def stored() -> str:
        ctx = harness.ctx
        return await ctx.pool.fetchval(
            "SELECT secret FROM webhook_secrets WHERE project_id = $1", pid
        )

    new_secret = harness.run(stored())
    assert new_secret != "s3cret"
    assert new_secret in rotated.text  # shown exactly here, once


def test_retry_after_parsing() -> None:
    response = httpx.Response(429, headers={"Retry-After": "120"})
    with pytest.raises(StatusPostError) as exc:
        _raise_for_status(response, "acme/widget")
    assert exc.value.retry_after == 120

    # GitHub primary rate limit: reset epoch instead of Retry-After.
    reset = int(time.time()) + 300
    response = httpx.Response(
        403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
    )
    with pytest.raises(StatusPostError) as exc:
        _raise_for_status(response, "acme/widget")
    assert exc.value.retry_after is not None
    assert 295 <= exc.value.retry_after <= 300

    # Garbage hints must not poison the delay math.
    for bogus in ("nan", "inf", "soon"):
        response = httpx.Response(429, headers={"Retry-After": bogus})
        with pytest.raises(StatusPostError) as exc:
            _raise_for_status(response, "acme/widget")
        assert exc.value.retry_after is None or math.isfinite(exc.value.retry_after)

    _raise_for_status(httpx.Response(201), "acme/widget")  # must not raise


def test_work_retry_delay_honors_retry_after() -> None:
    # The forge hint dominates the attempt backoff and is capped.
    assert work_retry_delay(1, None, 30) == 30
    assert work_retry_delay(2, None, 30) == 60
    assert work_retry_delay(2, 240, 30) == 240
    assert work_retry_delay(1, 7200, 30) == 3600
    assert work_retry_delay(20, None, 30) == 900


async def test_report_retry(postgres_dsn: str, tmp_path: Path) -> None:
    """A failed terminal status post is retried from database state and
    gives up after MAX_WORK_ATTEMPTS instead of looping."""

    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(pool, forge_repo_id="80", url="http://x")
        build_id = await insert_build(
            pool, project_id, commit_sha="c9", tree_hash="t9", status="succeeded"
        )
        await pool.execute(
            "INSERT INTO build_attributes (build_id, attr, status) "
            "VALUES ($1, 'x86_64-linux.a', 'succeeded')",
            build_id,
        )

        posts: list[dict] = []
        fail = True

        class FakeReporter(NullStatusReporter):
            async def build_finished(
                self, event: ChangeEvent, build: Any, result: BuildResult
            ) -> None:
                del event
                posts.append({"build": build.id_, "attrs": result.attr_statuses})
                if fail:
                    msg = "forge 502"
                    raise RuntimeError(msg)

        wrapper = RetryingReporter(FakeReporter(), service)
        service.orchestrator.reporter = wrapper

        build = await builds_q.get_build(service.pool, id_=build_id)
        assert build is not None
        record = await service.repo_store.by_id(project_id)
        assert record is not None
        event = ChangeEvent(repo=repo_info(record), branch="main", commit_sha="c9")
        # Inline post fails: the wrapper swallows and queues.
        await wrapper.build_finished(event, build, BuildResult("succeeded", 0, []))
        fail = False
        await service.drain_work()
        assert [p["build"] for p in posts] == [build_id, build_id]
        # The retry re-derives attribute state from the database.
        assert posts[-1]["attrs"] == {"x86_64-linux.a": "succeeded"}

        # Permanent failure: attempts are bounded.
        posts.clear()
        fail = True
        await wrapper.build_finished(event, build, BuildResult("succeeded", 0, []))
        await service.drain_work()
        assert len(posts) == MAX_WORK_ATTEMPTS + 1  # inline + retries
        row = await pool.fetchrow(
            "SELECT count(*), max(attempts) AS attempts FROM work_queue "
            "WHERE kind = 'report' AND status = 'failed'"
        )
        assert (row["count"], row["attempts"]) == (1, MAX_WORK_ATTEMPTS - 1)
    finally:
        await pool.close()


async def test_effect_item_setup_failure_settles_row(
    postgres_dsn: str, tmp_path: Path
) -> None:
    """A fetch/checkout failure in an effect item must not leave the
    row pending forever."""

    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(
            pool, "gear", forge_repo_id="81", url="file:///nonexistent"
        )
        build_id = await insert_build(
            pool, project_id, commit_sha="c5", tree_hash="t5", status="succeeded"
        )
        await pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status) "
            "VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'deploy', 'pending')",
            build_id,
        )
        await service.enqueue_work(
            "effect", f"build-{build_id}", {"build_id": build_id, "name": "deploy"}
        )
        await service.drain_work()
        row = await pool.fetchrow(
            "SELECT status, error FROM effect_runs WHERE build_id = $1",
            build_id,
        )
        assert row["status"] == "failed"
        assert row["error"]
        item = await pool.fetchrow(
            "SELECT status FROM work_queue WHERE kind = 'effect'"
        )
        assert item["status"] == "failed"
    finally:
        await pool.close()


async def test_restart_attribute_posts_pending(
    postgres_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-run on the forge must flip the check to pending when the
    reset lands, not only when the async rebuild finishes."""
    skip_reeval(monkeypatch)
    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(pool, forge_repo_id="84", url="http://x")
        build_id = await insert_build(
            pool, project_id, commit_sha="c1", tree_hash="t1", status="failed"
        )
        await pool.execute(
            "INSERT INTO build_attributes (build_id, attr, status) "
            "VALUES ($1, 'x86_64-linux.a', 'failed')",
            build_id,
        )

        restarts: list[tuple[int, str | None]] = []

        class FakeReporter(NullStatusReporter):
            async def build_restarted(
                self, event: ChangeEvent, build: Any, attr: str | None
            ) -> None:
                del event
                restarts.append((build.id_, attr))

        service.orchestrator.reporter = FakeReporter()

        await service.restart_attribute(build_id, "x86_64-linux.a")
        await service.drain_work()

        assert restarts == [(build_id, "x86_64-linux.a")]
    finally:
        await pool.close()


async def test_recovery_reports_interrupted_effects(
    postgres_dsn: str, tmp_path: Path
) -> None:
    """An effect left running by a crash is settled failed but never
    re-runs. Recovery must post that failure so the check run does not
    stay pending forever (issue #58)."""
    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(pool, forge_repo_id="82", url="http://x")
        build_id = await insert_build(
            pool, project_id, commit_sha="c1", tree_hash="t1", status="succeeded"
        )
        # started_at before the service start so the sweep claims it.
        await pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status, started_at) "
            "VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'deploy', 'running', now() - interval '1 hour')",
            build_id,
        )

        finished: list[tuple[str, bool]] = []
        summaries: list[tuple[int, int]] = []

        class FakeReporter(NullStatusReporter):
            async def effect_finished(
                self,
                event: ChangeEvent,
                build: Any,
                name: str,
                *,
                success: bool,
                error: str | None = None,
            ) -> None:
                del event, build, error
                finished.append((name, success))

            async def effects_finished(
                self,
                event: ChangeEvent,
                build: Any,
                *,
                failed: int,
                succeeded: int,
            ) -> None:
                del event, build
                summaries.append((failed, succeeded))

        service.orchestrator.reporter = FakeReporter()

        await service.recover_unfinished_builds()

        assert finished == [("deploy", False)]
        assert summaries == [(1, 0)]
    finally:
        await pool.close()


@pytest.mark.parametrize("opt_in", [False, True])
async def test_recovery_leaves_built_attributes_to_post_build_steps(
    postgres_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opt_in: bool
) -> None:
    """An attribute interrupted after its build but before its steps must
    not be settled as succeeded when a step wants every output."""

    async def all_valid(paths: list[str]) -> set[str]:
        return set(paths)

    monkeypatch.setattr(
        "nixbot.service.settle_already_built",
        partial(settle_already_built, path_checker=all_valid),
    )
    config = make_config(postgres_dsn, tmp_path / "state")
    config.gcroots_dir = tmp_path / "gcroots"
    config.post_build_steps = [
        PostBuildStep(
            name="release", environment={}, command=["true"], run_on_skipped=opt_in
        )
    ]
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(
            pool, forge_repo_id=f"86-{opt_in}", url="http://x"
        )
        build_id = await insert_build(
            pool, project_id, commit_sha="c1", tree_hash="t1", status="building"
        )
        await pool.execute(
            "INSERT INTO build_attributes (build_id, attr, system, drv_path, outputs, status) "
            "VALUES ($1, 'a', 'x86_64-linux', '/nix/store/a.drv', "
            """'{"out": "/nix/store/a-out"}', 'building')""",
            build_id,
        )
        await service.recover_unfinished_builds()
        status = await pool.fetchval(
            "SELECT status FROM build_attributes WHERE build_id = $1", build_id
        )
        assert status == ("building" if opt_in else "succeeded")
    finally:
        await pool.close()


async def test_work_dispatch(postgres_dsn: str, tmp_path: Path) -> None:
    """The dispatcher reconstructs payloads and fails unknown kinds."""

    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        # Scheduled payload roundtrip. The unknown project makes
        # execution a no-op, but parsing must succeed.
        await service.enqueue_work(
            "scheduled",
            "scheduled-999-s-e",
            {
                "project_id": 999,
                "schedule_name": "s",
                "effect": "e",
                "when": {"minute": 5, "dayOfWeek": ["Mon"]},
            },
        )
        await service.enqueue_work(
            "refresh-schedules", "schedules-999", {"project_id": 999, "rev": "x"}
        )
        await service.enqueue_work("bogus", "k", {})
        await service.drain_work()
        rows = await pool.fetch(
            "SELECT kind, status, error FROM work_queue ORDER BY id"
        )
        assert [(r["kind"], r["status"]) for r in rows] == [
            ("scheduled", "done"),
            ("refresh-schedules", "done"),
            ("bogus", "failed"),
        ]
        assert "unknown work kind" in rows[2]["error"]
    finally:
        await pool.close()


async def test_restart_resets_effects(postgres_dsn: str, tmp_path: Path) -> None:
    """A full restart re-runs effects: clear the started-flag and the
    previous run's rows, or the page keeps showing stale results."""

    config = make_config(postgres_dsn, tmp_path / "state")
    service, _app = await build_service(config)
    pool = service.pool
    try:
        project_id = await insert_project(
            pool, "sprocket", forge_repo_id="79", url="http://x"
        )
        build_id = await insert_build(
            pool,
            project_id,
            commit_sha="c1",
            tree_hash="t1",
            status="failed",
            effects_started=True,
        )
        await pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status,"
            " finished_at, log_size) SELECT project_id, 'push', id, 'deploy',"
            " 'failed', now(), 42 FROM builds WHERE id = $1",
            build_id,
        )

        await service.restart_build(build_id)
        await service.drain_work()
        assert not await pool.fetchval(
            "SELECT effects_started FROM builds WHERE id = $1", build_id
        )
        # The previous run's row is gone. The failed rerun (unfetchable
        # URL) discovers nothing.
        assert not await pool.fetchval(
            "SELECT count(*) FROM effect_runs WHERE build_id = $1", build_id
        )

        # Single-attribute restart keeps the guard: a partial
        # rebuild must not re-deploy.
        await pool.execute(
            "UPDATE builds SET effects_started = TRUE WHERE id = $1", build_id
        )
        await service.restart_attribute(build_id, "x86_64-linux.a")
        await service.drain_work()
        assert await pool.fetchval(
            "SELECT effects_started FROM builds WHERE id = $1", build_id
        )
    finally:
        await pool.close()


def test_effects_restart_route(harness: WebHarness) -> None:
    url = "/repos/github/acme/widget/builds/1/effects/restart"
    assert harness.post(url).status_code == 403
    assert harness.post(url, ROOT).status_code == 303
    assert BACKEND.effect_restarts == [(1, None)]


def test_single_effect_restart_route(harness: WebHarness) -> None:
    BACKEND.effect_restarts.clear()
    url = "/repos/github/acme/widget/builds/1/effects/restart"
    assert harness.post(f"{url}?name=deploy", ROOT).status_code == 303
    assert BACKEND.effect_restarts == [(1, "deploy")]
    # Unknown effect is a 404, not an enqueue.
    assert harness.post(f"{url}?name=nope", ROOT).status_code == 404
    assert len(BACKEND.effect_restarts) == 1


def test_effect_cancel_route(harness: WebHarness) -> None:
    url = "/repos/github/acme/widget/builds/1/effects/cancel"
    assert harness.post(url).status_code == 403
    assert harness.post(url, ROOT).status_code == 303
    assert harness.post(f"{url}?name=deploy", ROOT).status_code == 303
    assert harness.post(f"{url}?name=nope", ROOT).status_code == 404
    assert BACKEND.effect_cancels == [(1, None, "push"), (1, "deploy", "push")]
    api = "/api" + url
    assert harness.post(f"{api}?name=apply&kind=comment", ROOT).json() == {
        "number": 1,
        "action": "cancel-effects",
    }
    assert BACKEND.effect_cancels[-1] == (1, "apply", "comment")


def test_webhook_panel_is_forge_aware(harness: WebHarness) -> None:
    """The manual webhook instructions must match the project's forge:
    GitLab has no Gitea-style event names or content-type setting."""

    async def seed() -> None:
        await insert_project(
            harness.ctx.pool,
            "lab",
            forge="gitlab",
            forge_repo_id="hook-gl1",
            url="https://gitlab.example.com/acme/lab.git",
        )
        await insert_project(
            harness.ctx.pool,
            "tea",
            forge="gitea",
            forge_repo_id="hook-gt1",
            url="https://gitea.example.com/acme/tea.git",
        )

    harness.loop.run_until_complete(seed())
    harness.ctx.webhook_base_url = "https://ci.example.com"
    try:
        gitlab_page = harness.get("/repos/gitlab/acme/lab", ROOT).text
        assert "Merge request events" in gitlab_page
        assert "pull_request_sync" not in gitlab_page
        assert "/webhooks/gitlab" in gitlab_page

        gitea_page = harness.get("/repos/gitea/acme/tea", ROOT).text
        assert "pull_request_sync" in gitea_page
        assert "Merge request events" not in gitea_page

        # GitHub hooks come from the app subscription: no panel.
        github_page = harness.get("/repos/github/acme/widget", ROOT).text
        assert "webhook setup" not in github_page
    finally:
        harness.ctx.webhook_base_url = None


def test_api_attr_and_effects_control(harness: WebHarness) -> None:
    BACKEND.attr_restarts.clear()
    BACKEND.attr_cancels.clear()
    BACKEND.effect_restarts.clear()
    base = "/api/repos/github/acme/widget/builds/1"

    # Anonymous rejected.
    assert harness.post(f"{base}/attrs/bad1/restart").status_code == 403
    assert BACKEND.attr_restarts == []

    response = harness.post(f"{base}/attrs/bad1/restart", ROOT)
    assert response.status_code == 200
    assert response.json() == {"number": 1, "attr": "bad1", "action": "restart"}
    assert [a for _, a in BACKEND.attr_restarts] == ["bad1"]
    # Unknown attribute is a 404, not an enqueue.
    assert harness.post(f"{base}/attrs/nope/restart", ROOT).status_code == 404
    assert len(BACKEND.attr_restarts) == 1

    response = harness.post(f"{base}/attrs/bad1/cancel", ROOT)
    assert response.status_code == 200
    assert response.json() == {"number": 1, "attr": "bad1", "action": "cancel"}
    assert [a for _, a in BACKEND.attr_cancels] == ["bad1"]
    assert harness.post(f"{base}/attrs/nope/cancel", ROOT).status_code == 404

    response = harness.post(f"{base}/effects/restart", ROOT)
    assert response.status_code == 200
    assert response.json() == {"number": 1, "action": "restart-effects"}
    assert len(BACKEND.effect_restarts) == 1

    response = harness.post(f"{base}/effects/restart?name=deploy", ROOT)
    assert response.status_code == 200
    assert BACKEND.effect_restarts[-1] == (1, "deploy")
    assert harness.post(f"{base}/effects/restart?name=nope", ROOT).status_code == 404
    # Event effects are addressed by kind and name.
    response = harness.post(f"{base}/effects/restart?name=apply&kind=comment", ROOT)
    assert response.status_code == 200
    assert BACKEND.effect_restarts[-1] == (1, "apply", "comment")
    assert (
        harness.post(
            f"{base}/effects/restart?name=deploy&kind=comment", ROOT
        ).status_code
        == 404
    )
    assert harness.post(f"{base}/effects/restart?kind=comment", ROOT).status_code == 400
