"""Evaluating a flake's effects can fetch: a flake with `inputs.self.lfs`
has nix download its own Git LFS objects. nix's downloader authenticates
from its netrc-file, so evaluation is handed the run's netrc."""

from __future__ import annotations

import base64
import hashlib
import http.server
import secrets
import threading
from typing import TYPE_CHECKING

import pytest

from nixbot_effects.errors import EffectError
from nixbot_effects.eval import list_effects
from nixbot_effects.options import EffectsOptions
from nixbot_effects.tests.support import init_repo

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

FLAKE_NIX = """\
{
  outputs = _: {
    herculesCI = _: {
      onPush.default.outputs.effects = builtins.seq
        (builtins.fetchurl { url = "@URL@"; sha256 = "@HASH@"; })
        { hello.effectScript = "true"; };
    };
  };
}
"""


@pytest.fixture
def private_file() -> Iterator[tuple[str, bytes]]:
    """A URL that serves its bytes only with Basic credentials u:p, and
    those bytes, fresh per test so nix's cache cannot answer for it."""
    body = secrets.token_bytes(32)
    expected = "Basic " + base64.b64encode(b"u:p").decode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/blob", body
    finally:
        server.shutdown()


def _flake(tmp_path: Path, url: str, body: bytes) -> EffectsOptions:
    flake = FLAKE_NIX.replace("@URL@", url).replace(
        "@HASH@", hashlib.sha256(body).hexdigest()
    )
    repo, rev = init_repo(tmp_path, {"flake.nix": flake})
    return EffectsOptions(path=repo, rev=rev)


async def test_evaluation_fetches_with_the_runs_netrc(
    tmp_path: Path, private_file: tuple[str, bytes]
) -> None:
    url, body = private_file
    opts = _flake(tmp_path, url, body)
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login u password p\n")
    opts.netrc_file = netrc

    assert list(await list_effects(opts)) == ["default.hello"]


async def test_without_a_netrc_the_fetch_is_refused(
    tmp_path: Path, private_file: tuple[str, bytes]
) -> None:
    url, body = private_file

    with pytest.raises(EffectError, match="401"):
        await list_effects(_flake(tmp_path, url, body))
