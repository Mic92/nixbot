# GitLab Integration

Buildbot-nix integrates with GitLab using an access token. GitLab has no
GitHub-App equivalent, so the setup follows the Gitea model: token-based API
access, per-repository webhooks, commit status updates.

## Step 1: Create a GitLab Access Token

Use one of:

- **Personal access token** (simplest; CI acts as your user): User Settings →
  Access tokens → Add new token, scope `api`
- **Group or project access token** (separate bot identity): Group/Project
  Settings → Access tokens, role **Maintainer**, scope `api`
- **Service account** (self-managed admin or paid tier)

Maintainer permission on a project is required for automatic webhook
registration; without it the project is still discovered and built, but the
webhook must be created manually (see below).

## Step 2: Configure nixbot

```nix
services.nixbot = {
  gitlab = {
    enable = true;
    # instanceUrl defaults to https://gitlab.com
    tokenFile = "/path/to/gitlab-token";

    # Optional: restrict which repositories are built
    userAllowlist = [ "mygroup" ];
    # repoAllowlist = [ "mygroup/myrepo" ];

    # Optional: SSH authentication for fetching and for private ssh://
    # flake inputs. Anyone who can open a merge request against a built
    # repository can add any repo this key can read as a flake input and
    # thus read its contents. Use a deploy key or machine user scoped to
    # the repositories you intend to expose, not an instance-wide key.
    # sshPrivateKeyFile = "/path/to/ssh-key";
    # sshKnownHostsFile = "/path/to/known-hosts";
  };
};
```

## Step 3: Enable Projects

1. Open the nixbot web UI as an admin
2. Enable the repository on the dashboard
3. With Maintainer permission the webhook (push + merge request events) is
   registered automatically on the next discovery cycle

## Manual webhook creation

Only needed when the token lacks Maintainer on the project (watch for the "no
maintainer permission to manage webhooks" warning):

1. Enable the project
2. On the repository page in the nixbot web UI, expand **webhook setup** and
   press **regenerate** - the secret is shown exactly once
3. In GitLab: Settings → Webhooks → Add new webhook
4. URL from step 2, Secret token from step 2
5. Trigger: **Push events** and **Merge request events**
6. Save

## Webhook declared by another tool

When a tool such as OpenTofu declares the webhook, give nixbot and the tool the
same secret token file, so nobody copies the token out of the web UI:

```nix
services.nixbot.gitlab.webhookSecretFiles = {
  "mygroup/myrepo" = "/run/secrets/nixbot-webhook-myrepo";
};
```

nixbot verifies the project's webhooks with this token, registers its own hook
with it when it has Maintainer, and offers no **regenerate**. The key must match
the project's path with namespace exactly, so update it after a rename. nixbot
reads the files when it starts: restart it after changing one. It drops trailing
whitespace, such as a final newline, so the tool must too, e.g. OpenTofu's
`trimspace(file(...))`. The webhook needs the URL and triggers of the manual
steps above.

## Notes

- Commit statuses are posted per attribute plus `nixbot/nix-eval`; use them in
  merge request approval rules / merged results pipelines.
- GitLab does not sign webhook payloads; the secret is compared against the
  `X-Gitlab-Token` header. Use HTTPS for the webhook URL.
- Access control (with OAuth login): admins manage everything; Developer access
  or higher to a project allows restart/cancel of its builds; MR authors can
  restart/cancel their own MR's builds.
