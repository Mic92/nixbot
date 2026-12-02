"""Per-project webhook secrets. Gitea verifies them as an HMAC signature
(X-Gitea-Signature), GitLab as a plain token header (X-Gitlab-Token).

The service generates a project's secret when it registers the
project's hook. The deployment can set a repository's secret instead
(webhook_secret_files), for a webhook that another tool declares."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from .db_gen import projects as q
from .sql_util import expect

if TYPE_CHECKING:
    from collections.abc import Mapping

    import asyncpg


class WebhookSecrets:
    """Implements the webhook router's SecretStore protocol for one forge.
    The service makes one per configured token forge at startup."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        forge: str,
        configured: Mapping[str, str] | None = None,
    ) -> None:
        self.pool = pool
        self.forge = forge
        # The deployment's secrets by "owner/repo". They win over the
        # database's, which the service never writes for them.
        self.configured = dict(configured or {})

    def is_configured(self, repo_name: str) -> bool:
        return repo_name in self.configured

    async def secret_for_repo(self, forge_repo_id: str) -> str | None:
        row = await q.webhook_secret_by_forge_repo(
            self.pool, forge=self.forge, forge_repo_id=forge_repo_id
        )
        if row is None:
            return None
        return self.configured.get(f"{row.owner}/{row.name}", row.secret)

    async def get_or_create(self, project_id: int, repo_name: str) -> str:
        if repo_name in self.configured:
            return self.configured[repo_name]
        secret = await q.webhook_secret(self.pool, project_id=project_id)
        if secret is not None:
            return secret
        secret = secrets.token_hex(32)
        # Concurrent creation: first writer wins.
        return expect(
            await q.create_webhook_secret(
                self.pool, project_id=project_id, secret=secret
            )
        )

    async def rotate(self, project_id: int) -> str:
        """Replace the secret. The old one stops verifying immediately.
        Auto-managed hooks re-sync on the next discovery cycle."""
        secret = secrets.token_hex(32)
        return expect(
            await q.rotate_webhook_secret(
                self.pool, project_id=project_id, secret=secret
            )
        )
