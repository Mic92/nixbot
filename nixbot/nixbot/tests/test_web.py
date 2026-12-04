"""Web frontend tests: HTML views over a seeded
ephemeral Postgres via the httpx ASGI test client."""

# ruff: noqa: PLR2004 (literal values in test assertions are fine)

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import asyncpg
import pytest
import zstandard
from fastapi import Request
from fastapi.responses import JSONResponse
from joserfc import jwt
from joserfc.jwk import KeySet

from nixbot.auth import User
from nixbot.build_scheduler import AttributeStatus
from nixbot.db import BuildStatus
from nixbot.db_gen import builds as builds_gen
from nixbot.effects_state import TaskTokens
from nixbot.executor import (
    LogWriter,
    StructuredCapture,
    attribute_log_path,
    container_path,
    effect_run_log_path,
)
from nixbot.logstore import LogContainerWriter
from nixbot.web import events as events_module
from nixbot.web import logs as logs_mod
from nixbot.web.auth_routes import SESSION_COOKIE, create_auth_router
from nixbot.web.events import EventBroker
from nixbot.web.logs import (
    AnsiHtmlStream,
    ansi_to_html,
    render_log_lines,
    strip_ansi,
)
from nixbot.web.queries import PAGE_SIZE
from nixbot.web.state_routes import create_state_router
from nixbot.web.task_routes import create_task_router
from nixbot.web.templating import (
    branch_url,
    commit_url,
    make_env,
    pr_url,
    timeago,
)
from nixbot.web.workload_routes import create_workload_identity_router
from nixbot.workload_identity import EffectIdentity, load_issuer

from .e2e.support import seed
from .support import (
    WebHarness,
    cookie_header,
    insert_build,
    insert_project,
    web_harness,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

    from nixbot.events import RepoInfo
    from nixbot.visibility import VisibilityService


@pytest.fixture(scope="module")
async def postgres_dsn(postgres_dsn: str) -> str:
    await seed(postgres_dsn)
    return postgres_dsn


@pytest.fixture(scope="module")
def client(postgres_dsn: str) -> Iterator[WebHarness]:
    with web_harness(postgres_dsn) as harness:
        yield harness


def test_html_error_pages(client: WebHarness) -> None:
    missing = client.loop.run_until_complete(
        client.http.get("/repos/github/nope/nope", headers={"accept": "text/html"})
    )
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/html")
    assert 'href="/"' in missing.text

    api = client.get("/api/repos/github/nope/nope")
    assert api.status_code == 404
    assert api.json() == {"detail": "Not Found"}


def test_api_strips_ansi_from_errors(client: WebHarness) -> None:
    build = client.get("/api/repos/github/acme/widget/builds/2").json()
    errors = [a["error"] for a in build["attributes"] if a["error"]]
    assert errors
    assert all("\x1b" not in e for e in errors)


def test_homepage(client: WebHarness) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "acme/widget" in response.text  # sidebar
    # Card shows the latest default-branch build, not PR build #3.
    assert "#2" in response.text
    assert "#3" not in response.text


def test_project_page_with_filters(client: WebHarness) -> None:
    response = client.get("/repos/github/acme/widget")
    assert response.status_code == 200
    assert "#1" in response.text
    assert "#2" in response.text

    filtered = client.get("/repos/github/acme/widget?status=failed")
    assert "#2" in filtered.text
    assert ">#1<" not in filtered.text

    by_branch = client.get("/repos/github/acme/widget?ref=feature")
    assert "#3" in by_branch.text
    assert ">#2<" not in by_branch.text

    # A numeric ref means a PR. Build 3 is PR #5.
    by_pr = client.get("/repos/github/acme/widget?ref=%235")
    assert "#3" in by_pr.text
    assert ">#2<" not in by_pr.text


def test_status_badge_urls(client: WebHarness) -> None:
    token = client.run(
        client.ctx.pool.fetchval(
            "SELECT badge_token FROM projects WHERE forge_repo_id = 'web-1'"
        )
    )

    page = client.get("/repos/github/acme/widget").text
    markdown = (
        f"[![nixbot](http://test/badge/{token}.svg)]"
        "(http://test/repos/github/acme/widget)"
    )
    assert markdown in page
    assert 'aria-label="copy badge markup"' in page

    public = client.get(f"/badge/{token}.svg")
    assert public.status_code == 200
    assert public.headers["content-type"].startswith("image/svg+xml")
    assert 'aria-label="nixbot: failing"' in public.text
    assert public.headers["cache-control"] == "max-age=60"

    branch = client.get(f"/badge/{token}.svg?branch=feature")
    assert 'aria-label="nixbot: building"' in branch.text
    assert client.get(f"/badge/{uuid4()}.svg").status_code == 404

    # Kept for compatibility with existing public-repository badges.
    legacy = client.get("/repos/github/acme/widget/badge.svg")
    assert legacy.status_code == 200
    assert 'aria-label="nixbot: failing"' in legacy.text


def test_all_digit_branch_is_filterable(client: WebHarness) -> None:
    """A branch named "2024" must not be hijacked as PR number 2024;
    PRs use the explicit #N or pr/N forms."""
    ctx = client.ctx

    async def setup() -> None:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE name = 'widget'"
        )
        await ctx.pool.execute(
            "INSERT INTO builds (project_id, number, commit_sha, branch, status)"
            " VALUES ($1, 80, 'y1', '2024', 'succeeded')",
            project_id,
        )

    client.loop.run_until_complete(setup())
    try:
        by_branch = client.get("/repos/github/acme/widget?ref=2024")
        assert ">#80<" in by_branch.text
        assert ">#3<" not in by_branch.text
        for ref in ("%235", "pr/5"):
            by_pr = client.get(f"/repos/github/acme/widget?ref={ref}")
            assert ">#3<" in by_pr.text
            assert ">#80<" not in by_pr.text
    finally:
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM builds WHERE number = 80")
        )


def test_build_page(client: WebHarness) -> None:
    response = client.get("/repos/github/acme/widget/builds/2")
    assert response.status_code == 200
    text = response.text
    # Failures render eagerly in an open group. The succeeded bulk is
    # collapsed to a count.
    assert "x86_64-linux.bad" in text
    failed_group = re.search(r'<details[^>]*data-group="failed"[^>]*>', text)
    assert failed_group is not None
    assert "open" in failed_group.group(0)
    assert "x86_64-linux.ok" not in text
    assert "2 succeeded" in text
    assert "attrs?group=succeeded" in text
    assert "· took " in text
    # Build 3 is still building: its duration is not final.
    assert "running for" in client.get("/repos/github/acme/widget/builds/3").text
    # Groups scroll internally so the summaries below stay reachable.
    assert text.count('class="attr-scroll"') >= 2
    # Search queries the server, not just the loaded rows.
    assert 'name="q"' in text
    # Inline error excerpt.
    # ANSI in the stored excerpt renders as color, not as escapes.
    assert "builder failed loudly" in text
    assert '<span class="ansi-red' in text
    assert "\x1b" not in text
    # Prev/next navigation.
    assert "/builds/1" in text
    assert "/builds/3" in text
    # Forge links.
    assert "https://github.com/acme/widget/commit/sha-2" in text


def test_attribute_rows_fragment_paginates(client: WebHarness) -> None:
    base = "/repos/github/acme/widget/builds/2/attrs"
    rows = client.get(f"{base}?group=succeeded")
    assert rows.status_code == 200
    assert "x86_64-linux.ok" in rows.text
    assert "aarch64-linux.other" in rows.text

    first = client.get(f"{base}?group=succeeded&limit=1").text
    assert "aarch64-linux.other" in first  # alphabetical within the group
    assert "x86_64-linux.ok" not in first
    assert "page=2" in first  # load-more sentinel

    second = client.get(f"{base}?group=succeeded&limit=1&page=2").text
    assert "x86_64-linux.ok" in second
    assert "page=3" not in second

    assert client.get(f"{base}?group=nonsense").status_code == 404


def test_build_page_shows_eval_warning_groups(client: WebHarness) -> None:
    async def seed() -> None:
        ctx = client.ctx
        await ctx.pool.execute(
            "UPDATE builds SET eval_warnings = $1::jsonb WHERE number = 2",
            json.dumps(
                [
                    {"level": "error", "message": "download failed", "count": 24},
                    {"level": "warning", "message": "foo is deprecated", "count": 1},
                ]
            ),
        )

    client.loop.run_until_complete(seed())
    text = client.get("/repos/github/acme/widget/builds/2").text
    assert "foo is deprecated" in text
    assert "download failed" in text
    assert "\u00d724" in text
    assert "2 kinds" in text
    assert "25 occurrences" in text
    # Decoded, not the raw jsonb string.
    assert "[&#34;" not in text


def test_build_page_shows_per_attribute_eval_warnings(client: WebHarness) -> None:
    long_warning = "obsolete options:\n\n  - a.b.c\n  - d.e.f\n\nsee release notes"

    async def seed() -> None:
        await client.ctx.pool.execute(
            "UPDATE build_attributes a SET eval_warnings = $1::jsonb FROM builds b"
            " WHERE a.build_id = b.id AND b.number = 1"
            " AND a.attr = 'aarch64-linux.other'",
            json.dumps(["stdenv.lib is deprecated", long_warning]),
        )

    client.loop.run_until_complete(seed())
    text = client.get("/repos/github/acme/widget/builds/1").text
    # The otherwise collapsed succeeded group opens and flags the count.
    group = re.search(r'<details[^>]*data-group="succeeded"[^>]*>', text)
    assert group is not None
    assert "open" in group.group(0)
    assert "\u26a0 1</span>" in text
    assert "stdenv.lib is deprecated" in text
    assert "see release notes" in text
    # Warned attributes sort first.
    assert text.index("aarch64-linux.other") < text.index("x86_64-linux.ok")


def test_build_page_renders_ansi_in_error(client: WebHarness) -> None:
    """Eval failures carry nix's colored output. Raw escape codes must
    not reach the HTML (the API already strips them)."""

    async def seed() -> None:
        await client.ctx.pool.execute(
            "UPDATE builds SET error = $1 WHERE number = 2",
            "evaluation failed: \x1b[31mred error\x1b[0m",
        )

    client.loop.run_until_complete(seed())
    text = client.get("/repos/github/acme/widget/builds/2").text
    assert "\x1b" not in text
    assert "red error" in text


def test_running_build_shows_progress(client: WebHarness) -> None:
    running = client.get("/repos/github/acme/widget/builds/3").text
    assert 'class="progress-track"' in running
    assert 'class="spinner"' in running
    assert "seg ok" in running  # settled attrs render as a green segment
    assert "3 of 3" in running  # seeded attrs are all settled
    finished = client.get("/repos/github/acme/widget/builds/2").text
    assert 'class="progress-track"' not in finished


def test_build_page_live_markers(client: WebHarness) -> None:
    running = client.get("/repos/github/acme/widget/builds/3")
    # htmx SSE wiring: event stream scoped to the build, main region
    # refetched and morphed on events.
    assert 'hx-sse:connect="/events?build=' in running.text
    assert 'hx-trigger="status from:body' in running.text
    # Finished pages re-check on connect too (attr restart).
    finished = client.get("/repos/github/acme/widget/builds/2")
    assert "htmx:sse:after:connection" in finished.text
    # PR link on the PR build.
    assert "/pull/5" in running.text


def test_attribute_history(client: WebHarness) -> None:
    response = client.get("/repos/github/acme/widget/attrs/x86_64-linux.bad")
    assert response.status_code == 200
    # Appears in all three builds.
    for number in (1, 2, 3):
        assert f"/builds/{number}" in response.text


def test_overview_ignores_pr_branches(client: WebHarness) -> None:
    """Failing PR branches must not drag down the homepage pass rate,
    history sparkline or card status: only the default branch counts."""

    async def setup() -> int:
        pool = client.ctx.queries.pool
        project_id = await insert_project(
            pool, name="mailserver", forge_repo_id="web-pr"
        )
        await insert_build(
            pool,
            project_id,
            number=1,
            branch="main",
            status="succeeded",
            started=True,
        )
        # Many failing PR branches that cannot merge.
        for n in range(2, 6):
            await insert_build(
                pool,
                project_id,
                number=n,
                branch=f"feature-{n}",
                status="failed",
                pr_number=n,
                started=True,
            )
        return project_id

    project_id = client.run(setup())
    try:
        rows = client.run(client.ctx.queries.repo_overview(project_ids=[project_id]))
        assert len(rows) == 1
        row = rows[0]
        # Only the succeeded main build counts: pass rate is 1.0.
        assert row["pass_rate"] == 1.0
        # Sparkline history excludes PR builds.
        assert [h["number"] for h in row["history"]] == [1]
        # Card status/number reflect the default branch, not the newest PR.
        assert row["last_number"] == 1
        assert row["last_status"] == "succeeded"
    finally:
        # Shared module DB: drop the project so global build counts in
        # the activity-page tests stay correct.
        client.run(
            client.ctx.queries.pool.execute(
                "DELETE FROM projects WHERE id = $1", project_id
            )
        )


def test_pending_build_shows_eval_blocker(client: WebHarness) -> None:
    pool = client.ctx.queries.pool

    async def setup() -> int:
        project_id = await insert_project(pool, name="slotq", forge_repo_id="slotq")
        await insert_build(pool, project_id, number=1, status="evaluating")
        await insert_build(pool, project_id, number=2, status="pending")
        return project_id

    project_id = client.run(setup())
    try:
        pending = client.get("/repos/github/acme/slotq/builds/2").text
        assert "waiting for eval slot" in pending
        assert 'href="/repos/github/acme/slotq/builds/1"' in pending
        evaluating = client.get("/repos/github/acme/slotq/builds/1").text
        assert "waiting for eval slot" not in evaluating
        api = client.get("/api/repos/github/acme/slotq/builds/2").json()["build"]
        assert api["eval_queue"]["position"] >= 1
        assert [b["number"] for b in api["eval_queue"]["blocked_by"]] == [1]
        api = client.get("/api/repos/github/acme/slotq/builds/1").json()["build"]
        assert api["eval_queue"] is None
    finally:
        client.run(pool.execute("DELETE FROM projects WHERE id = $1", project_id))


def test_project_filter_escapes_like_wildcards(client: WebHarness) -> None:
    # `%` and `_` must match literally, not as ILIKE wildcards.
    assert "acme/widget" in client.get("/?q=widg").text
    assert "acme/widget" not in client.get("/?q=%25").text
    assert "acme/widget" not in client.get("/?q=widge_").text


def test_page_out_of_range_does_not_error(client: WebHarness) -> None:
    # page <= 0 must not turn into a negative SQL OFFSET (500).
    assert client.get("/repos/github/acme/widget?page=0").status_code == 200
    assert client.get("/repos/github/acme/widget?page=-5").status_code == 200
    api = client.get("/api/repos/github/acme/widget/builds?page=0")
    assert api.status_code == 200
    assert api.json()["items"]


def test_activity_page(client: WebHarness) -> None:
    response = client.get("/builds")
    assert response.status_code == 200
    # Queue section shows the building build with its position.
    assert "queue-pos" in response.text
    assert "#3" in response.text
    # Activity feed lists finished builds too.
    assert ">#1<" in response.text


def test_activity_no_sentinel_on_exact_page(
    client: WebHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exactly PAGE_SIZE builds must not render a load-more sentinel:
    the follow-up fetch would come back empty."""
    monkeypatch.setattr("nixbot.web.app.PAGE_SIZE", 3)  # 3 seeded builds
    response = client.get("/builds")
    assert response.status_code == 200
    assert response.text.count("data-id=") == 3
    assert "scroll-sentinel" not in response.text


def test_activity_rows_fragment_pagination(client: WebHarness) -> None:
    rows = client.get("/builds/rows?before=1")
    assert rows.status_code == 200
    assert "<tr" not in rows.text  # nothing older than build id 1

    # Walk the cursor like the frontend does: each fragment's last
    # data-id feeds the next request until the response is empty.
    cursor = 999999
    seen: list[int] = []
    while True:
        text = client.get(f"/builds/rows?before={cursor}").text
        ids = re.findall(r'data-id="(\d+)"', text)
        if not ids:
            break
        seen.extend(int(i) for i in ids)
        cursor = int(ids[-1])
    assert len(seen) == 3
    assert seen == sorted(seen, reverse=True)  # newest first, no overlap


def test_project_rows_fragment_filters(client: WebHarness) -> None:
    all_rows = client.get("/repos/github/acme/widget/rows?before=999999")
    assert all_rows.text.count("data-id=") == 3

    failed = client.get("/repos/github/acme/widget/rows?before=999999&status=failed")
    assert failed.text.count("data-id=") == 1
    assert ">#2<" in failed.text

    branch = client.get("/repos/github/acme/widget/rows?before=999999&ref=feature")
    assert branch.text.count("data-id=") == 1
    assert ">#3<" in branch.text


def test_metrics_are_gauges(client: WebHarness) -> None:
    # Table-derived series shrink, so they must not be counters — and
    # per Prometheus conventions non-monotonic series must not be
    # named _total either.
    ctx = client.ctx
    client.loop.run_until_complete(
        ctx.pool.execute(
            "INSERT INTO upload_queue (uploader, path, attempts)"
            " VALUES ('cache', '/nix/store/a', 0), ('cache', '/nix/store/b', 1)"
        )
    )
    effect_id = client.loop.run_until_complete(
        ctx.pool.fetchval(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status)"
            " SELECT project_id, 'push', id, 'deploy', 'running' FROM builds LIMIT 1"
            " RETURNING id"
        )
    )
    work_id = client.loop.run_until_complete(
        ctx.pool.fetchval(
            "INSERT INTO work_queue (kind, dedup_key) VALUES ('change', 'k')"
            " RETURNING id"
        )
    )
    try:
        text = client.get("/metrics").text
    finally:
        client.loop.run_until_complete(ctx.pool.execute("DELETE FROM upload_queue"))
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM work_queue WHERE id = $1", work_id)
        )
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM effect_runs WHERE id = $1", effect_id)
        )
    assert "# TYPE nixbot_builds gauge" in text
    assert "# TYPE nixbot_attributes gauge" in text
    assert "_total" not in text
    assert "counter" not in text
    assert 'nixbot_upload_queue_depth{uploader="cache"} 2' in text
    assert 'nixbot_upload_queue_retrying{uploader="cache"} 1' in text
    assert 'nixbot_upload_queue_oldest_age_seconds{uploader="cache"}' in text
    assert 'nixbot_effects{owner="build",status="running"} ' in text
    assert 'nixbot_work_queue{kind="change",status="pending"} ' in text
    assert (
        'nixbot_work_queue_oldest_age_seconds{kind="change",status="pending"}' in text
    )
    assert "nixbot_builds_oldest_active_age_seconds " in text
    assert 'nixbot_effects_oldest_running_age_seconds{owner="build"}' in text


def test_metrics_are_cached(client: WebHarness) -> None:
    """/metrics is unauthenticated: a scrape (or a curl loop) must not
    run full-table aggregations every time."""
    ctx = client.ctx
    first = client.get("/metrics").text

    async def insert() -> int:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE name = 'widget'"
        )
        return await ctx.pool.fetchval(
            "INSERT INTO builds (project_id, number, commit_sha, branch, status)"
            " VALUES ($1, 70, 'm1', 'main', 'pending') RETURNING id",
            project_id,
        )

    build_id = client.loop.run_until_complete(insert())
    try:
        assert client.get("/metrics").text == first
    finally:
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM builds WHERE id = $1", build_id)
        )


def test_static_urls_carry_content_version(client: WebHarness) -> None:
    page = client.get("/").text
    m = re.search(r"/static/style\.css\?v=([0-9a-f]{12})", page)
    assert m
    response = client.get(f"/static/style.css?v={m.group(1)}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_legacy_project_urls_redirect(client: WebHarness) -> None:
    r = client.get("/projects/acme/widget/builds/2?x=1")
    assert r.status_code == 307
    assert r.headers["location"] == "/repos/github/acme/widget/builds/2?x=1"
    r = client.get("/api/projects/acme/widget")
    assert r.headers["location"] == "/api/repos/github/acme/widget"
    assert client.get("/projects/acme/nope").status_code == 404


class _StubVisibility:
    def __init__(self, visible: list[int]) -> None:
        self.visible = visible
        self.seen_users: list[object] = []

    async def visible_repo_ids(self, user: object) -> list[int]:
        self.seen_users.append(user)
        return self.visible

    async def toggleable_repo_ids(self, user: object) -> list[int]:  # noqa: ARG002
        return []

    async def controllable_repo_ids(self, user: object) -> list[int]:  # noqa: ARG002
        return []


def test_private_repo_public_badge_bypasses_session_visibility(
    client: WebHarness,
) -> None:
    """The token is the capability: image proxies without the user's
    Nixbot session can render a private repository's badge."""
    ctx = client.ctx

    async def setup() -> tuple[int, object]:
        project_id = await insert_project(
            ctx.pool, "badge-secret", forge_repo_id="web-badge-secret", private=True
        )
        await insert_build(ctx.pool, project_id, status="succeeded")
        token = await ctx.pool.fetchval(
            "SELECT badge_token FROM projects WHERE id = $1", project_id
        )
        return project_id, token

    project_id, token = client.run(setup())
    ctx.visibility = cast("VisibilityService", _StubVisibility([]))
    try:
        assert (
            client.get("/repos/github/acme/badge-secret/badge.svg").status_code == 404
        )
        public = client.get(f"/badge/{token}.svg")
        assert public.status_code == 200
        assert 'aria-label="nixbot: passing"' in public.text
    finally:
        ctx.visibility = None
        client.run(ctx.pool.execute("DELETE FROM projects WHERE id = $1", project_id))


def test_legacy_redirect_hides_invisible_projects(client: WebHarness) -> None:
    """Redirect-vs-404 must not let anonymous users probe private
    repo existence."""
    ctx = client.ctx

    async def setup() -> int:
        return await insert_project(
            ctx.pool, "secret", forge_repo_id="web-secret", private=True
        )

    secret_id = client.loop.run_until_complete(setup())
    ctx.visibility = cast("VisibilityService", _StubVisibility([]))
    try:
        assert client.get("/projects/acme/secret").status_code == 404
        ctx.visibility = cast("VisibilityService", _StubVisibility([secret_id]))
        assert client.get("/projects/acme/secret").status_code == 307
    finally:
        ctx.visibility = None
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM projects WHERE id = $1", secret_id)
        )


def test_legacy_redirect_404s_on_ambiguous_owner_name(client: WebHarness) -> None:
    """The same owner/name on two forges must not resolve to an
    arbitrary one."""
    ctx = client.ctx

    async def setup() -> int:
        return await insert_project(
            ctx.pool, "widget", forge="gitea", forge_repo_id="web-gitea-1"
        )

    other_id = client.loop.run_until_complete(setup())
    try:
        assert client.get("/projects/acme/widget").status_code == 404
    finally:
        client.loop.run_until_complete(
            ctx.pool.execute("DELETE FROM projects WHERE id = $1", other_id)
        )


def test_health_and_static(client: WebHarness) -> None:
    assert client.get("/health").text == "ok"
    css = client.get("/static/style.css")
    assert "prefers-color-scheme: dark" in css.text


def test_404s(client: WebHarness) -> None:
    assert client.get("/repos/github/acme/nope").status_code == 404
    assert client.get("/repos/github/acme/widget/builds/999").status_code == 404


def test_timeago() -> None:
    now = datetime.now(tz=UTC)
    assert timeago(None) == "—"
    assert timeago(now - timedelta(days=2)) == "2d ago"
    assert timeago(now - timedelta(minutes=5)).endswith("m ago")


def test_forge_urls() -> None:
    """Each forge has its own web URL scheme; GitLab notably nests
    everything under /-/."""
    github = {"forge": "github", "url": "https://github.com/acme/widget.git"}
    gitea = {"forge": "gitea", "url": "https://gitea.example.com/acme/widget.git"}
    gitlab = {"forge": "gitlab", "url": "https://gitlab.example.com/acme/widget.git"}

    assert pr_url(github, 7) == "https://github.com/acme/widget/pull/7"
    assert pr_url(gitea, 7) == "https://gitea.example.com/acme/widget/pulls/7"
    assert (
        pr_url(gitlab, 7) == "https://gitlab.example.com/acme/widget/-/merge_requests/7"
    )

    assert branch_url(github, "main") == "https://github.com/acme/widget/tree/main"
    assert (
        branch_url(gitea, "main")
        == "https://gitea.example.com/acme/widget/src/branch/main"
    )
    assert (
        branch_url(gitlab, "main")
        == "https://gitlab.example.com/acme/widget/-/tree/main"
    )

    assert commit_url(github, "abc") == "https://github.com/acme/widget/commit/abc"
    assert (
        commit_url(gitea, "abc") == "https://gitea.example.com/acme/widget/commit/abc"
    )
    assert (
        commit_url(gitlab, "abc")
        == "https://gitlab.example.com/acme/widget/-/commit/abc"
    )

    # pull_based with an SSH clone URL: no valid href can be built,
    # the helpers return "" and templates fall back to plain text.
    ssh = {"forge": "pull_based", "url": "git@host.example.com:acme/widget.git"}
    assert commit_url(ssh, "abc") == ""
    assert branch_url(ssh, "main") == ""
    assert pr_url(ssh, 7) == ""
    # ... but http(s) pull_based URLs keep their links.
    http = {"forge": "pull_based", "url": "https://host.example.com/acme/widget.git"}
    assert commit_url(http, "abc") == "https://host.example.com/acme/widget/commit/abc"


def test_link_macros_plain_for_ssh_pull_based() -> None:
    """SSH clone URLs of pull_based projects must not leak into hrefs;
    the macros fall back to plain text."""
    env = make_env()
    project = {"forge": "pull_based", "url": "git@host.example.com:acme/machine.git"}
    out = env.from_string(
        '{% from "_macros.html" import commit_link, ref_link %}'
        '{{ commit_link(p, "c" * 40) }} {{ ref_link(p, b) }}'
    ).render(p=project, b={"pr_number": None, "branch": "main"})
    assert "git@" not in out
    assert "<a" not in out
    assert "cccccccccc" in out
    assert "main" in out


# --- log viewer / streaming / raw download ---------------------------


def test_ansi_to_html() -> None:
    html_out = ansi_to_html("\x1b[31merror\x1b[0m plain <tag>")
    assert '<span class="ansi-red">error</span>' in html_out
    assert "&lt;tag&gt;" in html_out
    # Cursor sequences stripped.
    assert ansi_to_html("\x1b[2Khello") == "hello"

    lines = render_log_lines("one\ntwo")
    assert 'id="L1"' in lines
    assert 'href="#L2"' in lines
    # Newlines between block-level spans double-space the log in <pre>.
    assert "\n" not in lines


def test_ansi_sgr_is_stateful() -> None:
    # Codes accumulate: bold must not drop the color set earlier.
    assert ansi_to_html("\x1b[31mr\x1b[1mb") == (
        '<span class="ansi-red">r</span><span class="ansi-red ansi-bold">b</span>'
    )
    # Unknown codes (dim) are ignored, not a reset.
    assert ansi_to_html("\x1b[31ma\x1b[2mb") == (
        '<span class="ansi-red">a</span><span class="ansi-red">b</span>'
    )
    # 5;31 are arguments of the (unsupported) 256-color code 38, not
    # a basic red.
    assert ansi_to_html("\x1b[38;5;31mx") == "x"
    assert ansi_to_html("\x1b[38;2;1;2;3mx") == "x"
    # systemd uses ITU colon syntax: arguments ride along inside one
    # parameter. The sequence must not leak into the output.
    out = ansi_to_html("\x1b[0;1;38:5:185meth1")
    assert out == '<span class="ansi-bold">eth1</span>'
    assert strip_ansi("\x1b[0;1;38:5:185meth1") == "eth1"


def test_osc8_hyperlinks() -> None:
    raw = "\x1b]8;;https://example.com\x1b\\click\x1b]8;;\x1b\\ plain"
    assert ansi_to_html(raw) == (
        '<a href="https://example.com" rel="nofollow">click</a> plain'
    )
    # Colored link text nests. The link survives an SGR reset.
    raw = "\x1b]8;;https://e.x\x07\x1b[31mred\x1b[0mplain\x1b]8;;\x07"
    assert ansi_to_html(raw) == (
        '<a href="https://e.x" rel="nofollow"><span class="ansi-red">red</span></a>'
        '<a href="https://e.x" rel="nofollow">plain</a>'
    )
    # Untrusted logs: only http(s) targets become links.
    assert ansi_to_html("\x1b]8;;javascript:alert(1)\x1b\\x\x1b]8;;\x1b\\") == "x"
    assert strip_ansi("\x1b]8;;https://e.x\x07click\x1b]8;;\x07") == "click"


def test_non_sgr_sequences_are_stripped() -> None:
    cases = {
        "\x1b]0;make all\x07hello": "hello",  # window title
        "\x1b(Bhello": "hello",  # charset select
        "\x1b[0 qhello": "hello",  # CSI with intermediate byte (DECSCUSR)
        "\x1b[?25lhi\x1b[?25h": "hi",  # private mode set/reset
        "\x1b7hello": "hello",  # DECSC
        "\x1b[>4;2mhello": "hello",  # xterm private CSI
        "ding\x07dong": "dingdong",  # BEL
        "a\x0bb\x0cc": "abc",  # C0 controls
        "tab\there": "tab\there",  # tab survives
    }
    for raw, expected in cases.items():
        assert ansi_to_html(raw) == expected, raw
        assert strip_ansi(raw) == expected, raw


def test_render_log_lines_carries_color_across_lines() -> None:
    # nix error blocks are colored over several lines. The reset
    # arrives lines later.
    out = render_log_lines("\x1b[31mone\ntwo\x1b[0m\nthree")
    assert '<span class="ansi-red">one</span>' in out
    assert '<span class="ansi-red">two</span>' in out
    assert ">three</span>" in out


def test_ansi_stream_state_across_chunks() -> None:
    stream = AnsiHtmlStream()
    # Escape sequence split between chunks.
    assert stream.feed("a\x1b[") == "a"
    assert stream.feed("31mred") == '<span class="ansi-red">red</span>'
    # The open color carries into the next chunk.
    assert stream.feed("still red") == '<span class="ansi-red">still red</span>'
    assert stream.feed("\x1b[0mplain") == "plain"
    # An OSC split across chunks is held until its terminator.
    assert stream.feed("a\x1b]8;;https://e") == "a"
    assert stream.feed(".x\x1b") == ""
    link = '<a href="https://e.x" rel="nofollow">link</a>'
    assert stream.feed("\\link") == link
    # A two-character escape split across chunks must not leak its
    # final byte as text.
    stream = AnsiHtmlStream()
    assert stream.feed("a\x1b(") == "a"
    assert stream.feed("Bhello") == "hello"
    # A CSI sequence with an intermediate byte split across chunks.
    assert stream.feed("b\x1b[0 ") == "b"
    assert stream.feed("qworld") == "world"


def test_ansi_stream_flushes_oversized_unterminated_osc() -> None:
    """An unterminated OSC must not buffer the rest of the stream
    forever: past a sanity bound it is flushed as plain text."""
    stream = AnsiHtmlStream()
    # Small partial sequences stay buffered awaiting their terminator.
    assert stream.feed("\x1b]8;;https://e.x") == ""
    payload = "x" * 5000
    out = stream.feed(payload)
    assert payload in out
    assert "after" in stream.feed("after")


def seed_log(client: WebHarness, tmp_path: Path) -> None:
    async def run() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        await ctx.pool.execute(
            "UPDATE build_attributes SET log_size = 42 "
            "WHERE build_id = $1 AND attr = 'x86_64-linux.bad'",
            build_id,
        )
        log_file = attribute_log_path(tmp_path, build_id, "x86_64-linux.bad")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_bytes(
            zstandard.ZstdCompressor().compress(b"\x1b[31mbuild exploded\x1b[0m\n")
        )

    client.loop.run_until_complete(run())


def test_log_viewer_and_raw(client: WebHarness, tmp_path: Path) -> None:
    seed_log(client, tmp_path)
    viewer = client.get("/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad")
    assert viewer.status_code == 200
    assert "ansi-red" in viewer.text
    assert 'id="L1"' in viewer.text

    # Prev/next navigation to the same attribute in neighboring builds.
    assert 'rel="prev"' in viewer.text
    assert "/builds/1/logs/x86_64-linux.bad" in viewer.text
    assert 'rel="next"' in viewer.text
    assert "/builds/3/logs/x86_64-linux.bad" in viewer.text

    raw = client.get("/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad.txt")
    assert "build exploded" in raw.text

    missing = client.get("/repos/github/acme/widget/builds/2/logs/nope")
    assert missing.status_code == 404


def test_structured_log_endpoints(client: WebHarness, tmp_path: Path) -> None:
    async def run() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        log_file = attribute_log_path(tmp_path, build_id, "x86_64-linux.bad")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_bytes(zstandard.ZstdCompressor().compress(b"flat\n"))
        w = LogContainerWriter()
        w.register("/nix/store/aaa-qtbase-5.0.drv", "qtbase-5.0")
        w.phase("/nix/store/aaa-qtbase-5.0.drv", "build")
        w.line("/nix/store/aaa-qtbase-5.0.drv", "\x1b[31mCC main.o\x1b[0m")
        w.line("/nix/store/aaa-qtbase-5.0.drv", "error: boom undeclared")
        w.status("/nix/store/aaa-qtbase-5.0.drv", "failed")
        # A substituted dep with no build output.
        w.register("/nix/store/bbb-zlib-1.3.drv", "zlib-1.3")
        w.status("/nix/store/bbb-zlib-1.3.drv", "built")
        container_path(log_file).write_bytes(w.finalize())

    client.loop.run_until_complete(run())
    base = "/repos/github/acme/widget/builds/2"
    attr = "x86_64-linux.bad"

    rows = client.get(f"{base}/logs/{attr}/drv/0").text
    assert 'id="d0-L1"' in rows
    assert "CC main.o" in rows

    # Standalone, shareable page for one derivation, linked from the viewer.
    viewer = client.get(f"{base}/logs/{attr}").text
    assert f"/logs/{attr}/drv/0/view" in viewer
    page = client.get(f"{base}/logs/{attr}/drv/0/view")
    assert page.status_code == 200
    assert "qtbase-5.0" in page.text
    assert 'id="d0-L1"' in page.text
    assert f"/logs/{attr}/drv/0/raw" in page.text
    assert client.get(f"{base}/logs/{attr}/drv/9/view").status_code == 404

    # Per-derivation raw: plain text, ANSI stripped.
    raw = client.get(f"{base}/logs/{attr}/drv/0/raw").text
    # Phase markers reconstructed from `ph` so raw readers keep context.
    assert raw == "Running phase: build\nCC main.o\nerror: boom undeclared"
    assert "\x1b" not in raw
    # A zero-line derivation still has a valid (empty) raw endpoint.
    assert client.get(f"{base}/logs/{attr}/drv/1/raw").text == ""
    assert client.get(f"{base}/logs/{attr}/drv/9/raw").status_code == 404

    # Search now returns rendered HTML the client swaps in.
    hits = client.get(f"{base}/search?q=undeclared").text
    assert 'class="search-name">qtbase-5.0<' in hits
    assert 'data-idx="0" data-line="2"' in hits
    assert "1 derivation," in hits
    assert "1 log match" in hits
    assert "no matches" in client.get(f"{base}/search?q=zzznope").text
    assert "no matches" in client.get(f"{base}/search").text  # empty query


def test_structured_log_window_caps_huge_derivation(
    client: WebHarness, tmp_path: Path
) -> None:
    """A derivation larger than the render cap serves a head+tail window
    with a load-more marker; ?start&end pulls a bounded middle chunk."""
    drv = "/nix/store/aaa-huge.drv"

    async def run() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        log_file = attribute_log_path(tmp_path, build_id, "x86_64-linux.bad")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        w = LogContainerWriter()
        w.register(drv, "huge")
        for i in range(12000):
            w.line(drv, f"line{i:05d}")
        w.status(drv, "built")
        container_path(log_file).write_bytes(w.finalize())

    client.loop.run_until_complete(run())
    base = "/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad"

    capped = client.get(f"{base}/drv/0").text
    assert 'id="d0-L1"' in capped  # head
    assert "line00000" in capped
    assert 'id="d0-L12000"' in capped  # tail
    assert "line11999" in capped
    assert "line05000" not in capped  # elided middle
    # The marker auto-loads the gap in bounded chunks.
    assert 'hx-trigger="intersect once"' in capped
    assert "start=2000&end=9000" in capped  # the whole gap

    # One bounded chunk per request, then a marker for the rest.
    chunk = client.get(f"{base}/drv/0?start=2000&end=9000").text
    assert 'id="d0-L2001"' in chunk
    assert "line02000" in chunk
    assert 'id="d0-L4000"' in chunk
    assert "line03999" in chunk
    assert "line04000" not in chunk
    assert "start=4000&end=9000" in chunk


def test_attr_named_dot_txt_not_shadowed_by_raw_route(
    client: WebHarness, tmp_path: Path
) -> None:
    """An attribute literally named "foo.txt" used to be unreachable:
    /logs/foo.txt matched the raw route and served attr "foo"'s log."""
    ctx = client.ctx
    ctx.state_dir = tmp_path

    async def setup() -> int:
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        for attr, content in (
            ("foo", b"plain foo log\n"),
            ("foo.txt", b"dot txt log\n"),
        ):
            f = attribute_log_path(tmp_path, build_id, attr)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(zstandard.ZstdCompressor().compress(content))
            await ctx.pool.execute(
                "INSERT INTO build_attributes (build_id, attr, system, status,"
                " log_size) VALUES ($1, $2, 'x86_64-linux', 'failed', $3)",
                build_id,
                attr,
                f.stat().st_size,
            )
        return build_id

    build_id = client.loop.run_until_complete(setup())
    try:
        base = "/repos/github/acme/widget/builds/2/logs"
        viewer = client.get(f"{base}/foo.txt")
        assert viewer.headers["content-type"].startswith("text/html")
        assert "dot txt log" in viewer.text
        assert client.get(f"{base}/raw/foo").text == "plain foo log\n"
        assert client.get(f"{base}/raw/foo.txt").text == "dot txt log\n"
        # The legacy suffix route still serves raw when nothing collides.
        assert client.get(f"{base}/foo.txt.txt").text == "dot txt log\n"
        assert client.get(f"{base}/raw/nope").status_code == 404
    finally:
        client.loop.run_until_complete(
            ctx.pool.execute(
                "DELETE FROM build_attributes WHERE build_id = $1"
                " AND attr IN ('foo', 'foo.txt')",
                build_id,
            )
        )


def test_attr_names_with_special_characters(client: WebHarness, tmp_path: Path) -> None:
    """Attrs containing / % ? # must round-trip through generated
    links and route matching."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    attr = "pkgs/o k?#100%"
    encoded = "pkgs/o%20k%3F%23100%25"

    async def setup() -> int:
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        f = attribute_log_path(tmp_path, build_id, attr)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(zstandard.ZstdCompressor().compress(b"weird log\n"))
        await ctx.pool.execute(
            "INSERT INTO build_attributes (build_id, attr, system, status, log_size)"
            " VALUES ($1, $2, 'x86_64-linux', 'failed', $3)",
            build_id,
            attr,
            f.stat().st_size,
        )
        return build_id

    build_id = client.loop.run_until_complete(setup())
    try:
        base = "/repos/github/acme/widget/builds/2"
        page = client.get(f"{base}/attrs?group=failed")
        assert f"logs/{encoded}" in page.text
        viewer = client.get(f"{base}/logs/{encoded}")
        assert viewer.status_code == 200
        assert "weird log" in viewer.text
        assert client.get(f"{base}/logs/raw/{encoded}").text == "weird log\n"
        history = client.get(f"/api/repos/github/acme/widget/attrs/{encoded}")
        assert history.status_code == 200
        assert history.json()[0]["attr"] == attr
    finally:
        client.loop.run_until_complete(
            ctx.pool.execute(
                "DELETE FROM build_attributes WHERE build_id = $1 AND attr = $2",
                build_id,
                attr,
            )
        )


def test_log_viewer_waits_for_queued_attribute(client: WebHarness) -> None:
    # The build page links queued attributes before any log exists.
    async def make_pending() -> None:
        ctx = client.ctx
        await ctx.pool.execute(
            """
            UPDATE build_attributes a SET status = 'pending'
            FROM builds b
            WHERE b.id = a.build_id AND b.number = 3
              AND a.attr = 'x86_64-linux.ok'
            """
        )

    async def restore() -> None:
        ctx = client.ctx
        await ctx.pool.execute(
            """
            UPDATE build_attributes a SET status = 'succeeded'
            FROM builds b
            WHERE b.id = a.build_id AND b.number = 3
              AND a.attr = 'x86_64-linux.ok'
            """
        )

    client.loop.run_until_complete(make_pending())
    try:
        response = client.get("/repos/github/acme/widget/builds/3/logs/x86_64-linux.ok")
        assert response.status_code == 200
        assert "waiting for the build to start" in response.text
    finally:
        client.loop.run_until_complete(restore())


def test_log_viewer_unavailable_for_logless_status(client: WebHarness) -> None:
    # failed_eval / skipped_local never produce a log. The viewer shows
    # a placeholder instead of a 404 so build-page links resolve.
    async def make_failed_eval() -> None:
        await client.ctx.pool.execute(
            """
            UPDATE build_attributes a SET status = 'failed_eval'
            FROM builds b
            WHERE b.id = a.build_id AND b.number = 3
              AND a.attr = 'x86_64-linux.ok'
            """
        )

    async def restore() -> None:
        await client.ctx.pool.execute(
            """
            UPDATE build_attributes a SET status = 'succeeded'
            FROM builds b
            WHERE b.id = a.build_id AND b.number = 3
              AND a.attr = 'x86_64-linux.ok'
            """
        )

    client.loop.run_until_complete(make_failed_eval())
    try:
        response = client.get("/repos/github/acme/widget/builds/3/logs/x86_64-linux.ok")
        assert response.status_code == 200
        assert "no log available" in response.text
    finally:
        client.loop.run_until_complete(restore())


def test_eval_error_served_like_build_log(client: WebHarness) -> None:
    """failed_eval attributes have no build log. The viewer and raw
    routes serve the stored eval trace with the same UI as build logs."""
    build_page = client.get("/repos/github/acme/widget/builds/2")
    assert "/builds/2/logs/x86_64-linux.evalfail" in build_page.text

    viewer = client.get("/repos/github/acme/widget/builds/2/logs/x86_64-linux.evalfail")
    assert viewer.status_code == 200
    assert "undefined variable" in viewer.text
    # Line anchors and ANSI colors, same as build logs.
    assert 'id="L1"' in viewer.text
    assert "ansi-red" in viewer.text
    assert "\x1b" not in viewer.text
    assert "/logs/raw/x86_64-linux.evalfail" in viewer.text
    assert (
        'data-copy-url="/repos/github/acme/widget/builds/2/logs/raw/x86_64-linux.evalfail?tail='
        in viewer.text
    )

    raw = client.get(
        "/repos/github/acme/widget/builds/2/logs/raw/x86_64-linux.evalfail"
    )
    assert raw.status_code == 200
    assert "undefined variable 'openssl_1_1'" in raw.text
    assert "\x1b" not in raw.text


# --- JSON API ----------------------------------------------------------


def test_api_projects_and_builds(client: WebHarness) -> None:
    projects = client.get("/api/repos").json()
    assert any(p["name"] == "widget" for p in projects)

    repo = client.get("/api/repos/github/acme/widget").json()
    assert repo["name"] == "widget"
    assert repo["default_branch"] == "main"

    builds = client.get("/api/repos/github/acme/widget/builds").json()
    assert builds["page"] == 1
    assert len(builds["items"]) == 3

    filtered = client.get("/api/repos/github/acme/widget/builds?status=failed").json()
    assert [b["number"] for b in filtered["items"]] == [2]

    detail = client.get("/api/repos/github/acme/widget/builds/2").json()
    assert detail["build"]["status"] == "failed"
    statuses = {a["attr"]: a["status"] for a in detail["attributes"]}
    assert statuses["x86_64-linux.bad"] == "failed"

    history = client.get("/api/repos/github/acme/widget/attrs/x86_64-linux.bad").json()
    assert len(history) == 3

    queue = client.get("/api/queue").json()
    assert [b["number"] for b in queue] == [3]


def test_api_effects_expose_reused_from(client: WebHarness) -> None:
    # An effect settled by when.changed without running points at the run
    # it reused, so API clients can tell it apart from one that ran.
    ctx = client.ctx

    async def setup() -> tuple[int, int]:
        build_ids = {
            row["number"]: row["id"]
            for row in await ctx.pool.fetch(
                "SELECT b.id, b.number FROM builds b JOIN projects p"
                " ON p.id = b.project_id WHERE p.name = 'widget'"
            )
        }
        source = await _insert_effect_run(
            ctx.pool,
            build_ids[1],
            "reusefx",
            "succeeded",
            finished_at=datetime.now(UTC),
        )
        reused = await _insert_effect_run(ctx.pool, build_ids[2], "reusefx", "pending")
        await ctx.pool.execute(
            "UPDATE effect_runs SET status = 'succeeded', reused_from = $1,"
            " started_at = now(), finished_at = now() WHERE id = $2",
            source,
            reused,
        )
        return source, reused

    source, reused = client.run(setup())
    try:
        ran = client.get("/api/repos/github/acme/widget/builds/1").json()
        settled = client.get("/api/repos/github/acme/widget/builds/2").json()
        run = client.get(f"/api/repos/github/acme/widget/effects/runs/{reused}").json()
    finally:
        client.run(
            ctx.pool.execute(
                "DELETE FROM effect_runs WHERE id = ANY($1::bigint[])",
                [reused, source],
            )
        )
    by_name = {e["name"]: e for e in ran["effects"]}
    assert by_name["reusefx"]["reused_from"] is None
    by_name = {e["name"]: e for e in settled["effects"]}
    assert by_name["reusefx"]["status"] == "succeeded"
    assert by_name["reusefx"]["reused_from"] == source
    assert run["reused_from"] == source


def test_build_rows_link_refs(client: WebHarness) -> None:
    # Branch builds link to the branch, PR builds to the pull request.
    page = client.get("/repos/github/acme/widget").text
    assert "https://github.com/acme/widget/tree/main" in page
    assert "https://github.com/acme/widget/pull/5" in page
    # Cross-project rows on the activity feed carry their own forge URL.
    activity = client.get("/builds").text
    assert "https://github.com/acme/widget/pull/5" in activity


def test_attributes_sort_building_before_pending(client: WebHarness) -> None:
    seeded = ("a-pending", "b-building", "c-failed")

    async def run() -> list[str]:
        ctx = client.ctx
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        await ctx.pool.execute(
            """
            INSERT INTO build_attributes (build_id, attr, system, status)
            VALUES ($1, 'a-pending', 'x86_64-linux', 'pending'),
                   ($1, 'b-building', 'x86_64-linux', 'building'),
                   ($1, 'c-failed', 'x86_64-linux', 'failed')
            """,
            build_id,
        )
        try:
            rows = await ctx.queries.attributes(build_id)
            return [r["attr"] for r in rows if r["attr"] in seeded]
        finally:
            await ctx.pool.execute(
                "DELETE FROM build_attributes WHERE build_id = $1 AND attr = ANY($2)",
                build_id,
                seeded,
            )

    order = client.loop.run_until_complete(run())
    assert order == ["c-failed", "b-building", "a-pending"]


def test_queue_sorts_active_before_pending(client: WebHarness) -> None:
    async def run() -> list[int]:
        ctx = client.ctx
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE name = 'widget'"
        )
        await ctx.pool.execute(
            """
            INSERT INTO builds (project_id, number, commit_sha, branch, status)
            VALUES ($1, 90, 'q1', 'main', 'pending'),
                   ($1, 91, 'q2', 'main', 'building')
            """,
            project_id,
        )
        try:
            return [b["number"] for b in await ctx.queries.queue()]
        finally:
            await ctx.pool.execute("DELETE FROM builds WHERE number IN (90, 91)")

    # Build 3 is evaluating. Both active builds come before the
    # earlier-submitted pending one.
    assert client.loop.run_until_complete(run()) == [3, 91, 90]

    assert client.get("/api/repos/github/acme/nope").status_code == 404


def test_queue_position_is_global_and_skips_running(client: WebHarness) -> None:
    """Positions number the global FIFO of queued builds: they must
    not be renumbered per viewer over the visibility-filtered subset,
    and running builds have no queue position."""
    ctx = client.ctx

    async def run() -> tuple[list, list]:
        widget_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE name = 'widget'"
        )
        gadget_id = await insert_project(ctx.pool, "gadget", forge_repo_id="web-g1")
        await ctx.pool.execute(
            """
            INSERT INTO builds (project_id, number, commit_sha, branch, status)
            VALUES ($1, 95, 'g1', 'main', 'pending'),
                   ($2, 1, 'g2', 'main', 'pending'),
                   ($1, 96, 'g3', 'main', 'pending')
            """,
            widget_id,
            gadget_id,
        )
        try:
            full = await ctx.queries.queue()
            filtered = await ctx.queries.queue([widget_id])
        finally:
            await ctx.pool.execute(
                "DELETE FROM builds WHERE project_id = $1", gadget_id
            )
            await ctx.pool.execute("DELETE FROM projects WHERE id = $1", gadget_id)
            await ctx.pool.execute("DELETE FROM builds WHERE number IN (95, 96)")
        return full, filtered

    full, filtered = client.loop.run_until_complete(run())
    # Running builds (build 3 is building) carry no queue position.
    assert [b["queue_position"] for b in full if b["status"] != "pending"] == [None]
    assert [b["queue_position"] for b in full if b["status"] == "pending"] == [1, 2, 3]
    # The filtered view keeps the GLOBAL positions: gadget's build
    # still occupies slot 2 even though this viewer cannot see it.
    assert [b["queue_position"] for b in filtered if b["status"] == "pending"] == [1, 3]


def test_openapi_docs(client: WebHarness) -> None:
    spec = client.get("/api/openapi.json").json()
    assert "/api/repos" in spec["paths"]
    # HTML pages and other non-API routes stay out of the spec.
    assert all(path.startswith("/api/") for path in spec["paths"])
    assert client.get("/docs").status_code == 200
    # Responses are typed: every operation documents a response schema.
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            content = op["responses"]["200"]["content"]
            if "application/json" not in content:
                # Plain-text log and SSE endpoints document their own
                # media type instead of a JSON schema.
                assert "text/plain" in content or "text/event-stream" in content
                continue
            schema = content["application/json"]["schema"]
            assert schema not in ({}, None), f"{method} {path}"
    assert "Build" in spec["components"]["schemas"]


# --- live logs ---------------------------------------------------------


def test_structured_live_stream(
    client: WebHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running attribute with a capture streams per-derivation deltas;
    the viewer wires the structured client to that stream."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry
    monkeypatch.setattr(logs_mod, "LIVE_TAIL", 3)

    async def run() -> tuple[str, str]:
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        writer = LogWriter(path=tmp_path / "logs" / "live" / "x86_64-linux.ok.zst")
        cap = StructuredCapture(clock=lambda: 1.0)
        writer.capture = cap
        cap.start_build(1, "/nix/store/aaa-qtbase-5.0.drv")
        for i in range(1, 6):
            cap.log_line(1, f"CC early{i}.o")
        cap.log_line(1, "CC main.o")
        registry.register(build_id, "x86_64-linux.ok", writer)
        try:
            base = "/repos/github/acme/widget/builds/3/logs/x86_64-linux.ok"
            viewer = (await client.http.get(base)).text
            # The shareable drv page also serves the running attribute,
            # rendered from the live capture.
            drv_page = (await client.http.get(f"{base}/drv/1/view")).text
            assert "qtbase-5.0" in drv_page
            assert "CC main.o" in drv_page
            assert "format=structured" in drv_page  # follows the stream
            task = asyncio.ensure_future(
                client.http.get(f"{base}/stream?format=structured")
            )
            await asyncio.sleep(0.1)
            cap.phase(1, "build")
            cap.log_line(1, "\x1b[31mCC failed\x1b[0m")
            cap.close()
            stream = (await task).text
        finally:
            registry.unregister(build_id, "x86_64-linux.ok")
        return viewer, stream

    viewer, stream = client.loop.run_until_complete(run())
    assert "const LIVE = true" in viewer
    assert "data-base=" in viewer  # #drv-list follows the stream
    # Live page groups cards by status like the finished view.
    assert 'id="failed-cards"' in viewer
    assert 'id="building-cards"' in viewer
    assert 'id="succeeded-list"' in viewer
    # Live cards link the drv page but not raw (container-backed only).
    assert "/drv/1/view" in stream
    assert "/drv/1/raw" not in stream
    assert "event: state" in stream
    assert '"name":"qtbase-5.0"' in stream  # snapshot burst
    # Rows are rendered server-side (ANSI applied), not shipped as raw text.
    # The snapshot carries only the tail (#168), numbered absolutely.
    state_line = next(ln for ln in stream.splitlines() if '"card"' in ln)
    assert "CC early3.o" not in state_line
    assert "d1-L4" in state_line
    assert "drv/1?start=0&end=3" in state_line  # loads them on scroll-up
    assert '"text"' not in stream
    # The phase divider and the line queued behind it coalesce into one
    # rendered delta.
    assert stream.count("event: delta") == 1
    assert "phase-sep" in stream
    assert "ansi-red" in stream
    assert "event: done" in stream


def test_drv_raw_serves_running_attribute(client: WebHarness, tmp_path: Path) -> None:
    """The per-derivation raw link works during the build, served from the live capture."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry

    async def run() -> None:
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        writer = LogWriter(path=tmp_path / "logs" / "live" / "x86_64-linux.ok.zst")
        cap = StructuredCapture(clock=lambda: 1.0)
        writer.capture = cap
        cap.start_build(1, "/nix/store/aaa-qtbase-5.0.drv")
        cap.log_line(1, "CC main.o")
        cap.phase(1, "build")
        cap.log_line(1, "\x1b[31mCC failed\x1b[0m")
        registry.register(build_id, "x86_64-linux.ok", writer)
        try:
            base = "/repos/github/acme/widget/builds/3/logs/x86_64-linux.ok"
            raw = await client.http.get(f"{base}/drv/1/raw")
            assert raw.status_code == 200
            assert "CC main.o" in raw.text
            assert "Running phase: build" in raw.text
            assert "\x1b" not in raw.text  # ANSI stripped
            assert (await client.http.get(f"{base}/drv/99/raw")).status_code == 404
        finally:
            registry.unregister(build_id, "x86_64-linux.ok")

    client.loop.run_until_complete(run())


def test_log_sse_stream_caps_history_backlog(
    client: WebHarness, tmp_path: Path
) -> None:
    """Subscribing late to a huge log must not render the entire
    history through the ANSI pipeline. Only a bounded tail replays."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry

    async def run() -> str:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        run_id = await _insert_scheduled_run(
            ctx.pool, project_id, effect="big", status="running"
        )
        writer = LogWriter(path=effect_run_log_path(tmp_path, run_id))
        await writer.write("".join(f"line{i:05d}\n" for i in range(3000)).encode())
        registry.register_effect(run_id, writer)
        try:
            url = f"/repos/github/acme/widget/effects/runs/{run_id}/stream"
            stream_task = asyncio.ensure_future(client.http.get(url))
            await asyncio.sleep(0.1)
            await writer.close()
            return (await stream_task).text
        finally:
            registry.unregister_effect(run_id)

    stream = client.loop.run_until_complete(run())
    assert "line02999" in stream
    assert "line00000" not in stream
    assert "truncated" in stream


def test_log_sse_stream_neutralizes_carriage_returns(
    client: WebHarness, tmp_path: Path
) -> None:
    """EventSource treats a bare CR as a line terminator: log content
    after \r would escape the data: framing and could forge SSE
    fields like a premature "event: done"."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry

    async def run() -> str:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        run_id = await _insert_scheduled_run(
            ctx.pool, project_id, effect="cr", status="running"
        )
        writer = LogWriter(path=effect_run_log_path(tmp_path, run_id))
        await writer.write(b"progress 1%\rprogress 2%\r\nevent: done\rtail\n")
        registry.register_effect(run_id, writer)
        try:
            url = f"/repos/github/acme/widget/effects/runs/{run_id}/stream"
            stream_task = asyncio.ensure_future(client.http.get(url))
            await asyncio.sleep(0.1)
            await writer.close()
            return (await stream_task).text
        finally:
            registry.unregister_effect(run_id)

    stream = client.loop.run_until_complete(run())
    body_lines = stream.split("\n")
    # The only event: line is the terminal done marker.
    assert [li for li in body_lines if li.startswith("event:")] == ["event: done"]
    # No raw CR may reach the wire inside a data: payload.
    assert "\r" not in stream
    assert "progress 2%" in stream


def test_api_builds_commit_filter(client: WebHarness) -> None:
    hits = client.get("/api/repos/github/acme/widget/builds?commit=sha-2").json()
    assert [b["number"] for b in hits["items"]] == [2]
    misses = client.get("/api/repos/github/acme/widget/builds?commit=ffff").json()
    assert misses["items"] == []


def test_log_tail_param(client: WebHarness, tmp_path: Path) -> None:
    seed_log(client, tmp_path)
    full = client.get("/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad.txt")
    assert "build exploded" in full.text
    tail = client.get(
        "/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad.txt?tail=1"
    )
    # ANSI escapes are stripped from the plain-text view.
    assert tail.text == "build exploded\n"


def test_api_build_failures(client: WebHarness, tmp_path: Path) -> None:
    seed_log(client, tmp_path)
    summary = client.get("/api/repos/github/acme/widget/builds/2/failures").json()
    assert summary["status"] == "failed"
    failed = {f["attr"]: f for f in summary["failures"]}
    assert "x86_64-linux.bad" in failed
    assert "build exploded" in failed["x86_64-linux.bad"]["log_tail"]
    # Succeeded attributes are not in the failure summary.
    assert "x86_64-linux.ok" not in failed


def test_api_build_failures_rejects_non_positive_tail(
    client: WebHarness, tmp_path: Path
) -> None:
    """splitlines()[-0:] is the WHOLE list: tail=0 must not dump the
    full log of every failed attribute."""
    seed_log(client, tmp_path)
    build_id = client.loop.run_until_complete(
        client.ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
    )
    log_file = attribute_log_path(tmp_path, build_id, "x86_64-linux.bad")
    lines = "".join(f"line {i}\n" for i in range(60))
    log_file.write_bytes(zstandard.ZstdCompressor().compress(lines.encode()))

    base = "/api/repos/github/acme/widget/builds/2/failures"
    assert client.get(f"{base}?tail=0").status_code == 422
    one = client.get(f"{base}?tail=1").json()
    tails = [f["log_tail"] for f in one["failures"] if f["attr"] == "x86_64-linux.bad"]
    assert tails == ["line 59"]


def test_llms_txt(client: WebHarness) -> None:
    response = client.get("/llms.txt")
    assert response.status_code == 200
    assert "/api/openapi.json" in response.text
    assert "failures" in response.text
    assert "/effects/runs/{id}/text" in response.text


def test_event_broker_pushes_status_changes(
    client: WebHarness, postgres_dsn: str
) -> None:
    """Trigger -> NOTIFY -> broker -> subscriber queue, end to end."""

    async def run() -> tuple[dict, dict]:
        pool = await asyncpg.create_pool(postgres_dsn)
        broker = EventBroker(pool)
        await broker.start()
        build_id = await pool.fetchval("SELECT id FROM builds WHERE number = 3")
        ours = broker.subscribe(build_id=build_id)
        other_build = broker.subscribe(build_id=build_id + 1000)
        await pool.execute(
            "UPDATE build_attributes SET status = 'failed' "
            "WHERE build_id = $1 AND attr = 'x86_64-linux.ok'",
            build_id,
        )
        attr_event = json.loads(await asyncio.wait_for(ours.queue.get(), 5))
        await pool.execute(
            "UPDATE builds SET status = 'failed' WHERE id = $1", build_id
        )
        build_event = json.loads(await asyncio.wait_for(ours.queue.get(), 5))
        assert other_build.queue.empty()
        # Restore the seeded state for later tests.
        await pool.execute(
            "UPDATE build_attributes SET status = 'succeeded' "
            "WHERE build_id = $1 AND attr = 'x86_64-linux.ok'",
            build_id,
        )
        await pool.execute(
            "UPDATE builds SET status = 'building' WHERE id = $1", build_id
        )
        await broker.stop()
        await pool.close()
        return attr_event, build_event

    attr_event, build_event = client.loop.run_until_complete(run())
    assert attr_event["attr"] == "x86_64-linux.ok"
    assert attr_event["status"] == "failed"
    assert "attr" not in build_event
    assert build_event["status"] == "failed"


def test_events_stream_coalesces_burst(client: WebHarness) -> None:
    """A burst of status changes collapses to one SSE refetch signal."""
    ctx = client.ctx
    broker = client.app.state.event_broker
    request = Request({"type": "http", "headers": [], "query_string": b""})

    async def run() -> None:
        sub = broker.subscribe(build_id=7, visible=None)
        gen = events_module.event_stream(ctx, request, broker, sub)
        assert (await anext(gen)).startswith("retry:")
        for _ in range(5):
            broker._on_notify(  # noqa: SLF001
                None,
                None,
                None,
                json.dumps({"build_id": 7, "project_id": 1, "status": "building"}),
            )
        async with asyncio.timeout(5):
            line = await anext(gen)
        assert line.startswith("event: status\ndata:")
        assert sub.queue.empty()  # the rest of the burst was dropped
        await gen.aclose()

    client.loop.run_until_complete(run())


def test_events_stream_refreshes_visibility(
    client: WebHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long-lived /events stream must re-resolve the viewer's
    visibility set instead of keeping the subscribe-time snapshot:
    revoking access must stop private events mid-stream (and granting
    it must start them, which is what this test observes)."""
    monkeypatch.setattr(events_module, "KEEPALIVE_SECONDS", 0.05)
    monkeypatch.setattr(events_module, "VISIBILITY_REFRESH_SECONDS", 0.0)
    ctx = client.ctx
    broker = client.app.state.event_broker
    stub = _StubVisibility([])
    ctx.visibility = cast("VisibilityService", stub)

    async def run() -> list[str]:
        widget_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE name = 'widget'"
        )
        cookie = client.signer.session_for(
            User(provider="github", username="alice"), "sse-session"
        )
        request = Request(
            {
                "type": "http",
                "headers": [(b"cookie", f"{SESSION_COOKIE}={cookie}".encode())],
                "query_string": b"",
            }
        )
        sub = broker.subscribe(visible=set())
        gen = events_module.event_stream(ctx, request, broker, sub)
        assert (await anext(gen)).startswith("retry:")
        # Invisible at notify time: filtered out before the queue.
        broker._on_notify(  # noqa: SLF001
            None, None, None, json.dumps({"project_id": widget_id, "mark": "one"})
        )
        stub.visible = [widget_id]
        # The next iteration re-resolves visibility before keepalive.
        async with asyncio.timeout(5):
            assert "keepalive" in await anext(gen)
        broker._on_notify(  # noqa: SLF001
            None, None, None, json.dumps({"project_id": widget_id, "mark": "two"})
        )
        received = []
        async with asyncio.timeout(5):
            async for line in gen:
                if "data:" in line:
                    received.append(line)
                    break
        # Refreshes re-authenticate instead of reusing the request's
        # cached user: a logout mid-stream must be picked up.
        assert stub.seen_users[-1].qualified == "github:alice"  # type: ignore[attr-defined]
        assert ctx.revoked_sessions is not None
        await ctx.revoked_sessions.revoke("sse-session", 60)
        async with asyncio.timeout(5):
            assert "keepalive" in await anext(gen)
        assert stub.seen_users[-1] is None
        await gen.aclose()
        return received

    try:
        received = client.loop.run_until_complete(run())
    finally:
        ctx.visibility = None
    assert len(received) == 1
    assert "two" in received[0]
    assert "one" not in received[0]


def test_attribute_search(client: WebHarness) -> None:
    # Results keep the group structure, opened and filtered.
    found = client.get("/repos/github/acme/widget/builds/2/attrs?q=bad")
    assert "x86_64-linux.bad" in found.text
    assert "x86_64-linux.ok" not in found.text
    assert "1 failed" in found.text
    assert "succeeded" not in found.text
    by_name = client.get("/repos/github/acme/widget/builds/2/attrs?q=other")
    assert "1 succeeded" in by_name.text
    assert "open>" in by_name.text
    # Clearing the query restores the unfiltered view.
    empty = client.get("/repos/github/acme/widget/builds/2/attrs?q=")
    assert "2 succeeded" in empty.text
    assert "attrs?group=succeeded" in empty.text


def test_css_covers_every_status() -> None:
    """Status values double as CSS classes. A missing rule silently
    renders a grey icon."""
    css = (Path(__file__).parent.parent / "web" / "static" / "style.css").read_text()
    statuses = (
        {s.value for s in AttributeStatus}
        | set(BuildStatus.TERMINAL)
        | {
            BuildStatus.PENDING,
            BuildStatus.EVALUATING,
            BuildStatus.BUILDING,
        }
    )
    missing = [s for s in statuses if f".{s}" not in css]
    assert not missing


def test_build_page_shows_effects(client: WebHarness) -> None:
    async def seed_effects() -> None:
        ctx = client.ctx
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        await ctx.pool.execute(
            "UPDATE builds SET status = 'succeeded' WHERE id = $1", build_id
        )
        await _insert_effect_run(
            ctx.pool,
            build_id,
            "deploy",
            "failed",
            error="ssh: connection refused",
            log_size=42,
            finished_at=datetime.now(UTC),
        )
        await _insert_effect_run(ctx.pool, build_id, "notify", "running")
        pr_build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        await ctx.pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status, finished_at) "
            "VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'deploy', 'skipped', now())",
            pr_build_id,
        )

    client.loop.run_until_complete(seed_effects())
    text = client.get("/repos/github/acme/widget/builds/2").text
    assert "Effects" in text
    assert 'id="effects-status" class="status running"' in text
    assert "deploy" in text
    assert "ssh: connection refused" in text
    # Both finished-with-log and running effects link to the viewer.
    assert text.count("/effects/runs/") == 2
    # Builds without effects don't render the section.
    assert "Effects" not in client.get("/repos/github/acme/widget/builds/1").text
    pr_text = client.get("/repos/github/acme/widget/builds/3").text
    assert 'id="effects-status" class="status skipped"' in pr_text
    assert "not run for pull requests" in pr_text
    assert "effects/restart" not in pr_text
    # The builds list folds live or failed effects into the single status icon.
    listing = client.get("/repos/github/acme/widget").text
    assert 'title="effects running"' in listing
    assert 'title="effects skipped"' not in listing


def test_build_page_shows_event_effects(client: WebHarness) -> None:
    async def seed() -> None:
        ctx = client.ctx
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        await ctx.pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status,"
            " skip_reason, actor, finished_at)"
            " SELECT project_id, 'pull_request', id, 'plan', 'skipped',"
            " 'needs write access (actor github:mallory: none)', 'github:mallory',"
            " now() FROM builds WHERE id = $1",
            build_id,
        )

        await ctx.pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, name, status,"
            " error, log_size, finished_at)"
            " SELECT project_id, 'check', id, 'comment.apply', 'failed',"
            " 'error: attribute hcloudx missing', 10, now()"
            " FROM builds WHERE id = $1",
            build_id,
        )
        await builds_gen.record_effect_eval_error(
            ctx.pool,
            build_id=build_id,
            source="onPush",
            error="error: undefined variable typo0",
            code_rev=None,
        )

    client.loop.run_until_complete(seed())
    text = client.get("/repos/github/acme/widget/builds/3").text
    # Evaluation failures are rows of the same list as runs.
    assert "undefined variable typo0" in text
    assert "evaluation" in text
    assert "pull_request" in text
    assert "needs write access" in text
    assert "comment.apply" in text
    assert "hcloudx missing" in text


def test_build_page_groups_dependency_checks_apart(client: WebHarness) -> None:
    """Checks only build an effect's dependencies, so passing ones are
    listed after the runs. A failing check still needs attention."""

    async def seed() -> None:
        pool = client.ctx.pool
        build_id = await pool.fetchval("SELECT id FROM builds WHERE number = 3")
        await _insert_effect_run(
            pool, build_id, "rollout", "succeeded", finished_at=datetime.now(UTC)
        )
        for name, status in (("comment.ok", "succeeded"), ("comment.bad", "failed")):
            await pool.execute(
                "INSERT INTO effect_runs (project_id, kind, build_id, name, status,"
                " finished_at) SELECT project_id, 'check', id, $2, $3, now()"
                " FROM builds WHERE id = $1",
                build_id,
                name,
                status,
            )

    client.loop.run_until_complete(seed())
    text = client.get("/repos/github/acme/widget/builds/3").text
    headers = re.findall(r'<div class="grp">([^<]+)</div>', text)
    assert headers == ["Needs attention", "Done", "Dependency checks"]
    order = [
        text.index(f"<code>{n}</code>")
        for n in ("comment.bad", "rollout", "comment.ok")
    ]
    assert order == sorted(order)
    assert "build only" in text


def test_effect_log_raw_text(client: WebHarness, tmp_path: Path) -> None:
    async def seed_effect_log() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        run_id = await _insert_effect_run(
            ctx.pool,
            build_id,
            "deploy2",
            "succeeded",
            log_size=42,
            finished_at=datetime.now(UTC),
        )
        _write_effect_log(tmp_path, run_id, b"activating system...\n")

    client.loop.run_until_complete(seed_effect_log())
    # Old per-build URL redirects to the run.
    response = client.get(
        "/repos/github/acme/widget/builds/2/logs/effect:deploy2.txt",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "/effects/runs/" in str(response.url)
    assert "activating system" in response.text


def test_effect_log_viewer_status_icon(client: WebHarness, tmp_path: Path) -> None:
    """The effect log page shows the same status icon as the build page."""

    async def seed_effect_log() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        run_id = await _insert_effect_run(
            ctx.pool,
            build_id,
            "deploy3",
            "succeeded",
            log_size=42,
            finished_at=datetime.now(UTC),
        )
        _write_effect_log(tmp_path, run_id, b"activating system...\n")

    client.loop.run_until_complete(seed_effect_log())
    text = client.get(
        "/repos/github/acme/widget/builds/2/logs/effect:deploy3", follow_redirects=True
    ).text
    assert "status-icon succeeded" in text
    assert "effect of <a" in text
    # Controls must target the effect endpoints, not /attrs/effect:...
    assert "attrs/effect" not in text


def test_effect_changes_notify_build_events(client: WebHarness) -> None:
    """The page's SSE refresh rides on build_events. Without a trigger
    on effect_runs the Effects section never updates live."""

    async def run() -> list[str]:
        ctx = client.ctx
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        received: list[str] = []
        conn = await ctx.pool.acquire()
        listener = lambda *args: received.append(args[3])  # noqa: E731
        try:
            await conn.add_listener("build_events", listener)
            await ctx.pool.execute(
                "INSERT INTO effect_runs (project_id, kind, build_id, name) VALUES ((SELECT project_id FROM builds WHERE id = $1), 'push', $1, 'fxlive')",
                build_id,
            )
            await ctx.pool.execute(
                "UPDATE effect_runs SET status = 'succeeded', "
                "finished_at = now() WHERE build_id = $1 AND name = 'fxlive'",
                build_id,
            )
            await asyncio.sleep(0.2)
        finally:
            await conn.remove_listener("build_events", listener)
            await ctx.pool.release(conn)
        return received

    received = client.loop.run_until_complete(run())
    payloads = [json.loads(r) for r in received]
    assert [p["status"] for p in payloads] == ["running", "succeeded"]
    assert all(p["effect"] == "fxlive" for p in payloads)


def test_effects_state_api(client: WebHarness, tmp_path: Path) -> None:
    tokens = TaskTokens()
    client.app.include_router(create_state_router(tmp_path, tokens))
    token = tokens.issue(7)

    auth = {"Authorization": f"Bearer {token}"}
    url = "/api/v1/current-task/state/known-hosts/data"

    async def run() -> None:
        assert (await client.http.get(url)).status_code == 401
        assert (await client.http.get(url, headers=auth)).status_code == 404
        put = await client.http.put(url, headers=auth, content=b"host key\n")
        assert put.status_code == 200
        got = await client.http.get(url, headers=auth)
        assert got.status_code == 200
        assert got.content == b"host key\n"
        # quote() keeps dots: "." and ".." would resolve to the
        # project directory and its parent (reachable via %2E%2E).
        for dots in ("%2E%2E", "%2E"):
            dot_url = f"/api/v1/current-task/state/{dots}/data"
            put = await client.http.put(dot_url, headers=auth, content=b"x")
            assert put.status_code == 400
        # Revoked token: effects cannot reach the API after their run.
        tokens.revoke(token)
        assert (await client.http.get(url, headers=auth)).status_code == 401

    client.loop.run_until_complete(run())
    # Scoped under the project directory, name percent-encoded.
    assert (tmp_path / "effects-state" / "7" / "known-hosts").exists()


def test_pr_comment_api(client: WebHarness) -> None:
    tokens = TaskTokens()
    posted: list[tuple] = []

    class FakeForgePr:
        async def comment(
            self, info: RepoInfo, number: int, body: str, marker: str | None
        ) -> None:
            posted.append((info.name, number, body, marker))

    client.ctx.forge_pr = FakeForgePr()  # type: ignore[assignment]
    client.app.include_router(create_task_router(client.ctx, tokens))
    project_id = client.loop.run_until_complete(
        client.ctx.pool.fetchval("SELECT id FROM projects WHERE name = 'widget'")
    )
    push = EffectIdentity(
        forge="github",
        owner="acme",
        repo="widget",
        effect="plan",
        branch="main",
        event="push",
    )
    pr_token = tokens.issue(
        project_id, dataclasses.replace(push, event="pull_request", pr_number=5)
    )
    push_token = tokens.issue(project_id, push)
    url = "/api/v1/pr-comment"

    async def run() -> None:
        body = {"body": "plan ok", "marker": "plan"}
        assert (await client.http.post(url, json=body)).status_code == 401
        push = {"Authorization": f"Bearer {push_token}"}
        assert (await client.http.post(url, json=body, headers=push)).status_code == 403
        auth = {"Authorization": f"Bearer {pr_token}"}
        assert (await client.http.post(url, json=body, headers=auth)).status_code == 200

    client.loop.run_until_complete(run())
    assert posted == [("acme/widget", 5, "plan ok", "plan")]


def test_workload_identity_api(client: WebHarness, tmp_path: Path) -> None:
    issuer = load_issuer(tmp_path, "http://ci.example")
    tokens = TaskTokens()
    client.app.include_router(create_workload_identity_router(issuer, tokens))
    identity = EffectIdentity(
        forge="github",
        owner="acme",
        repo="widgets",
        event="push",
        effect="default.deploy",
        branch="main",
        allowed_audiences=("https://cache.example.com",),
    )
    run_token = tokens.issue(7, identity)
    discovery_token = tokens.issue(7)
    url = "/api/v1/id-token"
    body = {"audience": "https://cache.example.com"}

    async def run() -> None:
        doc = await client.http.get("/.well-known/openid-configuration")
        assert doc.json()["issuer"] == "http://ci.example"
        jwks = await client.http.get("/.well-known/jwks.json")
        assert jwks.json()["keys"]

        # Only a valid task token of an effect run may mint tokens.
        assert (await client.http.post(url, json=body)).status_code == 401
        bad = {"Authorization": "Bearer nope"}
        assert (await client.http.post(url, json=body, headers=bad)).status_code == 401
        disc = {"Authorization": f"Bearer {discovery_token}"}
        assert (await client.http.post(url, json=body, headers=disc)).status_code == 403

        auth = {"Authorization": f"Bearer {run_token}"}
        # Only audiences the effect declared via idTokenAudiences.
        wrong = {"audience": "https://other.example.com"}
        assert (
            await client.http.post(url, json=wrong, headers=auth)
        ).status_code == 403

        resp = await client.http.post(url, json=body, headers=auth)
        assert resp.status_code == 200
        data = resp.json()
        assert data["expires_at"]
        key_set = KeySet.import_key_set(jwks.json())
        claims = jwt.decode(data["token"], key_set, algorithms=["RS256"]).claims
        assert claims["sub"] == "repo:github:acme/widgets:ref:refs/heads/main"
        assert claims["aud"] == "https://cache.example.com"
        assert claims["iss"] == "http://ci.example"

    client.loop.run_until_complete(run())


def test_logout_revokes_session_cookie(postgres_dsn: str) -> None:
    """A captured copy of the session cookie must stop authenticating
    once the user logs out, even though the cookie itself is still
    validly signed and unexpired."""

    def configure(app: FastAPI) -> None:
        ctx = app.state.web_context
        app.include_router(
            create_auth_router(
                {},
                ctx.signer,
                "http://test",
                revoked_sessions=ctx.revoked_sessions,
            )
        )

        @app.get("/whoami")
        async def whoami(request: Request) -> JSONResponse:
            user = await ctx.request_user(request)
            return JSONResponse({"user": user.qualified if user else None})

    with web_harness(postgres_dsn, configure=configure) as harness:
        cookie = harness.signer.session_for(
            User(provider="github", username="alice"), "sid-logout-test"
        )
        headers = cookie_header({SESSION_COOKIE: cookie})

        before = harness.run(harness.http.get("/whoami", headers=headers))
        assert before.json() == {"user": "github:alice"}

        logout = harness.run(
            harness.http.post("/logout", headers=headers | {"Origin": "http://test"})
        )
        assert logout.status_code == 303

        after = harness.run(harness.http.get("/whoami", headers=headers))
        assert after.json() == {"user": None}


def test_gitlab_nested_group_routes(client: WebHarness) -> None:
    """GitLab nested-group projects have "/" in the owner. The web and
    API routes must still resolve them."""

    async def setup() -> None:
        pool = client.ctx.pool
        project_id = await insert_project(
            pool,
            "proj",
            forge="gitlab",
            forge_repo_id="nested-1",
            owner="group/sub",
            url="https://gitlab.example.com/group/sub/proj.git",
        )
        await insert_build(pool, project_id, number=1, status="succeeded")

    client.run(setup())
    page = client.get("/repos/gitlab/group/sub/proj")
    assert page.status_code == 200
    api = client.get("/api/repos/gitlab/group/sub/proj")
    assert api.status_code == 200
    assert api.json()["owner"] == "group/sub"
    build_page = client.get("/repos/gitlab/group/sub/proj/builds/1")
    assert build_page.status_code == 200
    build_api = client.get("/api/repos/gitlab/group/sub/proj/builds/1")
    assert build_api.status_code == 200


async def _insert_scheduled_run(  # noqa: PLR0913
    pool: asyncpg.Pool,
    project_id: int,
    *,
    schedule_name: str = "nightly",
    effect: str = "deploy",
    status: str = "succeeded",
    error: str | None = None,
) -> int:
    return await pool.fetchval(
        "INSERT INTO effect_runs "
        "(project_id, kind, schedule_name, name, status, error, finished_at) "
        "VALUES ($1, 'schedule', $2, $3, $4, $5, now()) RETURNING id",
        project_id,
        schedule_name,
        effect,
        status,
        error,
    )


def _write_effect_log(state_dir: Path, run_id: int, data: bytes) -> None:
    path = effect_run_log_path(state_dir, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zstandard.ZstdCompressor().compress(data))


async def _insert_effect_run(  # noqa: PLR0913
    pool: asyncpg.Pool,
    build_id: int,
    name: str,
    status: str,
    *,
    error: str | None = None,
    log_size: int = 0,
    finished_at: datetime | None = None,
) -> int:
    return await pool.fetchval(
        "INSERT INTO effect_runs"
        " (project_id, kind, build_id, name, status, error, log_size, finished_at)"
        " SELECT project_id, 'push', id, $2, $3, $4, $5, $6"
        " FROM builds WHERE id = $1 RETURNING id",
        build_id,
        name,
        status,
        error,
        log_size,
        finished_at,
    )


def test_scheduled_run_viewer_renders_ansi(client: WebHarness, tmp_path: Path) -> None:
    """The scheduled-run viewer renders the log as HTML (ANSI -> spans),
    not as a raw text dump."""
    ctx = client.ctx
    ctx.state_dir = tmp_path

    async def setup() -> int:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        run_id = await _insert_scheduled_run(ctx.pool, project_id)
        _write_effect_log(tmp_path, run_id, b"\x1b[31;1merror:\x1b[0m boom\n")
        return run_id

    run_id = client.run(setup())
    resp = client.get(f"/repos/github/acme/widget/effects/runs/{run_id}")
    assert resp.status_code == 200
    assert "ansi-red" in resp.text
    assert f"runs/{run_id}.txt" in resp.text  # raw link present
    assert (
        f'data-copy-url="/repos/github/acme/widget/effects/runs/{run_id}.txt?tail='
        in resp.text
    )
    # Raw route still works and is not shadowed by the HTML viewer.
    raw = client.get(f"/repos/github/acme/widget/effects/runs/{run_id}.txt")
    assert raw.status_code == 200
    assert "error: boom" in raw.text
    assert "\x1b[" not in raw.text


def test_scheduled_run_viewer_cross_project_404(client: WebHarness) -> None:
    """A run belonging to another project must not be reachable through
    this project's URL."""
    ctx = client.ctx

    async def setup() -> int:
        other = await insert_project(
            ctx.pool, "other", forge_repo_id="sched-other", url="u"
        )
        return await _insert_scheduled_run(ctx.pool, other)

    run_id = client.run(setup())
    assert (
        client.get(f"/repos/github/acme/widget/effects/runs/{run_id}").status_code
        == 404
    )


def test_scheduled_run_log_unavailable_placeholder(
    client: WebHarness, tmp_path: Path
) -> None:
    """A run row that outlives its pruned .zst renders a placeholder
    (HTTP 200), not a 404 that would break the history link."""
    ctx = client.ctx
    ctx.state_dir = tmp_path

    async def setup() -> int:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        return await _insert_scheduled_run(ctx.pool, project_id, effect="pruned")

    run_id = client.run(setup())
    resp = client.get(f"/repos/github/acme/widget/effects/runs/{run_id}")
    assert resp.status_code == 200
    assert "log unavailable" in resp.text


def test_scheduled_run_viewer_waiting_before_log(client: WebHarness) -> None:
    """A running run whose writer is not registered yet shows a waiting
    state, not the pruned-log placeholder."""
    ctx = client.ctx

    async def setup() -> int:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        return await _insert_scheduled_run(
            ctx.pool, project_id, effect="starting", status="running"
        )

    run_id = client.run(setup())
    resp = client.get(f"/repos/github/acme/widget/effects/runs/{run_id}")
    assert resp.status_code == 200
    assert "waiting for the run to start" in resp.text
    assert "log unavailable" not in resp.text


def test_project_tabs_link_builds_and_effects(client: WebHarness) -> None:
    """Both project pages carry the tabs, with the failed-run count on
    the effects tab."""
    ctx = client.ctx

    async def setup() -> None:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        await ctx.pool.execute("DELETE FROM effect_runs WHERE schedule_name = 'tab'")
        await _insert_scheduled_run(
            ctx.pool, project_id, schedule_name="tab", effect="x", status="failed"
        )

    client.run(setup())
    repo = client.get("/repos/github/acme/widget").text
    effects = client.get("/repos/github/acme/widget/effects").text
    for text in (repo, effects):
        assert 'href="/repos/github/acme/widget/effects"' in text
        assert re.search(r"tab-count\">\d+ failing<", text)
    assert re.search(r'href="/repos/github/acme/widget"\s+aria-current="page"', repo)
    assert re.search(r'effects"\s+aria-current="page"', effects)


def test_failing_badge_counts_effects_whose_latest_run_failed(
    client: WebHarness,
) -> None:
    """A failure stops counting once the same effect succeeds again, and
    every tag is one effect for this."""
    ctx = client.ctx

    async def failing() -> int:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        return int(await ctx.queries.failing_effects(project_id))

    async def run(kind: str, name: str, status: str, schedule: str | None) -> None:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        build_id = (
            None
            if kind == "schedule"
            else await ctx.pool.fetchval(
                "SELECT id FROM builds WHERE project_id = $1 LIMIT 1", project_id
            )
        )
        await ctx.pool.execute(
            "INSERT INTO effect_runs (project_id, kind, build_id, schedule_name,"
            " name, status, finished_at) VALUES ($1, $2, $3, $4, $5, $6, now())",
            project_id,
            kind,
            build_id,
            schedule,
            name,
            status,
        )

    client.run(ctx.pool.execute("DELETE FROM effect_runs"))
    assert client.run(failing()) == 0
    client.run(run("schedule", "gc", "failed", "nightly"))
    client.run(run("tag:v1", "release", "failed", None))
    assert client.run(failing()) == 2
    # The next tag succeeding clears the tag failure, a later schedule run
    # the schedule failure.
    client.run(run("tag:v2", "release", "succeeded", None))
    assert client.run(failing()) == 1
    client.run(run("schedule", "gc", "succeeded", "nightly"))
    assert client.run(failing()) == 0


def test_old_schedule_history_url_redirects(client: WebHarness) -> None:
    resp = client.run(
        client.http.get(
            "/repos/github/acme/widget/schedules/runs",
            params={"schedule": "a b", "effect": "x"},
        )
    )
    assert resp.status_code == 301
    assert resp.headers["location"] == (
        "/repos/github/acme/widget/effects?trigger=schedule&schedule=a+b&effect=x"
    )


def test_project_effects_filter_and_paginate(client: WebHarness) -> None:
    """Status filters and counts come from SQL over all runs, the cursor
    pages past the page size, and names with slashes route safely."""
    ctx = client.ctx

    async def setup() -> list[int]:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        await ctx.pool.execute("DELETE FROM effect_runs WHERE schedule_name = 'pg'")
        # One old failure under many newer successes.
        return [
            await _insert_scheduled_run(
                ctx.pool,
                project_id,
                schedule_name="pg",
                effect="a/b c",
                status="failed" if i == 0 else "succeeded",
            )
            for i in range(PAGE_SIZE + 6)
        ]

    ids = client.run(setup())
    base = "/repos/github/acme/widget/effects"
    params = {"trigger": "schedule", "schedule": "pg", "effect": "a/b c"}

    def get(**extra: str) -> str:
        resp = client.run(client.http.get(base, params={**params, **extra}))
        assert resp.status_code == 200
        return resp.text

    failed = get(status="failed")
    assert failed.count("run #") == 1
    assert f"run #{ids[0]}" in failed
    first = get()
    assert first.count("run #") == PAGE_SIZE
    assert "failed runs 1" in first
    # Newest first.
    assert first.index(f"run #{ids[-1]}") < first.index(f"run #{ids[-2]}")
    cursor = re.search(r"before=(\d+)", first)
    assert cursor
    rest = get(before=cursor.group(1))
    assert rest.count("run #") == 6
    assert "loading more" not in rest


def test_api_list_effect_runs_filter_and_paginate(client: WebHarness) -> None:
    """/api/.../effects/runs filters by trigger/schedule/effect/status and
    paginates with the `before` cursor."""
    ctx = client.ctx

    async def setup() -> list[int]:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        await ctx.pool.execute("DELETE FROM effect_runs WHERE schedule_name = 'api-pg'")
        return [
            await _insert_scheduled_run(
                ctx.pool,
                project_id,
                schedule_name="api-pg",
                effect="update",
                status="failed" if i == 0 else "succeeded",
            )
            for i in range(5)
        ]

    ids = client.run(setup())
    url = "/api/repos/github/acme/widget/effects/runs"
    base_params: dict[str, str | int] = {
        "trigger": "schedule",
        "schedule": "api-pg",
        "effect": "update",
    }

    first = client.run(client.http.get(url, params={**base_params, "limit": 3}))
    assert first.status_code == 200
    body = first.json()
    assert body["has_next"] is True
    assert [r["id"] for r in body["items"]] == [ids[4], ids[3], ids[2]]
    assert body["items"][0]["schedule_name"] == "api-pg"
    assert body["items"][0]["build_number"] is None

    second = client.run(
        client.http.get(
            url,
            params={**base_params, "limit": 3, "before": body["items"][-1]["id"]},
        )
    )
    assert second.status_code == 200
    body2 = second.json()
    assert body2["has_next"] is False
    assert [r["id"] for r in body2["items"]] == [ids[1], ids[0]]

    failed = client.run(
        client.http.get(url, params={**base_params, "status": "failed"})
    )
    assert failed.status_code == 200
    assert [r["id"] for r in failed.json()["items"]] == [ids[0]]

    bad_trigger = client.run(client.http.get(url, params={"trigger": "bogus"}))
    assert bad_trigger.status_code == 422


def test_scheduled_run_stream_replays_history(
    client: WebHarness, tmp_path: Path
) -> None:
    """The scheduled-run stream replays the running writer's history."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry

    async def run() -> str:
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        run_id = await _insert_scheduled_run(
            ctx.pool, project_id, effect="streamed", status="running"
        )
        writer = LogWriter(path=effect_run_log_path(tmp_path, run_id))
        await writer.write(b"scheduled early\n")
        registry.register_effect(run_id, writer)
        try:
            url = f"/repos/github/acme/widget/effects/runs/{run_id}/stream"
            task = asyncio.ensure_future(client.http.get(url))
            await asyncio.sleep(0.1)
            await writer.write(b"scheduled late\n")
            await writer.close()
            return (await task).text
        finally:
            registry.unregister_effect(run_id)

    stream = client.loop.run_until_complete(run())
    assert "scheduled early" in stream
    assert "scheduled late" in stream
    assert "event: done" in stream


def test_scheduled_run_notify_build_events(client: WebHarness) -> None:
    """Run INSERT (running) and terminal UPDATE both NOTIFY on
    build_events. An unchanged status does not."""

    async def run() -> list[dict]:
        ctx = client.ctx
        project_id = await ctx.pool.fetchval(
            "SELECT id FROM projects WHERE forge_repo_id = 'web-1'"
        )
        received: list[str] = []
        conn = await ctx.pool.acquire()
        listener = lambda *args: received.append(args[3])  # noqa: E731
        try:
            await conn.add_listener("build_events", listener)
            run_id = await ctx.pool.fetchval(
                "INSERT INTO effect_runs (project_id, kind, schedule_name, name)"
                " VALUES ($1, 'schedule', 'n', 'd') RETURNING id",
                project_id,
            )
            await ctx.pool.execute(
                "UPDATE effect_runs SET status = 'succeeded', "
                "finished_at = now() WHERE id = $1",
                run_id,
            )
            await asyncio.sleep(0.2)
        finally:
            await conn.remove_listener("build_events", listener)
            await ctx.pool.release(conn)
        return [json.loads(r) for r in received], run_id  # type: ignore[return-value]

    payloads, run_id = client.loop.run_until_complete(run())  # type: ignore[misc]
    assert [p["status"] for p in payloads] == ["running", "succeeded"]
    assert all(p["run_id"] == run_id for p in payloads)
    assert all("build_id" not in p for p in payloads)


# --- JSON log API ------------------------------------------------------


def seed_container(client: WebHarness, tmp_path: Path) -> None:
    async def run() -> None:
        ctx = client.ctx
        ctx.state_dir = tmp_path
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 2")
        log_file = attribute_log_path(tmp_path, build_id, "x86_64-linux.bad")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        # Production writes both the flat log and the container sidecar.
        log_file.write_bytes(
            zstandard.ZstdCompressor().compress(
                b"\x1b[31mCC main.o\x1b[0m\nerror: boom undeclared\n"
            )
        )
        w = LogContainerWriter()
        w.register("/nix/store/aaa-qtbase-5.0.drv", "qtbase-5.0")
        w.phase("/nix/store/aaa-qtbase-5.0.drv", "build")
        w.line("/nix/store/aaa-qtbase-5.0.drv", "\x1b[31mCC main.o\x1b[0m")
        w.line("/nix/store/aaa-qtbase-5.0.drv", "error: boom undeclared")
        w.status("/nix/store/aaa-qtbase-5.0.drv", "failed")
        w.register("/nix/store/bbb-zlib-1.3.drv", "zlib-1.3")
        w.status("/nix/store/bbb-zlib-1.3.drv", "built")
        container_path(log_file).write_bytes(w.finalize())

    client.loop.run_until_complete(run())


def test_api_log_toc_and_text(client: WebHarness, tmp_path: Path) -> None:
    seed_container(client, tmp_path)
    base = "/api/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad"

    toc = client.get(base).json()
    assert toc["attr"] == "x86_64-linux.bad"
    assert [d["name"] for d in toc["derivations"]] == ["qtbase-5.0", "zlib-1.3"]
    qt = toc["derivations"][0]
    assert qt["drv"] == "/nix/store/aaa-qtbase-5.0.drv"
    assert qt["status"] == "failed"
    assert qt["n"] == 2
    assert qt["ph"] == [["build", 0]]
    assert client.get(f"{base}nope").status_code == 404

    # Whole attribute, ANSI stripped by default.
    text = client.get(f"{base}/text").text
    assert "CC main.o" in text
    assert "\x1b" not in text
    # ?ansi=1 keeps SGR colors, ?tail keeps only the last lines.
    assert "\x1b[31m" in client.get(f"{base}/text?ansi=1").text
    assert client.get(f"{base}/text?tail=1").text == "error: boom undeclared\n"

    # One derivation by store path or name substring.
    by_path = client.get(f"{base}/text?drv=/nix/store/aaa-qtbase-5.0.drv").text
    assert "error: boom undeclared" in by_path
    assert "Running phase: build" in by_path
    assert client.get(f"{base}/text?drv=qtbase").text == by_path
    assert client.get(f"{base}/text?drv=nope").status_code == 404
    ambiguous = client.get(f"{base}/text?drv=b")  # matches both names
    assert ambiguous.status_code == 400
    assert "qtbase-5.0" in ambiguous.json()["detail"]


def test_api_log_toc_flat_log_fallback(client: WebHarness, tmp_path: Path) -> None:
    """Logs without per-derivation structure appear as one synthetic
    derivation; ?drv= is rejected."""
    seed_log(client, tmp_path)  # flat .zst, no container
    base = "/api/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad"
    toc = client.get(base).json()
    assert toc["derivations"] == [
        {
            "idx": 0,
            "drv": None,
            "name": "x86_64-linux.bad",
            "status": toc["status"],
            "n": 1,
            "ph": [],
            "t0": None,
            "t1": None,
        }
    ]
    assert client.get(f"{base}/text").text == "build exploded\n"
    assert client.get(f"{base}/text?drv=x").status_code == 404


def test_api_log_stream_json(client: WebHarness, tmp_path: Path) -> None:
    """The /api stream sends a TOC-shaped snapshot (no line history) and
    raw-text deltas; no HTML."""
    ctx = client.ctx
    ctx.state_dir = tmp_path
    registry = client.app.state.log_registry

    async def run() -> str:
        build_id = await ctx.pool.fetchval("SELECT id FROM builds WHERE number = 3")
        writer = LogWriter(path=tmp_path / "logs" / "live" / "x86_64-linux.ok.zst")
        cap = StructuredCapture(clock=lambda: 1.0)
        writer.capture = cap
        cap.start_build(1, "/nix/store/aaa-qtbase-5.0.drv")
        cap.log_line(1, "CC main.o")  # history: must not appear in the stream
        registry.register(build_id, "x86_64-linux.ok", writer)
        try:
            url = "/api/repos/github/acme/widget/builds/3/logs/x86_64-linux.ok/stream"
            task = asyncio.ensure_future(client.http.get(url))
            await asyncio.sleep(0.1)
            cap.phase(1, "build")
            cap.log_line(1, "\x1b[31mCC failed\x1b[0m")
            cap.set_status("/nix/store/aaa-qtbase-5.0.drv", "failed")
            cap.close()
            return (await task).text
        finally:
            registry.unregister(build_id, "x86_64-linux.ok")

    stream = client.loop.run_until_complete(run())
    assert "event: state" in stream
    assert '"drv":"/nix/store/aaa-qtbase-5.0.drv"' in stream
    assert '"n":1' in stream  # snapshot carries counts...
    assert "CC main.o" not in stream  # ...but no line history
    assert "<span" not in stream  # no HTML anywhere
    assert "event: phase" in stream
    assert "event: line" in stream
    assert '"text":"\\u001b[31mCC failed\\u001b[0m"' in stream  # raw ANSI text
    assert "event: drv-done" in stream
    assert '"status":"failed"' in stream
    assert "event: done" in stream

    # Finished/absent capture: just done, the client uses TOC + text.
    finished = client.get(
        "/api/repos/github/acme/widget/builds/2/logs/x86_64-linux.bad/stream"
    ).text
    assert finished == "event: done\ndata: {}\n\n"


def test_build_eval_stats_surface(client: WebHarness) -> None:
    async def seed() -> None:
        pool = client.ctx.pool
        await pool.execute(
            "UPDATE builds SET eval_duration_ms = 38400 WHERE number = 2"
        )
        await pool.execute(
            "UPDATE build_attributes a SET eval_wall_ms = 412,"
            " eval_alloc_bytes = 50331648 FROM builds b"
            " WHERE a.build_id = b.id AND b.number = 2"
            " AND a.attr = 'x86_64-linux.evalfail'"
        )

    client.loop.run_until_complete(seed())
    base = "/repos/github/acme/widget"
    text = client.get(f"{base}/builds/2").text
    assert ">eval 38s</a>" in text
    assert 'title="eval 412 ms · 48.0 MiB allocated"' in text
    assert f'href="{base}/builds/2/eval"' in text
    assert "/eval" not in client.get(f"{base}/builds/1").text
    stats = client.get(f"{base}/builds/2/eval?sort=alloc").text
    assert "x86_64-linux.evalfail" in stats
    assert "48.0 MiB" in stats
    assert client.get(f"{base}/builds/2/eval?sort=bogus").status_code == 404
    log_page = client.get(f"{base}/builds/2/logs/x86_64-linux.evalfail").text
    assert "eval 412 ms · 48.0 MiB allocated" in log_page
    history = client.get(f"{base}/attrs/x86_64-linux.evalfail").text
    assert "412 ms" in history
    detail = client.get(f"/api{base}/builds/2").json()
    assert detail["build"]["eval_duration_ms"] == 38400
    row = next(a for a in detail["attributes"] if a["attr"] == "x86_64-linux.evalfail")
    assert (row["eval_wall_ms"], row["eval_alloc_bytes"]) == (412, 50331648)
