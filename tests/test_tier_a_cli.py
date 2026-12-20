"""osoji claims: zero-LLM Tier A entry point."""

import json
import subprocess

import pytest
from click.testing import CliRunner

from osoji.cli import main


def _repo(temp_dir):
    (temp_dir / "package.json").write_text(json.dumps({"scripts": {"build": "tsc"}}), encoding="utf-8")
    # A real `src/`: the anchor rule only decides path claims whose first
    # segment exists in the tree, and `src/missing.ts` is the contradicted
    # path claim this module asserts on.
    (temp_dir / "src").mkdir()
    (temp_dir / "src" / "index.ts").write_text("export {}\n", encoding="utf-8")
    (temp_dir / "docs").mkdir()
    (temp_dir / "docs" / "guide.md").write_text(
        "Run `npm run build` then `npm run test:ui`. See `src/missing.ts`.\n", encoding="utf-8"
    )


def test_claims_text_reports_contradicted_and_exits_1(temp_dir):
    _repo(temp_dir)
    result = CliRunner().invoke(main, ["claims", str(temp_dir), "--no-gitignore"])
    assert result.exit_code == 1, result.output
    assert "test:ui" in result.output and "src/missing.ts" in result.output
    assert "npm run build" not in result.output  # supported claims hidden by default


def test_claims_json_all_lists_every_packet(temp_dir):
    _repo(temp_dir)
    result = CliRunner().invoke(main, ["claims", str(temp_dir), "--format", "json", "--all", "--no-gitignore"])
    data = json.loads(result.output)
    verdicts = sorted(p["verdict"] for p in data["packets"])
    assert verdicts == ["contradicted", "contradicted", "supported"]
    assert data["summary"]["contradicted"] == 2


@pytest.mark.parametrize("options", [[], ["--code"]], ids=["docs", "code"])
def test_claims_json_with_git_discovery(tmp_path, options):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("See `main.py`.\n", encoding="utf-8")
    args = ["claims", "--all", "--format", "json", *options, str(tmp_path)]
    result = CliRunner().invoke(main, args)

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["summary"]["contradicted"] == 0
    assert "Running git ls-files" in result.stderr
    assert "Git returned" in result.stderr


def test_quiet_claims_json_suppresses_git_progress(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    result = CliRunner().invoke(main, ["-q", "claims", str(tmp_path), "--format", "json"])
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["packets"] == []
    assert result.stderr == ""


def test_audit_json_with_progress_and_ignore_warning(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "lib.py").write_text("", encoding="utf-8")
    (tmp_path / "worker.py").write_text("x = 1\n", encoding="utf-8")
    result = CliRunner().invoke(main, [
        "audit", str(tmp_path), "--format", "json", "--doc-claims",
        "--junk", "--obligations", "--no-fix", "--exclude", "doc-analysis",
    ])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["passed"] is True
    assert "Checking shadow documentation" in result.stderr
    assert "Scanned" in result.stderr
    assert "matched default ignore patterns" in result.stderr
    assert "[skip] No symbols data found" in result.stderr
    assert "[skip] No CI/CD configuration files found" in result.stderr


@pytest.mark.parametrize("ignored", [False, True])
def test_claims_reports_make_manifest_not_indexed(temp_dir, ignored):
    if ignored:
        (temp_dir / "Makefile").write_text("check:\n\techo ok\n", encoding="utf-8")
        (temp_dir / ".osojiignore").write_text("Makefile\n", encoding="utf-8")
    (temp_dir / "package.json").write_text('{"scripts":{"check":"echo ok"}}', encoding="utf-8")
    (temp_dir / "README.md").write_text("Run `make check`.\n", encoding="utf-8")
    args = ["claims", str(temp_dir), "--no-gitignore", "--all"]
    result = CliRunner().invoke(main, [*args, "--format", "json"])
    assert result.exit_code == 0, result.output
    (packet,) = json.loads(result.output)["packets"]
    assert packet["claim"]["name"] == "check"
    assert packet["verdict"] == "undecidable"
    assert packet["claim"]["instruction"] is True
    assert packet["manifest_not_indexed"] is True
    assert packet["searched"] == ["**/Makefile", "**/GNUmakefile", "**/makefile"]
    assert packet["note"] == (
        "no Makefile among the indexed files (looked for Makefile, GNUmakefile, makefile). "
        "Ignored and excluded paths are not indexed, so this check cannot tell whether "
        "the command is meant for this repository."
    )

    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert f"Doc names script `check`; {packet['note']}" in result.output


def test_inline_commands_without_manifests_are_undecidable(temp_dir):
    (temp_dir / "README.md").write_text("Other projects use `npm test` and `make check`.\n", encoding="utf-8")
    result = CliRunner().invoke(main, ["claims", str(temp_dir), "--no-gitignore", "--all", "--format", "json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["summary"]["contradicted"] == 0
    assert [p["claim"]["name"] for p in data["packets"]] == ["test", "check"]
    assert all(p["verdict"] == "undecidable" and p["manifest_not_indexed"] and p["claim"]["instruction"]
               for p in data["packets"])


def test_claims_clean_repo_exits_0(temp_dir):
    (temp_dir / "package.json").write_text(json.dumps({"scripts": {"build": "tsc"}}), encoding="utf-8")
    (temp_dir / "README.md").write_text("Run `npm run build`.\n", encoding="utf-8")
    result = CliRunner().invoke(main, ["claims", str(temp_dir), "--no-gitignore"])
    assert result.exit_code == 0, result.output


def test_audit_verifies_doc_claims_only_with_the_flag(temp_dir):
    _repo(temp_dir)
    excluded = ["--exclude", "shadow,doc-analysis,debris", "--no-gitignore"]

    default = CliRunner().invoke(main, ["audit", str(temp_dir), *excluded])
    assert "test:ui" not in default.output, default.output

    opted_in = CliRunner().invoke(main, ["audit", str(temp_dir), "--doc-claims", *excluded])
    assert opted_in.exit_code == 1, opted_in.output
    assert "test:ui" in opted_in.output
