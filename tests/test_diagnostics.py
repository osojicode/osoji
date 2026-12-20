"""Audit progress, skips and analyzer failures belong on stderr."""

from unittest.mock import AsyncMock, patch

import pytest

from osoji import audit, deadcode, deadparam, doc_analysis, junk_cicd, junk_deps, junk_orphan, plumbing
from osoji.config import Config


@pytest.fixture
def config(tmp_path):
    return Config(root_path=tmp_path, respect_gitignore=False)


@pytest.fixture
def provider():
    mock = AsyncMock()
    mock.complete.side_effect = RuntimeError("offline")
    return mock


def _assert_diagnostics(capsys, *messages):
    captured = capsys.readouterr()
    assert captured.out == ""
    for message in messages:
        assert message in captured.err


@pytest.mark.parametrize("make_progress", [audit._make_progress_default, audit._make_progress_verbose])
def test_audit_progress(config, capsys, make_progress):
    make_progress(config)(1, 1, config.root_path / "main.py", "ok")
    _assert_diagnostics(capsys, "[ok]", "main.py")


@pytest.mark.parametrize(("analyzer", "message"), [
    (deadcode.DeadCodeAnalyzer(), "No symbols data"),
    (junk_orphan.OrphanedFilesAnalyzer(), "No symbols data"),
    (junk_cicd.DeadCICDAnalyzer(), "No CI/CD configuration"),
])
def test_analyzer_skips(config, capsys, analyzer, message):
    analyzer.analyze(config)
    _assert_diagnostics(capsys, "[skip]", message)


@pytest.mark.asyncio
@pytest.mark.parametrize(("detect", "message"), [
    (deadparam.detect_dead_params_async, "0 optional parameter(s)"),
    (plumbing.detect_dead_plumbing_async, "No schema files"),
    (junk_cicd.detect_dead_cicd_async, "No CI/CD configuration"),
    (junk_deps.detect_dead_deps_async, "No manifest files"),
    (junk_orphan.detect_orphaned_files_async, "No symbols data"),
])
async def test_empty_analyzers(config, capsys, provider, detect, message):
    await detect(provider, config)
    provider.complete.assert_not_called()
    _assert_diagnostics(capsys, message)


@pytest.mark.asyncio
async def test_doc_analysis_diagnostics(config, capsys, provider):
    (config.root_path / "README.md").write_text("Hello", encoding="utf-8")
    await doc_analysis.analyze_docs_async(provider, config)
    _assert_diagnostics(capsys, "[skip] No shadow docs")

    config.shadow_root.mkdir(parents=True)
    with patch.object(doc_analysis, "_triage_doc_findings", side_effect=RuntimeError("offline")):
        await doc_analysis.analyze_docs_async(provider, config)
    _assert_diagnostics(capsys, "[error]", "README.md", "[warn] doc triage failed")


@pytest.mark.asyncio
async def test_plumbing_and_triage_diagnostics(config, capsys, provider):
    (config.root_path / "schema.py").write_text("timeout = 10\n", encoding="utf-8")
    field = plumbing.ConfigObligation("schema.py", "timeout", "Settings", 1, 1, "limit", "stop")
    with patch.object(plumbing, "load_files_by_role", return_value=["schema.py"]):
        await plumbing.detect_dead_plumbing_async(provider, config)
        _assert_diagnostics(capsys, "1 schema file", "[error] extracting", "No obligation-bearing")

        with patch.object(plumbing, "extract_obligations_async", return_value=([field], 0, 0)):
            await plumbing.detect_dead_plumbing_async(provider, config)
        _assert_diagnostics(capsys, "1 obligation-bearing field", "[error] triage chunk failed")


@pytest.mark.asyncio
async def test_cicd_diagnostics(config, capsys, provider):
    (config.root_path / "Jenkinsfile").write_text("pipeline {}", encoding="utf-8")
    await junk_cicd.detect_dead_cicd_async(provider, config)
    _assert_diagnostics(capsys, "1 CI/CD file", "[warn] LLM CI/CD parsing failed", "No CI/CD elements")

    job = junk_cicd.CICDElement("Jenkinsfile", "stage", "build", 1, 1)
    with patch.object(junk_cicd, "_parse_cicd_via_llm", return_value=([job], 0, 0)):
        await junk_cicd.detect_dead_cicd_async(provider, config)
    _assert_diagnostics(capsys, "LLM parsed", "1 CI/CD element", "0 element(s) with missing path")


@pytest.mark.asyncio
async def test_dependency_diagnostics(config, capsys, provider):
    manifest = config.root_path / "requirements.txt"
    manifest.touch()
    await junk_deps.detect_dead_deps_async(provider, config)
    _assert_diagnostics(capsys, "1 manifest file", "No dependencies")

    manifest.write_text("unused-example\n", encoding="utf-8")
    await junk_deps.detect_dead_deps_async(provider, config)
    _assert_diagnostics(
        capsys, "1 dependency", "import resolution failed", "zero-import candidate",
        "classification failed", "genuine candidate",
    )

    with patch.object(junk_deps, "_resolve_import_names_batch_async", return_value=({}, 0, 0)):
        await junk_deps.detect_dead_deps_async(provider, config)
    _assert_diagnostics(capsys, "LLM resolved import names")


@pytest.mark.asyncio
async def test_orphan_diagnostics(config, capsys, provider, monkeypatch):
    symbols = {"app.py": [], "lib.py": []}
    monkeypatch.setattr(junk_orphan, "load_all_symbols", lambda config: symbols)
    await junk_orphan.detect_orphaned_files_async(provider, config)
    _assert_diagnostics(
        capsys, "Built import graph", "entry point identification failed",
        "Heuristic identified", "No entry points identified",
    )

    entries = AsyncMock(return_value={"app.py"})
    monkeypatch.setattr(junk_orphan, "_identify_entry_points_async", entries)
    await junk_orphan.detect_orphaned_files_async(provider, config)
    _assert_diagnostics(capsys, "1 entry point", "import-edge BFS", "relationship identification failed")

    edges = AsyncMock(return_value=[("app.py", "lib.py")])
    monkeypatch.setattr(junk_orphan, "_identify_relationships_async", edges)
    await junk_orphan.detect_orphaned_files_async(provider, config)
    _assert_diagnostics(capsys, "1 semantic relationship", "semantic-edge BFS")
