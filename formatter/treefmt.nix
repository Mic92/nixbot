{ pkgs, lib, ... }:
{
  runtimeInputs = [
    pkgs.deno
    pkgs.ruff
    pkgs.shellcheck
  ];
  settings = {
    formatter = {
      nixfmt = lib.mkIf (lib.meta.availableOn pkgs.stdenv.buildPlatform pkgs.nixfmt.compiler) {
        command = lib.getExe pkgs.nixfmt;
        includes = [ "*.nix" ];
      };
      shellcheck = {
        command = "shellcheck";
        options = [
          "-s"
          "bash"
        ];
        includes = [
          "*.sh"
          "*.envrc"
        ];
        # Vendored from hercules-ci-effects, left as upstream wrote it.
        excludes = [ "herculesCI/effects-setup-hook.sh" ];
      };
      deno = {
        command = "deno";
        options = [ "fmt" ];
        includes = [
          "*.css"
          "*.html"
          "*.js"
          "*.json"
          "*.jsonc"
          "*.jsx"
          "*.less"
          "*.markdown"
          "*.md"
          "*.sass"
          "*.scss"
          "*.ts"
          "*.tsx"
          "*.yaml"
          "*.yml"
        ];
        # deno fmt cannot parse Jinja syntax in the service's HTML templates
        # (djlint handles those) and biome owns the stylesheet.
        excludes = [
          "nixbot/nixbot/web/templates/*"
          "nixbot/nixbot/web/static/*.css"
          # Vendored third-party code stays byte-identical to upstream.
          "nixbot/nixbot/web/static/vendor/*"
        ];
      };

      # Jinja-aware HTML formatter + linter; config in nixbot/pyproject.toml.
      djlint = {
        command = lib.getExe (
          pkgs.writeShellScriptBin "djlint-fmt" ''
            ${lib.getExe pkgs.djlint} "$@" --reformat \
              --configuration nixbot/pyproject.toml --quiet
            status=$?
            # 1 means files were reformatted, which is fine for a formatter.
            [ "$status" -le 1 ] || exit "$status"
            exec ${lib.getExe pkgs.djlint} "$@" --lint \
              --configuration nixbot/pyproject.toml
          ''
        );
        includes = [ "nixbot/nixbot/web/templates/*.html" ];
      };

      biome-css = {
        command = lib.getExe (
          pkgs.writeShellScriptBin "biome-css" ''
            ${lib.getExe pkgs.biome} format --write --no-errors-on-unmatched "$@"
            exec ${lib.getExe pkgs.biome} lint --error-on-warnings --no-errors-on-unmatched "$@"
          ''
        );
        includes = [ "*.css" ];
      };
      # Lint + type-check the hand-written browser JS (deno fmt owns formatting).
      # checkJs + DOM libs come from ./deno.json; vendored code is excluded.
      deno-check = {
        command = lib.getExe (
          pkgs.writeShellScriptBin "deno-check" ''
            export DENO_DIR="''${DENO_DIR:-$(mktemp -d)}"
            ${lib.getExe pkgs.deno} lint "$@"
            exec ${lib.getExe pkgs.deno} check "$@"
          ''
        );
        includes = [ "nixbot/nixbot/web/static/*.js" ];
        excludes = [ "nixbot/nixbot/web/static/vendor/*" ];
      };
      ruff-check = {
        command = "ruff";
        options = [
          "check"
          "--fix"
        ];
        includes = [ "*.py" ];
        priority = 1;
      };
      ruff-format = {
        command = "ruff";
        options = [ "format" ];
        includes = [ "*.py" ];
        priority = 2;
      };

      # mypy checks whole packages, so the file list treefmt passes is ignored.
      mypy = lib.mkIf pkgs.stdenv.buildPlatform.isLinux {
        command = pkgs.runtimeShell;
        options = [
          "-euc"
          ''
            export PYTHONPATH=${
              pkgs.python3.pkgs.makePythonPath [
                pkgs.python3.pkgs.pydantic
                pkgs.python3.pkgs.joserfc
                pkgs.python3.pkgs.pytest
                pkgs.python3.pkgs.pytest-benchmark
                pkgs.python3.pkgs.httpx
                pkgs.python3.pkgs.fastapi
                pkgs.python3.pkgs.uvicorn
                pkgs.python3.pkgs.asyncpg
                pkgs.python3.pkgs.jinja2
                pkgs.python3.pkgs.zstandard
                pkgs.python3.pkgs.python-multipart
                pkgs.python3.pkgs.playwright
                pkgs.python3.pkgs.pyte
              ]
            }
            exec ${lib.getExe pkgs.python3.pkgs.mypy} nixbot nixbot_effects
          ''
        ];
        includes = [
          "nixbot/**/*.py"
          "nixbot_cli/**/*.py"
          "nixbot_effects/**/*.py"
        ];
      };
    };
  };
}
