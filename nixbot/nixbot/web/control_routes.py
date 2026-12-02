"""Build control endpoints: restart build, restart a single
attribute without re-eval, cancel build or a
single attribute — gated by authz
(admins, PR authors for their own PR, forge-side repo writers,
allowUnauthenticatedControl) and CSRF same-origin checks. Admin-only
project enable/disable toggle.

The actual restart/cancel work happens behind the ControlBackend
protocol, implemented by the service composition
where the orchestrator lives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Protocol
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from ..auth import is_admin, same_origin  # noqa: TID252
from ..db_gen import maintenance as maint_gen  # noqa: TID252
from ..db_gen import projects as proj_gen  # noqa: TID252
from ..schedules import ScheduledEffectsStore  # noqa: TID252

if TYPE_CHECKING:
    from ..auth import AuthzConfig  # noqa: TID252
    from .app import WebContext


class ControlBackend(Protocol):
    async def restart_build(self, build_id: int) -> None: ...

    async def restart_attribute(self, build_id: int, attr: str) -> None: ...

    async def restart_effects(
        self,
        build_id: int,
        name: str | None = None,
        kind: str = "push",
    ) -> None: ...

    async def cancel_effects(
        self, build_id: int, name: str | None = None, kind: str = "push"
    ) -> None: ...

    async def cancel_build(self, build_id: int) -> None: ...

    async def cancel_attribute(self, build_id: int, attr: str) -> None: ...

    async def refresh_projects(self) -> None: ...

    async def project_activated(self, project_id: int) -> None: ...

    async def run_scheduled_now(
        self, project_id: int, schedule_name: str, effect: str, when_spec: str
    ) -> int: ...

    async def approve_pr(
        self, project_id: int, pr_number: int, actor: str | None
    ) -> None: ...


class ScheduleRunResult(BaseModel):
    run_id: int
    action: str


class ApproveResult(BaseModel):
    pr_number: int
    action: str


class ControlAction(BaseModel):
    """Acknowledgement of a restart/cancel request."""

    number: int
    action: str  # restart | cancel


class AttrControlAction(ControlAction):
    """Acknowledgement of a per-attribute restart/cancel request."""

    attr: str


class EnableResult(BaseModel):
    owner: str
    name: str
    enabled: bool


def _back(forge: str, owner: str, name: str, number: int) -> RedirectResponse:
    return RedirectResponse(
        f"/repos/{forge}/{owner}/{name}/builds/{number}", status_code=303
    )


def _back_to_attr(
    forge: str, owner: str, name: str, number: int, attr: str
) -> RedirectResponse:
    # Percent-encode: raw attr names containing ? # % would corrupt
    # the Location header (slashes are fine, the route uses :path).
    return RedirectResponse(
        f"/repos/{forge}/{owner}/{name}/builds/{number}/logs/{quote(attr, safe='/')}",
        status_code=303,
    )


class _ControlRoutes:
    def __init__(
        self,
        ctx: WebContext,
        backend: ControlBackend,
        authz: AuthzConfig,
        own_url: str,
    ) -> None:
        self.ctx = ctx
        self.backend = backend
        self.authz = authz
        self.own_url = own_url

    async def _authorize(
        self, request: Request, forge: str, owner: str, name: str, number: int
    ) -> dict:
        if not same_origin(request, self.own_url):
            raise HTTPException(status_code=403, detail="cross-origin request")
        project = await self.ctx.repo_or_404(forge, owner, name, request)
        build = await self.ctx.queries.build_by_number(project["id"], number)
        if build is None:
            raise HTTPException(status_code=404)
        if not await self.ctx.can_control(request, build):
            raise HTTPException(status_code=403, detail="not authorized")
        return build

    async def restart(
        self, request: Request, forge: str, owner: str, name: str, number: int
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        await self.backend.restart_build(build["id"])
        return _back(forge, owner, name, number)

    async def restart_attribute(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        attr: str,
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        known = await maint_gen.attribute_known(
            self.ctx.pool, build_id=build["id"], attr=attr
        )
        if known is None:
            raise HTTPException(status_code=404, detail="unknown attribute")
        # Reuses the stored eval results (drv_path). No re-eval.
        await self.backend.restart_attribute(build["id"], attr)
        return _back_to_attr(forge, owner, name, number, attr)

    async def restart_effects(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        effect: str | None = Query(None, alias="name"),
        kind: str = Query("push"),
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        await self._check_effect(build["id"], effect, kind)
        await self.backend.restart_effects(build["id"], effect, kind)
        return _back(forge, owner, name, number)

    async def cancel_effects(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        effect: str | None = Query(None, alias="name"),
        kind: str = Query("push"),
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        await self._check_effect(build["id"], effect, kind)
        await self.backend.cancel_effects(build["id"], effect, kind)
        return _back(forge, owner, name, number)

    async def _check_effect(self, build_id: int, effect: str | None, kind: str) -> None:
        if kind != "push" and effect is None:
            raise HTTPException(status_code=400, detail="kind needs a name")
        if effect is not None and (
            await maint_gen.effect_run(
                self.ctx.pool, build_id=build_id, kind=kind, name=effect
            )
            is None
        ):
            raise HTTPException(status_code=404, detail="unknown effect")

    async def cancel_attribute(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        attr: str,
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        await self.backend.cancel_attribute(build["id"], attr)
        return _back_to_attr(forge, owner, name, number, attr)

    async def cancel(
        self, request: Request, forge: str, owner: str, name: str, number: int
    ) -> RedirectResponse:
        build = await self._authorize(request, forge, owner, name, number)
        await self.backend.cancel_build(build["id"])
        return _back(forge, owner, name, number)

    async def cancel_all(self, request: Request) -> RedirectResponse:
        """Mass-cancel every pending and running build. Admin only:
        the queue is global, so this cuts across per-repo and
        PR-author authz."""
        if not same_origin(request, self.own_url):
            raise HTTPException(status_code=403, detail="cross-origin request")
        if not is_admin(await self.ctx.request_user(request), self.authz):
            raise HTTPException(status_code=403, detail="not authorized")
        build_ids = await maint_gen.running_build_ids(self.ctx.pool)
        for build_id in build_ids:
            await self.backend.cancel_build(build_id)
        return RedirectResponse("/builds", status_code=303)

    async def _require_repo_writer(self, request: Request, project_id: int) -> str:
        """Instance admins or forge-side writers. Deliberately not the
        PR-author rule: authors must not approve themselves."""
        if not same_origin(request, self.own_url):
            raise HTTPException(status_code=403, detail="cross-origin request")
        user = await self.ctx.request_user(request)
        if user is None:
            raise HTTPException(status_code=403, detail="login required")
        if not is_admin(user, self.authz):
            controllable = await self.ctx.controllable_repo_ids(request)
            if controllable is not None and project_id not in controllable:
                raise HTTPException(status_code=403, detail="not authorized")
        return user.qualified

    async def api_approve_pr(
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        pr_number: int,
    ) -> dict:
        """Approve CI for a pull request held by the contributor gate.
        Authz: admins or repo writers."""
        project = await self.ctx.repo_or_404(forge, owner, name, request)
        actor = await self._require_repo_writer(request, project["id"])
        await self.backend.approve_pr(project["id"], pr_number, actor)
        return {"pr_number": pr_number, "action": "approve"}

    async def approve_pr(
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        pr_number: int,
    ) -> RedirectResponse:
        await self.api_approve_pr(request, forge, owner, name, pr_number)
        return RedirectResponse(f"/repos/{forge}/{owner}/{name}", status_code=303)

    async def _require_repo_admin(self, request: Request, project_id: int) -> None:
        """Instance admins, or forge-side admins of this repo."""
        if not same_origin(request, self.own_url):
            raise HTTPException(status_code=403, detail="cross-origin request")
        if not is_admin(await self.ctx.request_user(request), self.authz):
            toggleable = await self.ctx.toggleable_repo_ids(request) or []
            if project_id not in toggleable:
                raise HTTPException(status_code=403, detail="not a project admin")

    async def api_restart(
        self, request: Request, forge: str, owner: str, name: str, number: int
    ) -> dict:
        """Re-run the whole build. Authz: admins, the PR author, or repo
        writers."""
        build = await self._authorize(request, forge, owner, name, number)
        await self.backend.restart_build(build["id"])
        return {"number": number, "action": "restart"}

    async def api_cancel(
        self, request: Request, forge: str, owner: str, name: str, number: int
    ) -> dict:
        """Cancel a pending/running build. Authz: admins, the PR author,
        or repo writers."""
        build = await self._authorize(request, forge, owner, name, number)
        await self.backend.cancel_build(build["id"])
        return {"number": number, "action": "cancel"}

    async def api_restart_attribute(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        attr: str,
    ) -> dict:
        """Re-run one attribute using its stored eval result (no re-eval).
        Authz: admins, the PR author, or repo writers."""
        build = await self._authorize(request, forge, owner, name, number)
        known = await maint_gen.attribute_known(
            self.ctx.pool, build_id=build["id"], attr=attr
        )
        if known is None:
            raise HTTPException(status_code=404, detail="unknown attribute")
        await self.backend.restart_attribute(build["id"], attr)
        return {"number": number, "attr": attr, "action": "restart"}

    async def api_cancel_attribute(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        attr: str,
    ) -> dict:
        """Cancel one pending/running attribute. Authz: admins, the PR
        author, or repo writers."""
        build = await self._authorize(request, forge, owner, name, number)
        known = await maint_gen.attribute_known(
            self.ctx.pool, build_id=build["id"], attr=attr
        )
        if known is None:
            raise HTTPException(status_code=404, detail="unknown attribute")
        await self.backend.cancel_attribute(build["id"], attr)
        return {"number": number, "attr": attr, "action": "cancel"}

    async def api_restart_effects(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        effect: str | None = Query(None, alias="name"),
        kind: str = Query("push"),
    ) -> dict:
        """Re-run the build's effects, or a single one via ?name=
        (&kind= for event effects). Authz: admins, the PR author, or
        repo writers."""
        build = await self._authorize(request, forge, owner, name, number)
        await self._check_effect(build["id"], effect, kind)
        await self.backend.restart_effects(build["id"], effect, kind)
        return {"number": number, "action": "restart-effects"}

    async def api_cancel_effects(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        number: int,
        effect: str | None = Query(None, alias="name"),
        kind: str = Query("push"),
    ) -> dict:
        """Cancel live effects, or a single one via ?name= (&kind=).
        Same authz as restart."""
        build = await self._authorize(request, forge, owner, name, number)
        await self._check_effect(build["id"], effect, kind)
        await self.backend.cancel_effects(build["id"], effect, kind)
        return {"number": number, "action": "cancel-effects"}

    async def api_set_enabled(
        self, request: Request, forge: str, owner: str, name: str
    ) -> dict:
        """Idempotent enable/disable for scripts and agents."""
        project = await self.ctx.repo_or_404(forge, owner, name, request)
        await self._require_repo_admin(request, project["id"])
        enabled = request.url.path.endswith("/enable")
        await proj_gen.set_project_enabled(
            self.ctx.pool, id_=project["id"], enabled=enabled
        )
        if enabled:
            await self.backend.project_activated(project["id"])
        return {"owner": owner, "name": name, "enabled": enabled}

    async def refresh_repos(
        self, request: Request, q: Annotated[str, Form()] = ""
    ) -> RedirectResponse:
        """Re-run forge discovery on demand (background sync is hourly).
        Any logged-in user: the typical case is surfacing a freshly
        created repo in the enable search. Anonymous requests are
        rejected and the backend debounces, so outsiders cannot hammer
        the forge APIs."""
        if not same_origin(request, self.own_url):
            raise HTTPException(status_code=403, detail="cross-origin request")
        if await self.ctx.request_user(request) is None:
            raise HTTPException(status_code=403, detail="login required")
        await self.backend.refresh_projects()
        return RedirectResponse(f"/?q={quote(q)}" if q else "/", status_code=303)

    async def toggle_repo(
        self, request: Request, project_id: int, q: Annotated[str, Form()] = ""
    ) -> RedirectResponse:
        await self._require_repo_admin(request, project_id)
        await proj_gen.toggle_project_enabled(self.ctx.pool, id_=project_id)
        project = await proj_gen.project_by_id(self.ctx.pool, id_=project_id)
        if project is not None and project.enabled:
            await self.backend.project_activated(project_id)
        # Back to the dashboard with the project filter intact.
        return RedirectResponse(f"/?q={quote(q)}" if q else "/", status_code=303)

    async def run_schedule(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        schedule: Annotated[str, Form()],
        effect: Annotated[str, Form()],
    ) -> RedirectResponse:
        """Trigger an onSchedule effect on demand from the effects page."""
        await self.api_run_schedule(request, forge, owner, name, schedule, effect)
        return RedirectResponse(
            f"/repos/{forge}/{owner}/{name}/effects", status_code=303
        )

    async def api_run_schedule(  # noqa: PLR0913
        self,
        request: Request,
        forge: str,
        owner: str,
        name: str,
        schedule: str,
        effect: str,
    ) -> dict:
        """Trigger an onSchedule effect on demand. Repo admins only; the
        schedule must already exist so input cannot run arbitrary effects."""
        project = await self.ctx.repo_or_404(forge, owner, name, request)
        await self._require_repo_admin(request, project["id"])
        store = ScheduledEffectsStore(self.ctx.pool)
        match = next(
            (
                row
                for row in await store.schedules_for_project(project["id"])
                if row["schedule_name"] == schedule and row["effect"] == effect
            ),
            None,
        )
        if match is None:
            raise HTTPException(status_code=404, detail="unknown schedule")
        run_id = await self.backend.run_scheduled_now(
            project["id"], schedule, effect, match["when_spec"]
        )
        return {"run_id": run_id, "action": "run"}

    async def regenerate_webhook_secret(
        self, request: Request, project_id: int
    ) -> HTMLResponse:
        """Rotate and show the webhook secret once. It is never
        readable afterwards. A secret the deployment sets stays as it is."""
        await self._require_repo_admin(request, project_id)
        project = await proj_gen.project_by_id(self.ctx.pool, id_=project_id)
        store = (
            self.ctx.webhook_secrets.get(project.forge) if project is not None else None
        )
        if project is None or store is None:
            raise HTTPException(status_code=404, detail="no webhook secret")
        if store.is_configured(f"{project.owner}/{project.name}"):
            raise HTTPException(
                status_code=409, detail="the deployment sets this webhook secret"
            )
        secret = await store.rotate(project_id)
        return await self.ctx.render(
            "_webhook_secret.html", request=request, secret=secret
        )


def create_control_router(
    ctx: WebContext,
    backend: ControlBackend,
    authz: AuthzConfig,
    own_url: str,
) -> APIRouter:
    router = APIRouter()
    routes = _ControlRoutes(ctx, backend, authz, own_url)
    base = "/repos/{forge}/{owner:owner}/{name:segment}/builds/{number}"
    router.post(f"{base}/restart")(routes.restart)
    # :path — attribute names may contain slashes.
    router.post(f"{base}/attrs/{{attr:path}}/restart")(routes.restart_attribute)
    router.post(f"{base}/effects/restart")(routes.restart_effects)
    router.post(f"{base}/effects/cancel")(routes.cancel_effects)
    router.post(f"{base}/attrs/{{attr:path}}/cancel")(routes.cancel_attribute)
    router.post(f"{base}/cancel")(routes.cancel)
    router.post("/builds/cancel-all")(routes.cancel_all)
    router.post("/admin/repos/refresh")(routes.refresh_repos)
    router.post("/admin/repos/{project_id}/toggle")(routes.toggle_repo)
    router.post("/admin/repos/{project_id}/webhook-secret")(
        routes.regenerate_webhook_secret
    )
    router.post("/repos/{forge}/{owner:owner}/{name:segment}/schedules/run")(
        routes.run_schedule
    )
    router.post(
        "/repos/{forge}/{owner:owner}/{name:segment}/pulls/{pr_number}/approve"
    )(routes.approve_pr)
    return router


def create_control_api_router(
    ctx: WebContext,
    backend: ControlBackend,
    authz: AuthzConfig,
    own_url: str,
) -> APIRouter:
    """JSON control endpoints. Part of the documented /api surface.
    API tokens authenticate via Authorization: Bearer."""
    router = APIRouter(prefix="/api", tags=["api"])
    routes = _ControlRoutes(ctx, backend, authz, own_url)
    base = "/repos/{forge}/{owner:owner}/{name:segment}"
    router.post(f"{base}/builds/{{number}}/restart", response_model=ControlAction)(
        routes.api_restart
    )
    router.post(f"{base}/builds/{{number}}/cancel", response_model=ControlAction)(
        routes.api_cancel
    )
    # :path — attribute names may contain slashes.
    router.post(
        f"{base}/builds/{{number}}/attrs/{{attr:path}}/restart",
        response_model=AttrControlAction,
    )(routes.api_restart_attribute)
    router.post(
        f"{base}/builds/{{number}}/attrs/{{attr:path}}/cancel",
        response_model=AttrControlAction,
    )(routes.api_cancel_attribute)
    router.post(
        f"{base}/builds/{{number}}/effects/restart", response_model=ControlAction
    )(routes.api_restart_effects)
    router.post(
        f"{base}/builds/{{number}}/effects/cancel", response_model=ControlAction
    )(routes.api_cancel_effects)
    router.post(
        f"{base}/schedules/{{schedule}}/effects/{{effect}}/run",
        response_model=ScheduleRunResult,
    )(routes.api_run_schedule)
    router.post(f"{base}/enable", response_model=EnableResult)(routes.api_set_enabled)
    router.post(f"{base}/disable", response_model=EnableResult)(routes.api_set_enabled)
    router.post(f"{base}/pulls/{{pr_number}}/approve", response_model=ApproveResult)(
        routes.api_approve_pr
    )
    return router
