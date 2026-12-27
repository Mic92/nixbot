"""Jinja environment, template filters/globals, and static-asset
serving shared by the web routes."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from ..ansi import strip_ansi  # noqa: TID252
from ..fmt import format_bytes, format_duration, format_ms  # noqa: TID252
from .logs import ansi_to_html

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi.responses import Response

    from ..config import WebLinksConfig  # noqa: TID252

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

RUNNING_STATUSES = ("pending", "evaluating", "building")


class CachedStaticFiles(StaticFiles):
    """Static assets are immutable: their URLs carry a content hash
    (static_v), so caches may keep them forever."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _static_version() -> str:
    """Content hash over the static assets. Bound into asset URLs so
    browser caches roll over on deploy."""
    digest = hashlib.sha256()
    for f in sorted(STATIC_DIR.rglob("*")):
        if f.is_file():
            digest.update(f.read_bytes())
    return digest.hexdigest()[:12]


def timeago(value: datetime | None) -> str:
    if value is None:
        return "—"
    delta = datetime.now(tz=UTC) - value
    seconds = int(delta.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{max(seconds, 0)}s ago"


def timeuntil(value: datetime | None) -> str:
    if value is None:
        return "—"
    seconds = int((value - datetime.now(tz=UTC)).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"in {seconds // size}{unit}"
    return f"in {max(seconds, 0)}s"


def duration(row: dict[str, Any]) -> str:
    started, finished = row.get("started_at"), row.get("finished_at")
    if not started:
        return "—"
    end = finished or datetime.now(tz=UTC)
    return duration_secs((end - started).total_seconds())


def duration_secs(value: float | None) -> str:
    if value is None:
        return "—"
    return format_duration(value)


def eval_stats(row: dict[str, Any]) -> str:
    """Empty when nix-eval-jobs reported no stats for the attribute."""
    if row.get("eval_wall_ms") is None:
        return ""
    return f"eval {format_ms(row['eval_wall_ms'])} · {format_bytes(row['eval_alloc_bytes'])} allocated"


def _forge_base(project: dict[str, Any]) -> str | None:
    """Web URL base for forge links, or None for pull_based projects
    with a non-http clone URL (an SSH remote makes no valid href)."""
    url: str = project["url"]
    if project["forge"] == "pull_based" and not url.startswith(("http://", "https://")):
        return None
    return url.removesuffix(".git")


def commit_url(project: dict[str, Any], sha: str) -> str:
    base = _forge_base(project)
    if base is None:
        return ""
    if project["forge"] == "gitlab":
        return f"{base}/-/commit/{sha}"
    # GitHub and Gitea share the commit URL scheme.
    return f"{base}/commit/{sha}"


def repo_path(project: dict[str, Any]) -> str:
    """Internal page path. Accepts project rows and build rows joined
    with the project (which carry the name as project_name)."""
    name = project.get("name") or project["project_name"]
    return f"/repos/{project['forge']}/{project['owner']}/{name}"


def build_path(project: dict[str, Any], number: int) -> str:
    return f"{repo_path(project)}/builds/{number}"


def pr_url(project: dict[str, Any], pr_number: int) -> str:
    base = _forge_base(project)
    if base is None:
        return ""
    if project["forge"] == "github":
        return f"{base}/pull/{pr_number}"
    if project["forge"] == "gitlab":
        return f"{base}/-/merge_requests/{pr_number}"
    return f"{base}/pulls/{pr_number}"


def branch_url(project: dict[str, Any], branch: str) -> str:
    base = _forge_base(project)
    if base is None:
        return ""
    if project["forge"] == "github":
        return f"{base}/tree/{quote(branch)}"
    if project["forge"] == "gitlab":
        return f"{base}/-/tree/{quote(branch)}"
    return f"{base}/src/branch/{quote(branch)}"


def excerpt(text: str | None, limit: int = 600) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit] + " …"


def repo_name(owner: str, name: str) -> str:
    """Display name: hide the synthetic pull_based owner segment."""
    return name if owner == "pull_based" else f"{owner}/{name}"


def _web_link(
    project: dict[str, Any],
    links: Mapping[str, WebLinksConfig],
    kind: str,
    **values: str,
) -> str | None:
    """This repository's configured link template, filled in."""
    name = project.get("name") or project.get("project_name")
    entry = links.get(f"{project['forge']}/{project.get('owner')}/{name}")
    template = getattr(entry, kind, None) if entry is not None else None
    if template is None:
        return None
    for key, value in values.items():
        template = template.replace(f"{{{key}}}", value)
    return template


def bind_web_links(env: Environment, links: Mapping[str, WebLinksConfig]) -> None:
    """Point the templates' branch and commit links at `web_links`,
    falling back to the forge's links."""
    if not links:
        return

    def custom_commit_url(project: dict[str, Any], sha: str) -> str:
        url = _web_link(project, links, "commit", rev=sha)
        return commit_url(project, sha) if url is None else url

    def custom_branch_url(project: dict[str, Any], branch: str) -> str:
        url = _web_link(project, links, "branch", branch=quote(branch, safe=""))
        return branch_url(project, branch) if url is None else url

    env.globals["commit_url"] = custom_commit_url
    env.globals["branch_url"] = custom_branch_url


def make_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(["html"]),
    )
    env.globals["static_v"] = _static_version()
    env.filters["timeago"] = timeago
    env.filters["timeuntil"] = timeuntil
    env.filters["duration"] = duration
    env.filters["duration_secs"] = duration_secs
    env.filters["eval_ms"] = format_ms
    env.filters["human_bytes"] = format_bytes
    env.filters["eval_stats"] = eval_stats
    env.filters["excerpt"] = excerpt
    env.filters["plain"] = strip_ansi
    # asyncpg returns jsonb columns as text.
    env.filters["fromjson"] = lambda v: json.loads(v) if isinstance(v, str) else v
    # ansi_to_html escapes its input before adding span tags.
    env.filters["ansi"] = lambda text: Markup(ansi_to_html(text or ""))  # noqa: S704
    env.globals["commit_url"] = commit_url
    env.globals["repo_name"] = repo_name
    env.globals["pr_url"] = pr_url
    env.globals["branch_url"] = branch_url
    env.globals["repo_path"] = repo_path
    env.globals["build_path"] = build_path
    env.globals["RUNNING_STATUSES"] = RUNNING_STATUSES
    # Header login links. The service composition fills this in.
    env.globals["login_providers"] = []
    return env
