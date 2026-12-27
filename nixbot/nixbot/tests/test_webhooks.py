"""Webhook ingestion tests: signatures, dedupe, parsing, fail-fast."""

# ruff: noqa: PLR2004 (literal values in test assertions are fine)

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import urllib.parse
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import FastAPI

from nixbot import webhooks
from nixbot.config import BranchConfig, BranchConfigDict
from nixbot.gitrepo import RepoManager
from nixbot.webhooks import (
    ChangeRequest,
    CheckRerequested,
    DeliveryDeduper,
    PrApproved,
    PrClosed,
    PrComment,
    PrLabeled,
    WebhookEvent,
    create_webhook_router,
    is_merge_queue_branch,
    parse_gitea_event,
    parse_github_event,
    parse_gitlab_event,
    should_build_branch,
    verify_gitea_signature,
    verify_github_signature,
)

from .support import git, init_upstream

if TYPE_CHECKING:
    from pathlib import Path

SECRET = "hook-secret"


def sign_github(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def sign_gitea(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


# --- pure helpers -----------------------------------------------------------


def test_merge_queue_branches() -> None:
    assert is_merge_queue_branch("gh-readonly-queue/main/pr-5")
    assert is_merge_queue_branch("gitea-mq/main")
    assert is_merge_queue_branch("staging")
    assert is_merge_queue_branch("trying")
    assert not is_merge_queue_branch("feature/foo")


def test_should_build_branch() -> None:
    branches = BranchConfigDict(
        {
            "rel": BranchConfig(
                match_glob="release-*", register_gcroots=False, update_outputs=False
            )
        }
    )
    assert should_build_branch(branches, "main", "main")
    assert should_build_branch(branches, "main", "release-1.0")
    assert should_build_branch(branches, "main", "gh-readonly-queue/main/pr-9")
    assert not should_build_branch(branches, "main", "random-feature")


def test_deduper() -> None:
    deduper = DeliveryDeduper(capacity=2)
    assert not deduper.is_duplicate("a")
    deduper.record("a")
    assert deduper.is_duplicate("a")
    deduper.record("b")
    deduper.record("c")  # evicts "a"
    assert not deduper.is_duplicate("a")
    assert deduper.is_duplicate("b")
    deduper.record("")  # missing GUID never dedupes
    assert not deduper.is_duplicate("")
    deduper.forget("b")
    assert not deduper.is_duplicate("b")
    deduper.forget("missing")  # no-op


def test_signature_validation() -> None:
    body = b'{"x": 1}'
    assert verify_github_signature(SECRET, body, sign_github(body))
    assert not verify_github_signature(SECRET, body, "sha256=deadbeef")
    assert not verify_github_signature(SECRET, body, "")


def test_signature_validation_non_ascii() -> None:
    """Non-ASCII signature headers must be rejected, not raise
    (hmac.compare_digest with str args is ASCII-only)."""
    body = b'{"x": 1}'
    assert not verify_github_signature(SECRET, body, "sha256=d\u00e9adbeef")
    assert not verify_gitea_signature(SECRET, body, "d\u00e9adbeef")
    # The GitLab handler compares the plain token through the same helper.
    assert not webhooks._constant_time_eq("s\u00e9cret", SECRET)  # noqa: SLF001


# --- parsing ------------------------------------------------------------------


def test_parse_github_push() -> None:
    event = parse_github_event(
        "push",
        {
            "ref": "refs/heads/main",
            "after": "abc123",
            "repository": {"id": 99},
            "head_commit": {"message": "fix things"},
        },
    )
    assert event == ChangeRequest(
        forge="github",
        forge_repo_id="99",
        branch="main",
        commit_sha="abc123",
        commit_message="fix things",
    )


def test_parse_github_branch_deletion_ignored() -> None:
    assert (
        parse_github_event(
            "push",
            {
                "ref": "refs/heads/gone",
                "after": "0" * 40,
                "deleted": True,
                "repository": {"id": 1},
            },
        )
        is None
    )


def test_parse_tag_pushes() -> None:
    """A tag push names the tag in `tag` and `branch`, so its build gets
    its own canceller context. The sha may be an annotated tag object:
    the service peels it."""
    expected = ChangeRequest(
        forge="github",
        forge_repo_id="99",
        branch="v1.0",
        commit_sha="tagobj",
        commit_message="release",
        tag="v1.0",
    )
    github = {
        "ref": "refs/tags/v1.0",
        "after": "tagobj",
        "repository": {"id": 99},
        "head_commit": {"message": "release"},
    }
    assert parse_github_event("push", github) == expected
    assert parse_gitea_event("push", github) == replace(expected, forge="gitea")
    gitlab = {
        "ref": "refs/tags/v1.0",
        "after": "tagobj",
        "project": {"id": 99},
        "commits": [{"id": "tagobj", "message": "release"}],
    }
    assert parse_gitlab_event("Tag Push Hook", gitlab) == replace(
        expected, forge="gitlab"
    )


def test_parse_tag_deletion_ignored() -> None:
    deleted = {
        "ref": "refs/tags/v1.0",
        "after": "0" * 40,
        "deleted": True,
        "repository": {"id": 1},
        "project": {"id": 1},
    }
    assert parse_github_event("push", deleted) is None
    assert parse_gitea_event("push", deleted) is None
    assert parse_gitlab_event("Tag Push Hook", deleted) is None


def test_parse_github_pr() -> None:
    payload: dict[str, Any] = {
        "action": "synchronize",
        "repository": {"id": 7},
        "sender": {"login": "bob"},
        "pull_request": {
            "number": 12,
            "title": "Add feature",
            "user": {"login": "alice"},
            "author_association": "FIRST_TIME_CONTRIBUTOR",
            "head": {"sha": "headsha"},
            "base": {"ref": "main", "sha": "basesha"},
        },
    }
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.pr_number == 12
    assert event.pr_author == "github:alice"
    assert event.author_association == "FIRST_TIME_CONTRIBUTOR"
    # The pusher, not the PR author, caused this event.
    assert event.actor == "github:bob"
    assert event.base_sha == "refs/heads/main"
    assert event.commit_sha == "headsha"
    # PR title must not feed the [skip ci] check.
    assert event.commit_message == ""

    payload["action"] = "closed"
    closed = parse_github_event("pull_request", payload)
    assert closed == PrClosed(
        forge="github", forge_repo_id="7", pr_number=12, actor="github:bob"
    )

    payload["pull_request"]["merged"] = True
    merged = parse_github_event("pull_request", payload)
    assert isinstance(merged, PrClosed)
    assert merged.merged

    payload["action"] = "labeled"
    assert parse_github_event("pull_request", payload) is None


def test_parse_github_check_rerequested() -> None:
    run = {"head_sha": "abc", "name": "nixbot/nix-build", "external_id": "42"}
    event = parse_github_event(
        "check_run",
        {"action": "rerequested", "repository": {"id": 7}, "check_run": run},
    )
    assert event == CheckRerequested(
        forge="github",
        forge_repo_id="7",
        head_sha="abc",
        build_id=42,
        name="nixbot/nix-build",
    )
    # Our own created/completed echoes are ignored.
    assert (
        parse_github_event(
            "check_run",
            {"action": "completed", "repository": {"id": 7}, "check_run": run},
        )
        is None
    )
    # Runs from other apps carry no integer external_id.
    run2 = {"head_sha": "abc", "name": "other/ci", "external_id": ""}
    event = parse_github_event(
        "check_run",
        {"action": "rerequested", "repository": {"id": 7}, "check_run": run2},
    )
    assert isinstance(event, CheckRerequested)
    assert event.build_id is None


def test_parse_github_check_suite_rerequested() -> None:
    suite = {"head_sha": "abc"}
    event = parse_github_event(
        "check_suite",
        {"action": "rerequested", "repository": {"id": 7}, "check_suite": suite},
    )
    assert event == CheckRerequested(
        forge="github",
        forge_repo_id="7",
        head_sha="abc",
    )
    # "requested" fires on every push and would double-trigger.
    assert (
        parse_github_event(
            "check_suite",
            {"action": "requested", "repository": {"id": 7}, "check_suite": suite},
        )
        is None
    )


def test_parse_github_pr_from_app_in_base_repo_is_trusted() -> None:
    """Recorded shape of Mic92/dotfiles#5907: GitHub reports NONE for
    app-created PRs even though the head branch lives in the base repo,
    which already required push access. Fork PRs keep their association
    (nix-community/disko#1297)."""
    payload: dict[str, Any] = {
        "action": "opened",
        "repository": {"id": 23974149, "full_name": "Mic92/dotfiles"},
        "sender": {"login": "buildbot-mic92[bot]", "type": "Bot"},
        "pull_request": {
            "number": 5907,
            "state": "open",
            "user": {"login": "buildbot-mic92[bot]", "type": "Bot"},
            "author_association": "NONE",
            "head": {
                "ref": "update-flake",
                "sha": "1111111111111111111111111111111111111111",
                "repo": {"id": 23974149, "full_name": "Mic92/dotfiles"},
            },
            "base": {
                "ref": "main",
                "sha": "2222222222222222222222222222222222222222",
                "repo": {"id": 23974149, "full_name": "Mic92/dotfiles"},
            },
        },
    }
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.head_in_base_repo is True
    assert event.head_ref == "update-flake"

    payload["pull_request"]["author_association"] = "FIRST_TIME_CONTRIBUTOR"
    payload["pull_request"]["user"] = {"login": "T2an", "type": "User"}
    payload["pull_request"]["head"]["repo"] = {"id": 999, "full_name": "T2an/disko"}
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.head_in_base_repo is False
    # Deleted fork: head.repo is null.
    payload["pull_request"]["head"]["repo"] = None
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.head_in_base_repo is False


def test_parse_github_check_run_approve_action() -> None:
    payload: dict[str, Any] = {
        "action": "requested_action",
        "repository": {"id": 7},
        "sender": {"login": "maint"},
        "requested_action": {"identifier": "approve"},
        "check_run": {"head_sha": "abc", "external_id": "approve-pr-12"},
    }
    assert parse_github_event("check_run", payload) == PrApproved(
        forge="github", forge_repo_id="7", pr_number=12, actor="github:maint"
    )
    # Buttons on our regular runs (external_id = build id) are not approvals.
    payload["check_run"]["external_id"] = "42"
    assert parse_github_event("check_run", payload) is None
    payload["check_run"]["external_id"] = "approve-pr-12"
    payload["requested_action"]["identifier"] = "other"
    assert parse_github_event("check_run", payload) is None


def test_parse_github_pr_retarget() -> None:
    """Base-branch retarget (action edited with changes.base) must
    rebuild; CI status would otherwise stay green against the old
    base."""
    payload: dict[str, Any] = {
        "action": "edited",
        "repository": {"id": 7},
        "changes": {"base": {"ref": {"from": "main"}, "sha": {"from": "oldbase"}}},
        "pull_request": {
            "number": 12,
            "user": {"login": "alice"},
            "head": {"sha": "headsha"},
            "base": {"ref": "release", "sha": "newbase"},
        },
    }
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.branch == "release"
    assert event.base_sha == "refs/heads/release"

    # Title/body edits carry no changes.base and must stay ignored.
    payload["changes"] = {"title": {"from": "WIP: old title"}}
    assert parse_github_event("pull_request", payload) is None


def test_parse_github_pr_draft() -> None:
    payload: dict[str, Any] = {
        "action": "opened",
        "repository": {"id": 7},
        "pull_request": {
            "number": 12,
            "draft": True,
            "user": {"login": "alice"},
            "head": {"sha": "headsha"},
            "base": {"ref": "main", "sha": "b"},
        },
    }
    event = parse_github_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.draft

    payload["action"] = "ready_for_review"
    payload["pull_request"]["draft"] = False
    ready = parse_github_event("pull_request", payload)
    assert ready == dataclasses.replace(event, draft=False)

    payload["action"] = "converted_to_draft"
    assert parse_github_event("pull_request", payload) is None


def test_parse_gitea_pr_left_draft() -> None:
    payload: dict[str, Any] = {
        "action": "edited",
        "repository": {"id": 3},
        "changes": {"title": {"from": "[wip] t"}},
        "pull_request": {
            "number": 4,
            "draft": False,
            "user": {"login": "bob"},
            "head": {"sha": "h"},
            "base": {"ref": "main", "sha": "b"},
        },
    }
    event = parse_gitea_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert not event.draft

    # Renamed, but still a draft.
    payload["pull_request"]["draft"] = True
    assert parse_gitea_event("pull_request", payload) is None


def test_parse_gitea_pr_retarget() -> None:
    # Gitea reports the old base branch as changes.ref, not changes.base
    # (PullRequestChangeTargetBranch in services/webhook/notifier.go).
    payload: dict[str, Any] = {
        "action": "edited",
        "repository": {"id": 3},
        "changes": {"ref": {"from": "main"}},
        "pull_request": {
            "number": 4,
            "user": {"login": "bob"},
            "head": {"sha": "h"},
            "base": {"ref": "release", "sha": "b"},
        },
    }
    event = parse_gitea_event("pull_request", payload)
    assert isinstance(event, ChangeRequest)
    assert event.branch == "release"

    payload["changes"] = {"title": {"from": "t"}}
    assert parse_gitea_event("pull_request", payload) is None


def test_parse_gitea_events() -> None:
    push = parse_gitea_event(
        "push",
        {
            "ref": "refs/heads/dev",
            "after": "ff00",
            "repository": {"id": 3},
            "head_commit": {"id": "ff00", "message": "head msg"},
            "commits": [
                {"id": "aa11", "message": "[skip ci] oldest"},
                {"id": "ff00", "message": "head msg"},
            ],
        },
    )
    assert isinstance(push, ChangeRequest)
    assert push.forge == "gitea"
    assert push.branch == "dev"
    # [skip ci] is decided on the pushed head, not commits[0].
    assert push.commit_message == "head msg"

    # Older Gitea without head_commit: fall back to the commit
    # matching `after`.
    push_no_head = parse_gitea_event(
        "push",
        {
            "ref": "refs/heads/dev",
            "after": "ff00",
            "repository": {"id": 3},
            "commits": [
                {"id": "aa11", "message": "oldest"},
                {"id": "ff00", "message": "newest"},
            ],
        },
    )
    assert isinstance(push_no_head, ChangeRequest)
    assert push_no_head.commit_message == "newest"

    pr = parse_gitea_event(
        "pull_request",
        {
            "action": "synchronized",
            "repository": {"id": 3},
            "pull_request": {
                "number": 4,
                "title": "t",
                "user": {"login": "bob"},
                "head": {"sha": "h"},
                "base": {"ref": "main", "sha": "b"},
            },
        },
    )
    assert isinstance(pr, ChangeRequest)
    assert pr.pr_author == "gitea:bob"
    # PR title must not feed the [skip ci] check.
    assert pr.commit_message == ""

    # Gitea delivers PR head updates with X-Gitea-Event pull_request_sync.
    sync = parse_gitea_event(
        "pull_request_sync",
        {
            "action": "synchronized",
            "repository": {"id": 3},
            "pull_request": {
                "number": 4,
                "user": {"login": "bob"},
                "head": {"sha": "h2"},
                "base": {"ref": "main", "sha": "b"},
            },
        },
    )
    assert isinstance(sync, ChangeRequest)
    assert sync.commit_sha == "h2"

    closed_pr: dict[str, Any] = {"number": 4, "merged": False}
    closed_payload = {
        "action": "closed",
        "repository": {"id": 3},
        "pull_request": closed_pr,
    }
    assert parse_gitea_event("pull_request", closed_payload) == PrClosed(
        forge="gitea", forge_repo_id="3", pr_number=4
    )
    closed_pr["merged"] = True
    assert parse_gitea_event("pull_request", closed_payload) == PrClosed(
        forge="gitea", forge_repo_id="3", pr_number=4, merged=True
    )


# --- HTTP endpoint behavior ------------------------------------------------------


@dataclass
class FakeSink:
    events: list[WebhookEvent] = field(default_factory=list)
    fail: bool = False

    async def submit(self, event: WebhookEvent) -> None:
        if self.fail:
            msg = "db down"
            raise ConnectionError(msg)
        self.events.append(event)


class FakeSecrets:
    def __init__(self, secrets: dict[str, str], *, fail: bool = False) -> None:
        self.secrets = secrets
        self.fail = fail

    async def secret_for_repo(self, forge_repo_id: str) -> str | None:
        if self.fail:
            msg = "db down"
            raise ConnectionError(msg)
        return self.secrets.get(forge_repo_id)


def make_client(
    sink: FakeSink, gitea_secrets: FakeSecrets | None = None
) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(
        create_webhook_router(
            sink,
            SECRET,
            gitea_secrets or FakeSecrets({"3": SECRET}),
            gitlab_secrets=FakeSecrets({"8": SECRET}),
        )
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


PUSH_PAYLOAD = {
    "ref": "refs/heads/main",
    "after": "abc",
    "repository": {"id": 99},
    "head_commit": {"message": "m"},
}


@pytest.mark.parametrize("path", ["/webhooks/github", "/change_hook/github"])
async def test_github_endpoint_accepts_signed(path: str) -> None:
    sink = FakeSink()
    body = json.dumps(PUSH_PAYLOAD).encode()
    async with make_client(sink) as client:
        response = await client.post(
            path,
            content=body,
            headers={
                "X-Hub-Signature-256": sign_github(body),
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": f"guid-{path}",
            },
        )
    assert response.status_code == 202
    assert len(sink.events) == 1


async def test_github_endpoint_rejects_bad_signature() -> None:
    sink = FakeSink()
    body = json.dumps(PUSH_PAYLOAD).encode()
    async with make_client(sink) as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-Hub-Signature-256": "sha256=bad",
                "X-GitHub-Event": "push",
            },
        )
    assert response.status_code == 403
    assert sink.events == []


async def test_redelivery_after_failed_submit() -> None:
    """A 500 must not record the GUID: redeliveries reuse it."""

    sink = FakeSink(fail=True)
    body = json.dumps(PUSH_PAYLOAD).encode()
    headers = {
        "X-Hub-Signature-256": sign_github(body),
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "guid-redelivery",
    }
    async with make_client(sink) as client:
        failed = await client.post("/webhooks/github", content=body, headers=headers)
        assert failed.status_code == 500
        sink.fail = False
        redelivered = await client.post(
            "/webhooks/github", content=body, headers=headers
        )
    assert redelivered.status_code == 202
    assert len(sink.events) == 1


async def test_concurrent_duplicate_delivery() -> None:
    """The GUID is recorded before the submit, so a concurrent
    duplicate must not also reach the sink."""

    @dataclass
    class SlowSink(FakeSink):
        async def submit(self, event: WebhookEvent) -> None:
            await asyncio.sleep(0.05)
            await super().submit(event)

    sink = SlowSink()
    body = json.dumps(PUSH_PAYLOAD).encode()
    headers = {
        "X-Hub-Signature-256": sign_github(body),
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "guid-concurrent",
    }
    async with make_client(sink) as client:
        first, second = await asyncio.gather(
            client.post("/webhooks/github", content=body, headers=headers),
            client.post("/webhooks/github", content=body, headers=headers),
        )
    assert {first.status_code, second.status_code} == {202}
    assert len(sink.events) == 1


async def test_malformed_payloads_return_400() -> None:
    sink = FakeSink()
    body = b"not json"
    async with make_client(sink) as client:
        github = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-Hub-Signature-256": sign_github(body),
                "X-GitHub-Event": "push",
            },
        )
        gitea = await client.post(
            "/webhooks/gitea",
            content=body,
            headers={
                "X-Gitea-Signature": sign_gitea(body),
                "X-Gitea-Event": "push",
            },
        )
    assert github.status_code == 400
    assert gitea.status_code == 400
    assert sink.events == []


async def test_oversized_payload_rejected() -> None:
    """Bodies over the cap are rejected with 413 before any signature
    or parsing work."""

    sink = FakeSink()
    body = b"x" * (webhooks.MAX_BODY_SIZE + 1)
    async with make_client(sink) as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-Hub-Signature-256": sign_github(body),
                "X-GitHub-Event": "push",
            },
        )
    assert response.status_code == 413
    assert sink.events == []


async def test_github_form_encoded_payload() -> None:
    sink = FakeSink()
    body = urllib.parse.urlencode({"payload": json.dumps(PUSH_PAYLOAD)}).encode()
    async with make_client(sink) as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Hub-Signature-256": sign_github(body),
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "guid-form",
            },
        )
    assert response.status_code == 202
    assert len(sink.events) == 1


async def test_db_outage_returns_500() -> None:
    sink = FakeSink(fail=True)
    body = json.dumps(PUSH_PAYLOAD).encode()
    async with make_client(sink) as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-Hub-Signature-256": sign_github(body),
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "guid-outage",
            },
        )
    assert response.status_code == 500


async def test_gitea_endpoint_per_repo_secret() -> None:
    sink = FakeSink()
    payload = {
        "ref": "refs/heads/main",
        "after": "ff",
        "repository": {"id": 3},
        "commits": [{"message": "m"}],
    }
    body = json.dumps(payload).encode()
    async with make_client(sink) as client:
        ok = await client.post(
            "/webhooks/gitea",
            content=body,
            headers={
                "X-Gitea-Signature": sign_gitea(body),
                "X-Gitea-Event": "push",
                "X-Gitea-Delivery": "g1",
            },
        )
        bad = await client.post(
            "/webhooks/gitea",
            content=body,
            headers={
                "X-Gitea-Signature": "wrong",
                "X-Gitea-Event": "push",
            },
        )
        # Legacy alias is gone: old buildbot hooks carried secrets
        # that could never match the per-repo secrets anyway.
        legacy = await client.post(
            "/change_hook/gitea",
            content=body,
            headers={
                "X-Gitea-Signature": sign_gitea(body),
                "X-Gitea-Event": "push",
            },
        )
        # Unknown repo: no secret configured -> rejected.
        unknown_body = json.dumps({**payload, "repository": {"id": 777}}).encode()
        unknown = await client.post(
            "/webhooks/gitea",
            content=unknown_body,
            headers={
                "X-Gitea-Signature": sign_gitea(unknown_body),
                "X-Gitea-Event": "push",
            },
        )
    assert ok.status_code == 202
    assert bad.status_code == 403
    assert legacy.status_code == 404
    assert unknown.status_code == 403
    assert len(sink.events) == 1


GITLAB_PUSH = {
    "ref": "refs/heads/main",
    "after": "abc",
    "project": {"id": 8},
    "commits": [{"id": "old", "message": "x"}, {"id": "abc", "message": "feat"}],
}

GITLAB_MR: dict[str, Any] = {
    "project": {"id": 8},
    "user": {"username": "bob"},
    "object_attributes": {
        "iid": 4,
        "action": "update",
        "oldrev": "old",
        "target_branch": "main",
        "last_commit": {"id": "def"},
    },
}


def test_parse_gitlab_events() -> None:
    push = parse_gitlab_event("Push Hook", GITLAB_PUSH)
    assert push == ChangeRequest(
        forge="gitlab",
        forge_repo_id="8",
        branch="main",
        commit_sha="abc",
        commit_message="feat",
    )
    deleted = parse_gitlab_event("Push Hook", {**GITLAB_PUSH, "after": "0" * 40})
    assert deleted is None

    mr = parse_gitlab_event("Merge Request Hook", GITLAB_MR)
    assert mr == ChangeRequest(
        forge="gitlab",
        forge_repo_id="8",
        branch="main",
        commit_sha="def",
        pr_number=4,
        pr_author="gitlab:bob",
        # No base sha in the payload: merge against the target branch.
        base_sha="refs/heads/main",
        actor="gitlab:bob",
    )
    # A reopen by a maintainer must not hand them the author's
    # build-control rights.
    reopened = parse_gitlab_event(
        "Merge Request Hook",
        {
            **GITLAB_MR,
            "user": {"username": "mallory"},
            "object_attributes": {
                **GITLAB_MR["object_attributes"],
                "action": "reopen",
            },
        },
    )
    assert isinstance(reopened, ChangeRequest)
    assert reopened.pr_author is None
    assert reopened.actor == "gitlab:mallory"

    opened = parse_gitlab_event(
        "Merge Request Hook",
        {
            **GITLAB_MR,
            "object_attributes": {
                **GITLAB_MR["object_attributes"],
                "action": "open",
            },
        },
    )
    assert isinstance(opened, ChangeRequest)
    assert opened.pr_author == "gitlab:bob"

    # Update without oldrev: metadata-only edit, nothing to build.
    metadata_update = parse_gitlab_event(
        "Merge Request Hook",
        {
            **GITLAB_MR,
            "object_attributes": {
                k: v for k, v in GITLAB_MR["object_attributes"].items() if k != "oldrev"
            },
        },
    )
    assert metadata_update is None

    # A maintainer marks it ready: builds, without the author's rights.
    ready = parse_gitlab_event(
        "Merge Request Hook",
        {
            **GITLAB_MR,
            "user": {"username": "mallory"},
            "changes": {"draft": {"previous": True, "current": False}},
            "object_attributes": {
                k: v for k, v in GITLAB_MR["object_attributes"].items() if k != "oldrev"
            },
        },
    )
    assert isinstance(ready, ChangeRequest)
    assert ready.pr_author is None

    closed = parse_gitlab_event(
        "Merge Request Hook",
        {**GITLAB_MR, "object_attributes": {"iid": 4, "action": "close"}},
    )
    assert closed == PrClosed(
        forge="gitlab", forge_repo_id="8", pr_number=4, actor="gitlab:bob"
    )


async def test_gitlab_endpoint_token_validation() -> None:
    sink = FakeSink()
    async with make_client(sink) as client:
        headers = {
            "X-Gitlab-Event": "Push Hook",
            "X-Gitlab-Event-UUID": "u1",
            "Content-Type": "application/json",
        }
        body = json.dumps(GITLAB_PUSH).encode()
        bad = await client.post(
            "/webhooks/gitlab",
            content=body,
            headers={**headers, "X-Gitlab-Token": "wrong"},
        )
        assert bad.status_code == 403
        ok = await client.post(
            "/webhooks/gitlab",
            content=body,
            headers={**headers, "X-Gitlab-Token": SECRET},
        )
        assert ok.status_code == 202
        dup = await client.post(
            "/webhooks/gitlab",
            content=body,
            headers={**headers, "X-Gitlab-Token": SECRET},
        )
        assert dup.status_code == 202
        assert dup.text == "duplicate delivery"
    assert len(sink.events) == 1
    assert sink.events[0].forge == "gitlab"


async def test_pr_merges_into_current_base_tip(tmp_path: Path) -> None:
    """A PR opened before the base branch advanced must still be tested
    against the current base tip, not the payload's frozen base.sha
    (GitHub never updates base.sha as the base branch moves)."""
    upstream = init_upstream(tmp_path / "upstream", {"file.txt": "v1\n"})
    git(upstream, "checkout", "-b", "feature")
    (upstream / "feature.txt").write_text("feature\n")
    git(upstream, "add", "feature.txt")
    git(upstream, "commit", "-m", "feature")
    head_sha = git(upstream, "rev-parse", "HEAD")
    git(upstream, "checkout", "main")
    base_sha_at_pr_creation = git(upstream, "rev-parse", "HEAD")
    # Base branch advances after the PR was opened.
    (upstream / "after.txt").write_text("after\n")
    git(upstream, "add", "after.txt")
    git(upstream, "commit", "-m", "post-PR base commit")

    event = parse_github_event(
        "pull_request",
        {
            "action": "opened",
            "repository": {"id": 1},
            "pull_request": {
                "number": 5,
                "user": {"login": "alice"},
                "head": {"sha": head_sha},
                "base": {"ref": "main", "sha": base_sha_at_pr_creation},
            },
        },
    )
    assert isinstance(event, ChangeRequest)

    manager = RepoManager(tmp_path / "state")
    await manager.fetch(
        "github/acme/widget", str(upstream), ["+refs/heads/*:refs/heads/*"]
    )
    wt = await manager.checkout_for_build(
        "github/acme/widget",
        "build-1",
        base_commit=event.base_sha or event.commit_sha,
        head_commit=event.commit_sha,
    )
    try:
        assert (wt.path / "feature.txt").exists()
        assert (wt.path / "after.txt").exists()
    finally:
        await manager.remove_worktree(wt)


def _gh_comment(body: str, **over: Any) -> dict[str, Any]:
    return {
        "action": "created",
        "repository": {"id": 7},
        "sender": {"login": "alice"},
        "issue": {"number": 12, "state": "open", "pull_request": {"url": "x"}},
        "comment": {"body": body, "user": {"login": "alice", "type": "User"}},
        **over,
    }


def test_parse_github_issue_comment() -> None:
    assert parse_github_event("issue_comment", _gh_comment("/deploy staging  now")) == (
        PrComment(
            forge="github",
            forge_repo_id="7",
            pr_number=12,
            actor="github:alice",
            command="deploy",
            args="staging  now",
        )
    )
    # Only the first line is the command.
    ev = parse_github_event("issue_comment", _gh_comment("/plan\nplease"))
    assert isinstance(ev, PrComment)
    assert (ev.command, ev.args) == ("plan", "")
    ignored = [
        _gh_comment("looks good"),
        _gh_comment(" /plan later in text"[1:] + "\n", action="edited"),
        _gh_comment("/plan", issue={"number": 3, "state": "open"}),  # plain issue
        _gh_comment(
            "/plan", issue={"number": 12, "state": "closed", "pull_request": {}}
        ),
        _gh_comment("/plan", comment={"body": "/plan", "user": {"type": "Bot"}}),
        _gh_comment("/Plan"),
    ]
    assert [parse_github_event("issue_comment", p) for p in ignored] == [None] * 6


def test_parse_gitea_pr_comment() -> None:
    payload = {**_gh_comment("/plan"), "is_pull": True}
    del payload["issue"]["pull_request"]
    ev = parse_gitea_event("issue_comment", payload)
    assert ev == PrComment(
        forge="gitea",
        forge_repo_id="7",
        pr_number=12,
        actor="gitea:alice",
        command="plan",
        args="",
    )
    assert parse_gitea_event("issue_comment", {**payload, "is_pull": False}) is None


def test_parse_gitlab_note() -> None:
    payload: dict[str, Any] = {
        "project": {"id": 8},
        "user": {"username": "alice"},
        "object_attributes": {
            "noteable_type": "MergeRequest",
            "note": "/apply",
            "action": "create",
        },
        "merge_request": {"iid": 4, "state": "opened"},
    }
    assert parse_gitlab_event("Note Hook", payload) == PrComment(
        forge="gitlab",
        forge_repo_id="8",
        pr_number=4,
        actor="gitlab:alice",
        command="apply",
        args="",
    )
    payload["object_attributes"]["noteable_type"] = "Issue"
    assert parse_gitlab_event("Note Hook", payload) is None

    merged = parse_gitlab_event(
        "Merge Request Hook",
        {
            **GITLAB_MR,
            "object_attributes": {**GITLAB_MR["object_attributes"], "action": "merge"},
        },
    )
    assert merged == PrClosed(
        forge="gitlab", forge_repo_id="8", pr_number=4, merged=True, actor="gitlab:bob"
    )


def test_label_events() -> None:
    pr = {"number": 3, "state": "open", "head": {"sha": "a"}, "base": {"ref": "m"}}
    gh = parse_github_event(
        "pull_request",
        {
            "action": "labeled",
            "repository": {"id": 1},
            "pull_request": pr,
            "sender": {"login": "al"},
        },
    )
    assert gh == PrLabeled(
        forge="github", forge_repo_id="1", pr_number=3, actor="github:al"
    )
    closed = parse_github_event(
        "pull_request",
        {
            "action": "labeled",
            "repository": {"id": 1},
            "pull_request": {**pr, "state": "closed"},
        },
    )
    assert closed is None
    gitea = parse_gitea_event(
        "pull_request_label",
        {
            "action": "label_updated",
            "repository": {"id": 1},
            "pull_request": pr,
            "sender": {"login": "al"},
        },
    )
    assert isinstance(gitea, PrLabeled)
    gl = parse_gitlab_event(
        "Merge Request Hook",
        {
            "project": {"id": 1},
            "user": {"username": "al"},
            "object_attributes": {"iid": 3, "action": "update", "state": "opened"},
            "changes": {"labels": {"previous": [], "current": [{"title": "x"}]}},
        },
    )
    assert gl == PrLabeled(
        forge="gitlab", forge_repo_id="1", pr_number=3, actor="gitlab:al"
    )
