"""Webhook ingestion.

Endpoints `/webhooks/{github,gitea,gitlab}` plus the legacy buildbot
alias `/change_hook/github` (identical validation. The GitHub App
webhook secret is deployment-wide, so legacy hooks still verify).
GitHub
payloads are verified against the App-level webhook secret
(X-Hub-Signature-256); Gitea and GitLab payloads against the
per-repository secret stored in the database (HMAC X-Gitea-Signature
vs. plain-token X-Gitlab-Token - GitLab does not sign). Deliveries are
deduplicated by delivery GUID. A database outage makes handlers fail
fast with 500 so the GitHub App redelivers (Gitea and GitLab are
backstopped by startup reconciliation).

All pull requests are evaluated. They build unless they are a draft or
wait for approval (see nixbot.approval). Merge-queue branches always
build.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request, Response

if TYPE_CHECKING:
    from .config import BranchConfigDict

logger = logging.getLogger(__name__)

# Unauthenticated endpoints must not buffer unbounded request bodies;
# GitHub itself caps webhook payloads at 25 MB.
MAX_BODY_SIZE = 25 * 1024 * 1024

MERGE_QUEUE_PATTERNS = ("gh-readonly-queue/*", "gitea-mq/*", "staging", "trying")


def is_merge_queue_branch(branch: str) -> bool:
    return any(fnmatch(branch, pattern) for pattern in MERGE_QUEUE_PATTERNS)


def should_build_branch(
    branches: BranchConfigDict, default_branch: str, branch: str
) -> bool:
    """Default branch, configured extra branches, and merge-queue
    branches build. Everything else is ignored (PRs always build and
    are decided separately)."""
    return is_merge_queue_branch(branch) or branches.do_run(default_branch, branch)


# --- signature validation -------------------------------------------------------


def _constant_time_eq(a: str, b: str) -> bool:
    """hmac.compare_digest with str args raises TypeError on non-ASCII
    input. Forge headers are attacker-controlled, so compare bytes."""
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode())


def verify_github_signature(secret: str, body: bytes, signature_header: str) -> bool:
    if not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return _constant_time_eq(signature_header.removeprefix("sha256="), expected)


def verify_gitea_signature(secret: str, body: bytes, signature_header: str) -> bool:
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return _constant_time_eq(signature_header, expected)


class DeliveryDeduper:
    """LRU set of recently seen delivery GUIDs.

    A GUID is recorded before its event is submitted (blocking
    concurrent duplicates) and forgotten when the submit fails, so
    forge redeliveries (same GUID) are accepted.
    """

    def __init__(self, capacity: int = 10000) -> None:
        self.capacity = capacity
        self._seen: OrderedDict[str, None] = OrderedDict()

    def is_duplicate(self, guid: str) -> bool:
        if not guid:
            return False
        if guid in self._seen:
            self._seen.move_to_end(guid)
            return True
        return False

    def record(self, guid: str) -> None:
        if not guid:
            return
        self._seen[guid] = None
        if len(self._seen) > self.capacity:
            self._seen.popitem(last=False)

    def forget(self, guid: str) -> None:
        self._seen.pop(guid, None)


# --- payload parsing --------------------------------------------------------------


def _pushed_ref(ref: str) -> tuple[str, str | None] | None:
    """(branch, tag) of a pushed ref, None for refs that do not build.
    A tag names the build context too."""
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/"), None
    if ref.startswith("refs/tags/"):
        tag = ref.removeprefix("refs/tags/")
        return tag, tag
    return None


@dataclass(frozen=True)
class ChangeRequest:
    forge: str
    forge_repo_id: str
    branch: str
    commit_sha: str
    commit_message: str = ""
    pr_number: int | None = None
    pr_author: str | None = None
    base_sha: str | None = None
    actor: str | None = None
    # GitHub pull_request.author_association. None for other forges.
    author_association: str | None = None
    # PR head branch lives in the base repository (not a fork).
    head_in_base_repo: bool = False
    # PR head branch. PRs based on it build after it, see ClaimNextWorkItem.
    head_ref: str | None = None
    # Tag pushes: the tag name, also in `branch` so the build gets its
    # own context. commit_sha may be an annotated tag object until the
    # service peels it.
    tag: str | None = None
    draft: bool = False


def _actor(forge: str, payload: dict[str, Any]) -> str | None:
    """Who triggered the webhook: `sender.login` (GitHub, Gitea),
    `user.username` (GitLab MR) or `user_username` (GitLab push)."""
    login = (
        (payload.get("sender") or {}).get("login")
        or (payload.get("user") or {}).get("username")
        or payload.get("user_username")
    )
    return f"{forge}:{login}" if login else None


@dataclass(frozen=True)
class PrClosed:
    forge: str
    forge_repo_id: str
    pr_number: int
    merged: bool = False
    actor: str | None = None


@dataclass(frozen=True)
class PrLabeled:
    """Labels of an open pull request changed. Re-delivers
    `pull_request` so `when.labels` gates can open without a push."""

    forge: str
    forge_repo_id: str
    pr_number: int
    actor: str | None = None


_COMMAND_RE = re.compile(r"^/([a-z0-9_-]+)(?:[ \t]+(.*))?$")


@dataclass(frozen=True)
class PrComment:
    """A new `/command args` comment on an open pull request."""

    forge: str
    forge_repo_id: str
    pr_number: int
    actor: str
    command: str
    args: str


def _pr_comment(
    forge: str, repo_id: str, pr_number: int | None, actor: str | None, body: str
) -> PrComment | None:
    first = body.split("\n", 1)[0].strip()
    m = _COMMAND_RE.match(first)
    if m is None or pr_number is None or not actor:
        return None
    return PrComment(
        forge=forge,
        forge_repo_id=repo_id,
        pr_number=pr_number,
        actor=actor,
        command=m.group(1),
        args=(m.group(2) or "").strip(),
    )


def _parse_issue_comment(
    forge: str, repo_id: str, payload: dict[str, Any]
) -> PrComment | None:
    """GitHub `issue_comment` / Gitea `issue_comment` (X-Gitea-Event-Type
    pull_request_comment) share this shape."""
    issue = payload.get("issue") or {}
    comment = payload.get("comment") or {}
    if payload.get("action") != "created":
        return None
    if forge == "github" and not issue.get("pull_request"):
        return None
    if (comment.get("user") or {}).get("type") == "Bot" or issue.get("state") != "open":
        return None
    return _pr_comment(
        forge,
        repo_id,
        issue.get("number"),
        _actor(forge, payload),
        comment.get("body") or "",
    )


@dataclass(frozen=True)
class CheckRerequested:
    """GitHub "Re-run" button. build_id round-trips via the check
    run's external_id (set by GitHubCheckRunPoster). Name resolves the
    per-attr restart. check_suite carries neither — head_sha is the
    fallback."""

    forge: str
    forge_repo_id: str
    head_sha: str
    build_id: int | None = None
    name: str | None = None


APPROVE_ACTION = "approve"
APPROVE_EXTERNAL_PREFIX = "approve-pr-"


@dataclass(frozen=True)
class PrApproved:
    """A maintainer clicked the approve button on the gate check run.
    GitHub only renders action buttons to users with write access."""

    forge: str
    forge_repo_id: str
    pr_number: int
    actor: str | None = None


WebhookEvent = (
    ChangeRequest | PrClosed | PrComment | PrLabeled | CheckRerequested | PrApproved
)


def _pr_action_builds(action: str, payload: dict[str, Any], sync_action: str) -> bool:
    """ "edited" only matters when the base branch changed (retarget):
    the existing status is green against the old base. Title/body edits
    carry neither key and stay ignored. GitHub reports the old base as
    changes.base, Gitea as changes.ref (PullRequestChangeTargetBranch)."""
    if action == "edited":
        changes = payload.get("changes") or {}
        return bool(changes.get("base") or changes.get("ref"))
    return action in ("opened", sync_action, "reopened", "ready_for_review")


# Default of Gitea's and Forgejo's WORK_IN_PROGRESS_PREFIXES.
_GITEA_DRAFT_RE = re.compile(r"(WIP:|\[WIP\])", re.IGNORECASE)


def _gitea_left_draft(payload: dict[str, Any]) -> bool:
    """Gitea has no event for it: its drafts are titles with a prefix."""
    old_title = ((payload.get("changes") or {}).get("title") or {}).get("from") or ""
    return bool(_GITEA_DRAFT_RE.match(old_title)) and not payload["pull_request"].get(
        "draft"
    )


def _parse_pr_event(
    forge: str, repo_id: str, payload: dict[str, Any], sync_action: str
) -> WebhookEvent | None:
    """GitHub/Gitea pull_request payloads share this shape."""
    pr = payload.get("pull_request") or {}
    number = pr.get("number")
    if number is None:
        return None
    action = payload.get("action", "")
    if action == "closed":
        return PrClosed(
            forge=forge,
            forge_repo_id=repo_id,
            pr_number=number,
            merged=bool(pr.get("merged")),
            actor=_actor(forge, payload),
        )
    if action in ("labeled", "unlabeled", "label_updated", "label_cleared"):
        if pr.get("state") != "open":
            return None
        return PrLabeled(
            forge=forge,
            forge_repo_id=repo_id,
            pr_number=number,
            actor=_actor(forge, payload),
        )
    if not _pr_action_builds(action, payload, sync_action) and not (
        forge == "gitea" and action == "edited" and _gitea_left_draft(payload)
    ):
        return None
    # No commit_message: the [skip ci] check must not run on the PR
    # title, and the payload lacks the head commit message.
    base = pr.get("base") or {}
    base_ref = base.get("ref", "")
    head = pr.get("head") or {}
    head_repo_id = (head.get("repo") or {}).get("id")
    return ChangeRequest(
        forge=forge,
        forge_repo_id=repo_id,
        branch=base_ref,
        commit_sha=head.get("sha", ""),
        pr_number=number,
        pr_author=f"{forge}:{(pr.get('user') or {}).get('login', '')}",
        # base.sha is frozen at PR creation while the base branch moves
        # on. Merge into the branch tip (fetched alongside) so the PR is
        # tested against the current base.
        base_sha=f"refs/heads/{base_ref}" if base_ref else base.get("sha"),
        actor=_actor(forge, payload),
        author_association=pr.get("author_association"),
        head_in_base_repo=head_repo_id is not None and str(head_repo_id) == repo_id,
        head_ref=head.get("ref"),
        draft=bool(pr.get("draft")),
    )


def parse_github_event(  # noqa: PLR0911
    event_type: str, payload: dict[str, Any]
) -> WebhookEvent | None:
    repo = payload.get("repository") or {}
    repo_id = str(repo.get("id", ""))
    if not repo_id:
        return None
    if event_type == "push":
        pushed = _pushed_ref(payload.get("ref", ""))
        if pushed is None or payload.get("deleted"):
            return None
        head = payload.get("after", "")
        if not head or set(head) == {"0"}:
            return None
        head_commit = payload.get("head_commit") or {}
        branch, tag = pushed
        return ChangeRequest(
            forge="github",
            forge_repo_id=repo_id,
            branch=branch,
            commit_sha=head,
            commit_message=head_commit.get("message", ""),
            actor=_actor("github", payload),
            tag=tag,
        )
    if event_type == "pull_request":
        return _parse_pr_event("github", repo_id, payload, "synchronize")
    if event_type == "issue_comment":
        return _parse_issue_comment("github", repo_id, payload)
    if event_type in ("check_run", "check_suite"):
        return _parse_github_check_event(event_type, repo_id, payload)
    return None


def _parse_github_check_event(
    event_type: str, repo_id: str, payload: dict[str, Any]
) -> CheckRerequested | PrApproved | None:
    action = payload.get("action")
    obj = payload.get(event_type) or {}
    if event_type == "check_run" and action == "requested_action":
        requested = (payload.get("requested_action") or {}).get("identifier")
        external = obj.get("external_id") or ""
        number = external.removeprefix(APPROVE_EXTERNAL_PREFIX)
        if requested != APPROVE_ACTION or number == external or not number.isdigit():
            return None
        return PrApproved(
            forge="github",
            forge_repo_id=repo_id,
            pr_number=int(number),
            actor=_actor("github", payload),
        )
    # "requested" fires on every push (push hook already covers that)
    # and "created"/"completed" are echoes of our own posts. Only the
    # explicit Re-run button matters.
    if action != "rerequested":
        return None
    if event_type == "check_suite":
        return CheckRerequested(
            forge="github", forge_repo_id=repo_id, head_sha=obj.get("head_sha", "")
        )
    external = obj.get("external_id") or ""
    return CheckRerequested(
        forge="github",
        forge_repo_id=repo_id,
        head_sha=obj.get("head_sha", ""),
        # Runs from other apps carry no (or a non-integer) external id;
        # fall back to the head_sha lookup.
        build_id=int(external) if external.isdigit() else None,
        name=obj.get("name"),
    )


def parse_gitea_event(  # noqa: PLR0911
    event_type: str, payload: dict[str, Any]
) -> WebhookEvent | None:
    repo = payload.get("repository") or {}
    repo_id = str(repo.get("id", ""))
    if not repo_id:
        return None
    if event_type == "push":
        pushed = _pushed_ref(payload.get("ref", ""))
        if pushed is None:
            return None
        head = payload.get("after", "")
        if not head or set(head) == {"0"}:
            return None
        # Gitea lists `commits` oldest-first. The pushed head is
        # `head_commit` (fall back to the commit matching `after`).
        head_commit: dict[str, Any] = payload.get("head_commit") or next(
            (
                commit
                for commit in payload.get("commits") or []
                if (commit or {}).get("id") == head
            ),
            {},
        )
        branch, tag = pushed
        return ChangeRequest(
            forge="gitea",
            forge_repo_id=repo_id,
            branch=branch,
            commit_sha=head,
            commit_message=head_commit.get("message", ""),
            actor=_actor("gitea", payload),
            tag=tag,
        )
    # Gitea delivers PR head updates as a separate "pull_request_sync"
    # hook event (action "synchronized").
    if event_type in ("pull_request", "pull_request_sync", "pull_request_label"):
        return _parse_pr_event("gitea", repo_id, payload, "synchronized")
    if event_type == "issue_comment" and payload.get("is_pull"):
        return _parse_issue_comment("gitea", repo_id, payload)
    return None


# --- FastAPI wiring -----------------------------------------------------------------


def _parse_gitlab_note(repo_id: str, payload: dict[str, Any]) -> PrComment | None:
    attrs = payload.get("object_attributes") or {}
    mr = payload.get("merge_request") or {}
    if (
        attrs.get("noteable_type") != "MergeRequest"
        or attrs.get("action", "create") != "create"
        or attrs.get("system")
        or mr.get("state") != "opened"
    ):
        return None
    return _pr_comment(
        "gitlab",
        repo_id,
        mr.get("iid"),
        _actor("gitlab", payload),
        attrs.get("note") or "",
    )


def _parse_gitlab_mr(repo_id: str, payload: dict[str, Any]) -> WebhookEvent | None:
    attrs = payload.get("object_attributes") or {}
    number = attrs.get("iid")
    if number is None:
        return None
    action = attrs.get("action", "")
    if action in ("close", "merge"):
        return PrClosed(
            forge="gitlab",
            forge_repo_id=repo_id,
            pr_number=number,
            merged=action == "merge",
            actor=_actor("gitlab", payload),
        )
    if action not in ("open", "update", "reopen"):
        return None
    changes = payload.get("changes") or {}
    head_moved = bool(attrs.get("oldrev"))
    ready = (changes.get("draft") or {}).get("current") is False
    # Metadata-only updates (labels, title, milestone) carry no
    # oldrev. Only head-moving updates and leaving draft trigger a build.
    if action == "update" and not head_moved and not ready:
        if "labels" in changes:
            return PrLabeled(
                forge="gitlab",
                forge_repo_id=repo_id,
                pr_number=number,
                actor=_actor("gitlab", payload),
            )
        return None
    # No commit_message. See parse_github_event.
    target_branch = attrs.get("target_branch", "")
    # payload["user"] is the event actor, not the MR author (only
    # the author's numeric id is in the payload). pr_author grants
    # restart/cancel rights, so attribute the actor only where they
    # own the change: "open" (author) and head-moving "update"
    # (pusher), never "reopen" by someone else.
    actor = (payload.get("user") or {}).get("username", "")
    owns_change = action == "open" or (action == "update" and head_moved)
    pr_author = f"gitlab:{actor}" if actor and owns_change else None
    return ChangeRequest(
        forge="gitlab",
        forge_repo_id=repo_id,
        branch=target_branch,
        commit_sha=(attrs.get("last_commit") or {}).get("id", ""),
        pr_number=number,
        pr_author=pr_author,
        # The payload has no base sha. The target branch head was
        # fetched alongside, so merge against its ref.
        base_sha=f"refs/heads/{target_branch}" if target_branch else None,
        actor=f"gitlab:{actor}" if actor else None,
        draft=bool(attrs.get("draft")),
    )


def parse_gitlab_event(  # noqa: PLR0911
    event_type: str, payload: dict[str, Any]
) -> WebhookEvent | None:
    repo_id = str((payload.get("project") or {}).get("id", ""))
    if not repo_id:
        return None
    # GitLab reports tag pushes as their own hook.
    if event_type in ("Push Hook", "Tag Push Hook"):
        pushed = _pushed_ref(payload.get("ref", ""))
        if pushed is None:
            return None
        head = payload.get("after", "")
        if not head or set(head) == {"0"}:
            return None
        head_commit: dict[str, Any] = next(
            (
                commit
                for commit in payload.get("commits") or []
                if (commit or {}).get("id") == head
            ),
            {},
        )
        branch, tag = pushed
        return ChangeRequest(
            forge="gitlab",
            forge_repo_id=repo_id,
            branch=branch,
            commit_sha=head,
            commit_message=head_commit.get("message", ""),
            actor=_actor("gitlab", payload),
            tag=tag,
        )
    if event_type == "Note Hook":
        return _parse_gitlab_note(repo_id, payload)
    if event_type == "Merge Request Hook":
        return _parse_gitlab_mr(repo_id, payload)
    return None


def parse_webhook_body(request: Request, body: bytes) -> dict[str, Any]:
    """Decode the webhook payload. Malformed input is a client error
    (400), never a 500 that would trigger pointless redeliveries."""
    content_type = request.headers.get("Content-Type", "")
    try:
        if content_type.startswith("application/x-www-form-urlencoded"):
            # GitHub hooks configured with form content type wrap
            # the JSON document in a `payload` form field.
            fields = urllib.parse.parse_qs(body.decode())
            payload = json.loads(fields["payload"][0])
        else:
            payload = json.loads(body)
    except (KeyError, ValueError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail="malformed payload") from e
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="malformed payload")
    return payload


async def read_body(request: Request) -> bytes:
    """Read the request body, rejecting oversized payloads with 413
    before (Content-Length) or while (chunked) buffering."""
    length = request.headers.get("Content-Length", "")
    if length.isdigit() and int(length) > MAX_BODY_SIZE:
        raise HTTPException(status_code=413, detail="payload too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_SIZE:
            raise HTTPException(status_code=413, detail="payload too large")
    return bytes(body)


class ChangeSink(Protocol):
    """Receives parsed webhook events. The orchestrator side implements
    this. Must raise on database outage (translated to 500)."""

    async def submit(self, event: WebhookEvent) -> None: ...


class SecretStore(Protocol):
    async def secret_for_repo(self, forge_repo_id: str) -> str | None: ...


@dataclass(frozen=True)
class _TokenForge:
    """Per-forge knobs for the token-forge webhook flow (per-repository
    secrets in the database: Gitea, GitLab). GitHub keeps its own
    handler: deployment-wide App secret, signature checked before
    parsing."""

    name: str
    repo_id_key: str  # payload key holding the repo object with "id"
    auth_header: str
    verify: Callable[[str, bytes, str], bool]  # (secret, body, header) -> ok
    auth_error: str
    guid_header: str
    event_header: str
    parse: Callable[[str, dict[str, Any]], WebhookEvent | None]


def _verify_gitlab_token(secret: str, _body: bytes, token: str) -> bool:
    return _constant_time_eq(token, secret)


GITEA_FORGE = _TokenForge(
    name="gitea",
    repo_id_key="repository",
    auth_header="X-Gitea-Signature",
    verify=verify_gitea_signature,
    auth_error="invalid signature",
    guid_header="X-Gitea-Delivery",
    event_header="X-Gitea-Event",
    parse=parse_gitea_event,
)

GITLAB_FORGE = _TokenForge(
    name="gitlab",
    repo_id_key="project",
    auth_header="X-Gitlab-Token",
    verify=_verify_gitlab_token,
    auth_error="invalid token",
    guid_header="X-Gitlab-Event-UUID",
    event_header="X-Gitlab-Event",
    parse=parse_gitlab_event,
)


class _WebhookHandlers:
    def __init__(
        self,
        sink: ChangeSink,
        github_webhook_secret: str | None,
        gitea_secrets: SecretStore | None,
        gitlab_secrets: SecretStore | None,
        deduper: DeliveryDeduper,
    ) -> None:
        self.sink = sink
        self.github_webhook_secret = github_webhook_secret
        self.gitea_secrets = gitea_secrets
        self.gitlab_secrets = gitlab_secrets
        self.deduper = deduper

    async def handle_github(self, request: Request) -> Response:
        if self.github_webhook_secret is None:
            raise HTTPException(status_code=404, detail="github not configured")
        body = await read_body(request)
        if not verify_github_signature(
            self.github_webhook_secret,
            body,
            request.headers.get("X-Hub-Signature-256", ""),
        ):
            raise HTTPException(status_code=403, detail="invalid signature")
        guid = request.headers.get("X-GitHub-Delivery", "")
        if self.deduper.is_duplicate(guid):
            logger.info("webhook duplicate", extra={"delivery": guid})
            return Response(status_code=202, content="duplicate delivery")
        event = parse_github_event(
            request.headers.get("X-GitHub-Event", ""), parse_webhook_body(request, body)
        )
        return await self._dispatch(guid, event)

    async def handle_gitea(self, request: Request) -> Response:
        return await self._handle_token_forge(request, GITEA_FORGE, self.gitea_secrets)

    async def handle_gitlab(self, request: Request) -> Response:
        return await self._handle_token_forge(
            request, GITLAB_FORGE, self.gitlab_secrets
        )

    async def _handle_token_forge(
        self, request: Request, forge: _TokenForge, secrets: SecretStore | None
    ) -> Response:
        if secrets is None:
            raise HTTPException(status_code=404, detail=f"{forge.name} not configured")
        body = await read_body(request)
        payload = parse_webhook_body(request, body)
        repo_id = str((payload.get(forge.repo_id_key) or {}).get("id", ""))
        try:
            secret = await secrets.secret_for_repo(repo_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail="database unavailable") from e
        if secret is None or not forge.verify(
            secret, body, request.headers.get(forge.auth_header, "")
        ):
            raise HTTPException(status_code=403, detail=forge.auth_error)
        guid = request.headers.get(forge.guid_header, "")
        if self.deduper.is_duplicate(guid):
            logger.info("webhook duplicate", extra={"delivery": guid})
            return Response(status_code=202, content="duplicate delivery")
        event = forge.parse(request.headers.get(forge.event_header, ""), payload)
        return await self._dispatch(guid, event)

    async def _dispatch(self, guid: str, event: WebhookEvent | None) -> Response:
        if event is None:
            self.deduper.record(guid)
            logger.debug("webhook ignored", extra={"delivery": guid})
            return Response(status_code=200, content="ignored")
        fields: dict[str, Any] = {
            "delivery": guid,
            "event": type(event).__name__,
            "forge": event.forge,
            "repo_id": event.forge_repo_id,
        }
        if isinstance(event, ChangeRequest):
            fields |= {
                "branch": event.branch,
                "sha": event.commit_sha,
                "pr": event.pr_number,
            }
        logger.info("webhook accepted", extra=fields)
        await self._submit(event, guid)
        return Response(status_code=202, content="accepted")

    async def _submit(self, event: WebhookEvent, guid: str) -> None:
        self.deduper.record(guid)
        try:
            await self.sink.submit(event)
        except Exception as e:
            self.deduper.forget(guid)
            # Fail fast on DB outage: the GitHub App redelivers.
            logger.exception("failed to submit change event")
            raise HTTPException(
                status_code=500, detail="temporarily unavailable"
            ) from e


def create_webhook_router(
    sink: ChangeSink,
    github_webhook_secret: str | None,
    gitea_secrets: SecretStore | None,
    gitlab_secrets: SecretStore | None = None,
    deduper: DeliveryDeduper | None = None,
) -> APIRouter:
    router = APIRouter()
    handlers = _WebhookHandlers(
        sink,
        github_webhook_secret,
        gitea_secrets,
        gitlab_secrets,
        deduper or DeliveryDeduper(),
    )
    # No legacy gitea alias: old buildbot hooks carry secrets that can
    # never match the per-repo secrets this service generates, and the
    # reconciler replaces those hooks anyway.
    for path in ("/webhooks/github", "/change_hook/github"):
        router.post(path)(handlers.handle_github)
    router.post("/webhooks/gitea")(handlers.handle_gitea)
    router.post("/webhooks/gitlab")(handlers.handle_gitlab)
    return router
