"""Tests for scripts/license_scan.py: the dependency license gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import license_scan as ls  # noqa: E402

POLICY = ls.Policy(
    allow=["MIT", "Apache-2.0", "BSD-3-Clause", "MPL-2.0"],
    overrides={
        "Vague_Pkg": {
            "version": "1.0",
            "declared": "BSD License",
            "license": "BSD-3-Clause",
            "reason": "read the license file",
        }
    },
    notes={"noted": "bundles a thing"},
)


def pkg(name: str = "demo", version: str = "1.0", **fields) -> dict:
    base = {
        "name": name,
        "version": version,
        "license_expression": None,
        "license": None,
        "classifiers": [],
        "license_files": ["LICENSE"],
        "binaries": [],
        "vendored_libraries": [],
    }
    base.update(fields)
    return base


# --- lock files -----------------------------------------------------------


def test_parse_lock_reads_pins_markers_and_normalises_names():
    text = (
        "# comment\n"
        "Typing_Extensions==4.16.0 ; python_full_version < '3.13' \\\n"
        "    --hash=sha256:abc\n"
        "colorama==0.4.6 ; sys_platform == 'win32' \\\n"
        "    --hash=sha256:def\n"
        "click==8.4.2 \\\n"
        "    # via osojicode\n"
    )
    assert ls.parse_lock(text) == {
        ("typing-extensions", "4.16.0"),
        ("colorama", "0.4.6"),
        ("click", "8.4.2"),
    }


def test_parse_lock_keeps_both_versions_of_a_name_pinned_twice():
    text = "foo==1.0 ; python_version >= '3.12'\nfoo==2.0 ; python_version < '3.12'\n"
    assert ls.parse_lock(text) == {("foo", "1.0"), ("foo", "2.0")}


# --- SPDX expressions -----------------------------------------------------


@pytest.mark.parametrize(
    "expression, allowed",
    [
        ("MIT", True),
        ("mit", True),
        ("GPL-3.0-only", False),
        ("MIT OR GPL-3.0-only", True),
        ("MIT AND GPL-3.0-only", False),
        ("MPL-2.0 AND MIT", True),
        ("(MIT OR GPL-2.0-only) AND Apache-2.0", True),
        ("(MIT AND GPL-2.0-only) OR LGPL-3.0-only", False),
        ("GPL-3.0-or-later WITH GCC-exception-3.1", False),
        ("MIT WITH Made-Up-exception", False),  # an exception must be allowed by name
        ("Apache-2.0+", True),
        ("GPL-3.0+", False),
    ],
)
def test_is_allowed(expression, allowed):
    assert ls.is_allowed(ls.parse_expression(expression), POLICY.allow) is allowed


def test_with_exception_is_allowed_only_when_listed_in_full():
    allow = frozenset({"apache-2.0 with llvm-exception"})
    assert ls.is_allowed(ls.parse_expression("Apache-2.0 WITH LLVM-exception"), allow)
    assert not ls.is_allowed(ls.parse_expression("Apache-2.0"), allow)


@pytest.mark.parametrize("bad", ["", "MIT OR", "(MIT", "MIT)", "AND MIT", "MIT WITH", "MIT / BSD"])
def test_parse_expression_rejects_malformed(bad):
    with pytest.raises(ls.LicenseParseError):
        ls.parse_expression(bad)


def test_expression_round_trip_keeps_grouping():
    tree = ls.parse_expression("(MIT OR Apache-2.0) AND BSD-3-Clause")
    assert ls.format_expression(tree) == "(MIT OR Apache-2.0) AND BSD-3-Clause"
    assert ls.expression_ids(tree) == ["MIT", "Apache-2.0", "BSD-3-Clause"]


# --- resolving one package ------------------------------------------------


def test_license_expression_wins_over_other_fields():
    result = ls.resolve(
        pkg(license_expression="MIT", license="GPL",
            classifiers=["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]),
        POLICY,
    )
    assert (result["status"], result["expression"], result["source"]) == (
        "allowed", "MIT", "license-expression")


def test_free_text_field_alias_resolves():
    result = ls.resolve(pkg(license="Apache 2.0"), POLICY)
    assert (result["status"], result["expression"]) == ("allowed", "Apache-2.0")


def test_field_or_expression_beats_and_of_classifiers():
    result = ls.resolve(
        pkg(license="MIT OR Apache-2.0",
            classifiers=["License :: OSI Approved :: MIT License",
                         "License :: OSI Approved :: Apache Software License"]),
        POLICY,
    )
    assert result["expression"] == "MIT OR Apache-2.0"


def test_classifier_resolves_when_there_is_no_license_field():
    for field in (None, "", "UNKNOWN"):
        result = ls.resolve(
            pkg(license=field, classifiers=["License :: OSI Approved :: MIT License"]), POLICY)
        assert (result["status"], result["source"]) == ("allowed", "classifier")


def test_family_classifier_is_accepted_beside_a_specific_field():
    result = ls.resolve(
        pkg(license="BSD-3-Clause", classifiers=["License :: OSI Approved :: BSD License"]), POLICY)
    assert (result["status"], result["expression"]) == ("allowed", "BSD-3-Clause")


def test_several_classifiers_are_read_as_and():
    result = ls.resolve(
        pkg(classifiers=["License :: OSI Approved :: MIT License",
                         "License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]),
        POLICY,
    )
    assert result["status"] == "not-allowed"
    assert "GPL-3.0-only" in result["detail"]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"license": "BSD", "classifiers": ["License :: OSI Approved :: BSD License"]},
        {"license": "Proprietary"},
        {"license": "see LICENSE file"},
        {"classifiers": ["License :: Other/Proprietary License"]},
        {"license_expression": "MIT OR"},
        # A clear statement never outvotes an unclear or conflicting one.
        {"license": "MIT",
         "classifiers": ["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]},
        {"license": "GPL", "classifiers": ["License :: OSI Approved :: MIT License"]},
        {"license": "Proprietary", "classifiers": ["License :: OSI Approved :: MIT License"]},
        {"license": "Dual MIT/GPL", "classifiers": ["License :: OSI Approved :: MIT License"]},
        {"license": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n",
         "classifiers": ["License :: OSI Approved :: MIT License"]},
        {"license": "x" * 500, "classifiers": ["License :: OSI Approved :: MIT License"]},
        {"classifiers": ["License :: OSI Approved :: MIT License",
                         "License :: Other/Proprietary License"]},
        {"license": "MIT", "classifiers": ["License :: OSI Approved :: MIT License",
                                           "License :: OSI Approved :: Apache Software License"]},
        {"license": "MIT", "classifiers": ["License :: OSI Approved :: BSD License"]},
    ],
)
def test_missing_or_vague_license_is_unknown(fields):
    result = ls.resolve(pkg(**fields), POLICY)
    assert result["status"] == "unknown"
    assert result["expression"] is None
    assert result["detail"]


def test_known_but_disallowed_free_text_is_not_allowed_rather_than_unknown():
    result = ls.resolve(pkg(license="GPL-3.0-or-later"), POLICY)
    assert result["status"] == "not-allowed"


def test_override_fills_in_for_the_reviewed_version_and_statement_only():
    reviewed = pkg("vague-pkg", classifiers=["License :: OSI Approved :: BSD License"])
    result = ls.resolve(reviewed, POLICY)
    assert (result["status"], result["source"], result["expression"]) == (
        "allowed", "override", "BSD-3-Clause")

    upgraded = pkg("vague-pkg", "2.0", classifiers=["License :: OSI Approved :: BSD License"])
    result = ls.resolve(upgraded, POLICY)
    assert result["status"] == "unknown"
    assert "recorded for version 1.0" in result["detail"]

    reworded = pkg("vague-pkg", license="BSD", classifiers=["License :: OSI Approved :: BSD License"])
    result = ls.resolve(reworded, POLICY)
    assert result["status"] == "unknown"
    assert "different statement" in result["detail"]


def test_override_is_bound_to_the_version_when_the_field_is_long_text():
    relicensed = pkg("vague-pkg", license="GNU GENERAL PUBLIC LICENSE\nVersion 3\n",
                     classifiers=["License :: OSI Approved :: BSD License"])
    # The long field is not part of the short statement, so the statement
    # still matches; the version is what the override is bound to.
    assert ls.resolve(relicensed, POLICY)["source"] == "override"
    relicensed["version"] = "1.1"
    assert ls.resolve(relicensed, POLICY)["status"] == "unknown"


def test_override_never_replaces_a_clearly_stated_license():
    policy = ls.Policy(
        allow=["MIT"],
        overrides={"clear": {"version": "1.0", "declared": "GPL-3.0-only",
                             "license": "MIT", "reason": "wishful"}},
    )
    result = ls.resolve(pkg("clear", license_expression="GPL-3.0-only"), policy)
    assert (result["status"], result["source"]) == ("not-allowed", "license-expression")


# --- scopes and the report ------------------------------------------------


def collection(scope: str, packages: list[dict], *, platform: str = "Linux",
               lock: str | None = None, exclude_lock: str | None = None,
               ecosystem: str = "pypi", allow_empty: bool = False) -> dict:
    return {"scope": scope, "title": scope.title(), "ecosystem": ecosystem, "lock": lock,
            "exclude_lock": exclude_lock, "allow_empty": allow_empty, "platform": platform,
            "python": "3.11.0", "packages": packages}


def test_scope_merges_platforms_and_covers_every_pin(temp_dir):
    (temp_dir / "req.lock").write_text(
        "click==8.4.2\ncolorama==0.4.6 ; sys_platform == 'win32'\n", encoding="utf-8")
    linux = collection("runtime", [pkg("click", "8.4.2", license_expression="MIT"),
                                   pkg("pip", "25.0", license_expression="MIT")],
                       lock="req.lock")
    windows = collection("runtime", [pkg("click", "8.4.2", license_expression="MIT",
                                         binaries=["click/_speed.pyd"]),
                                     pkg("colorama", "0.4.6", license_expression="BSD-3-Clause")],
                         platform="Windows", lock="req.lock")
    (scope,) = ls.build_scopes([linux, windows], temp_dir, POLICY)
    assert scope["problems"] == []
    assert (scope["pins"], scope["pins_covered"]) == (2, 2)
    click = next(p for p in scope["packages"] if p["name"] == "click")
    assert click["platforms"] == ["Linux", "Windows"]
    assert click["binaries"] == ["click/_speed.pyd"]
    assert [p["name"] for p in scope["packages"]] == ["click", "colorama"]  # pip is the installer


def test_scope_reports_unscanned_pin_wrong_version_and_unpinned_package(temp_dir):
    (temp_dir / "req.lock").write_text(
        "click==8.4.2\ncolorama==0.4.6\nidna==3.18\n", encoding="utf-8")
    linux = collection("runtime", [pkg("click", "8.4.2", license_expression="MIT"),
                                   pkg("idna", "3.17", license_expression="MIT"),
                                   pkg("stray", "1.0", license_expression="MIT")],
                       lock="req.lock")
    (scope,) = ls.build_scopes([linux], temp_dir, POLICY)
    text = "\n".join(scope["problems"])
    assert "not scanned: colorama==0.4.6" in text
    assert "not scanned: idna==3.18" in text
    assert "a version req.lock does not pin: idna 3.17" in text
    assert "not pinned in req.lock: stray 1.0" in text
    assert scope["pins_covered"] == 1


def test_scope_reports_the_unscanned_half_of_a_name_pinned_twice(temp_dir):
    (temp_dir / "req.lock").write_text("foo==1.0\nfoo==2.0\n", encoding="utf-8")
    linux = collection("runtime", [pkg("foo", "2.0", license_expression="MIT")], lock="req.lock")
    (scope,) = ls.build_scopes([linux], temp_dir, POLICY)
    assert scope["problems"] == ["pinned in req.lock but not scanned: foo==1.0"]
    assert (scope["pins"], scope["pins_covered"]) == (2, 1)


def registry(name: str, version: str, **fields) -> dict:
    """A lock entry for a package that comes from the npm registry."""
    return {"version": version, "integrity": "sha512-AAAA",
            "resolved": f"https://registry.npmjs.org/{name}/-/{name.split('/')[-1]}-{version}.tgz",
            **fields}


def npm_lock(packages: dict[str, dict]) -> str:
    return json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "root"}, **packages}})


def test_parse_npm_lock_reads_nested_scoped_aliased_and_optional_entries():
    pins, optional, problems = ls.parse_npm_lock(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/@scope/pkg": registry("@scope/pkg", "2.0.0"),
        "node_modules/top/node_modules/nested": registry("nested", "0.1.0"),
        "node_modules/alias": {**registry("real-name", "3.0.0"), "name": "real-name"},
        "node_modules/native-win": registry("native-win", "4.0.0", optional=True),
        "node_modules/native-mac": registry("native-mac", "4.0.0", optional=True),
        "node_modules/both-ways": registry("both-ways", "5.0.0"),
        "node_modules/top/node_modules/both-ways": registry("both-ways", "5.0.0", optional=True),
    }))
    assert problems == []
    assert optional == {("native-win", "4.0.0"), ("native-mac", "4.0.0")}
    assert pins - optional == {("top", "1.0.0"), ("@scope/pkg", "2.0.0"), ("nested", "0.1.0"),
                               ("real-name", "3.0.0"), ("both-ways", "5.0.0")}
    assert optional <= pins  # an optional pin is still a pin


def test_parse_npm_lock_pins_everything_a_full_install_has():
    pins, optional, problems = ls.parse_npm_lock(npm_lock({
        "node_modules/dev-tool": registry("dev-tool", "1.0.0", dev=True),
        "node_modules/dev-or-optional": registry("dev-or-optional", "1.0.0", devOptional=True),
        "node_modules/peer-dep": registry("peer-dep", "1.0.0", peer=True),
        "node_modules/top/node_modules/bundled": {"version": "1.0.0", "inBundle": True},
    }))
    assert pins == {("dev-tool", "1.0.0"), ("dev-or-optional", "1.0.0"),
                    ("peer-dep", "1.0.0"), ("bundled", "1.0.0")}
    assert optional == set()
    (problem,) = problems  # there is no entry for top
    assert problem.startswith("node_modules/top/node_modules/bundled is marked as bundled but is not")

    _, _, problems = ls.parse_npm_lock(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/top/node_modules/bundled": {"version": "1.0.0", "inBundle": True},
        # npm bundles some packages under another name.
        "node_modules/top/node_modules/b-cjs": {"name": "b", "version": "2.0.0", "inBundle": True},
        "node_modules/top/node_modules/@s/c": {"version": "3.0.0-rc.1", "inBundle": True},
        "node_modules/top/node_modules/bundled/node_modules/deep": {"version": "1.0.0", "inBundle": True},
        # A project's own bundled dependency keeps its registry address.
        "node_modules/own": registry("own", "1.0.0", inBundle=True),
    }))
    assert problems == []  # a bundled package has no address of its own


@pytest.mark.parametrize("key, entry", [
    # Not nested: nothing bundles it.
    ("node_modules/loose", {"version": "1.0.0", "inBundle": True}),
    # Nested under the project itself, or under a link to a local directory.
    ("/node_modules/b", {"version": "1.0.0", "inBundle": True}),
    ("packages/local/node_modules/b", {"version": "1.0.0", "inBundle": True}),
    ("node_modules/linked/node_modules/b", {"version": "1.0.0", "inBundle": True}),
    # Not a version number: npm would fetch from there.
    ("node_modules/top/node_modules/b", {"version": "file:evil.tgz", "inBundle": True}),
    ("node_modules/top/node_modules/b", {"version": "https://example.org/b.tgz", "inBundle": True}),
    ("node_modules/top/node_modules/b", {"version": "github:someone/b", "inBundle": True}),
])
def test_parse_npm_lock_does_not_take_bundled_on_trust(key, entry):
    _, _, problems = ls.parse_npm_lock(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "packages/local": {"version": "1.0.0"},
        "node_modules/linked": {"resolved": "packages/local", "link": True},
        key: entry,
    }))
    (problem,) = problems
    assert problem.startswith(f"{key} is marked as bundled but is not a plain entry")


def test_parse_npm_lock_holds_a_bundled_entry_with_an_address_to_the_registry_rule():
    _, _, problems = ls.parse_npm_lock(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/top/node_modules/b": {"version": "1.0.0", "inBundle": True,
                                            "resolved": "https://example.org/b.tgz"},
    }))
    (problem,) = problems
    assert "node_modules/top/node_modules/b is not resolved from the npm registry as b 1.0.0" in problem


@pytest.mark.parametrize("entry, expected", [
    # Another package's tarball under this package's name.
    ({"name": "top", "version": "1.0.0", "integrity": "sha512-AAAA",
      "resolved": "https://registry.npmjs.org/evil/-/evil-1.0.0.tgz"},
     "node_modules/x is not resolved from the npm registry as top 1.0.0"),
    ({"version": "1.0.0", "integrity": "sha512-AAAA",
      "resolved": "https://registry.npmjs.org/x/-/x-1.0.1.tgz"},
     "node_modules/x is not resolved from the npm registry as x 1.0.0"),
    ({"version": "1.0.0", "integrity": "sha512-AAAA",
      "resolved": "https://registry.example.org/x/-/x-1.0.0.tgz"},
     "is not resolved from the npm registry"),
    ({"version": "1.0.0", "integrity": "sha512-AAAA",
      "resolved": "git+ssh://git@example.org/x.git#abc"}, "is not resolved from the npm registry"),
    ({"version": "1.0.0", "integrity": "sha512-AAAA"}, "(resolved: nothing)"),
    ({"version": "1.0.0", "resolved": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"},
     "node_modules/x has no integrity hash"),
    ({"resolved": "https://registry.npmjs.org/x/-/x-1.0.0.tgz", "integrity": "sha512-AAAA"},
     "node_modules/x has no version"),
])
def test_parse_npm_lock_reports_an_entry_that_is_not_the_registry_package_it_names(entry, expected):
    _, _, problems = ls.parse_npm_lock(npm_lock({"node_modules/x": entry}))
    (problem,) = problems
    assert expected in problem


def test_parse_npm_lock_rejects_a_lock_without_a_packages_table():
    with pytest.raises(SystemExit, match="packages"):
        ls.parse_npm_lock(json.dumps({"lockfileVersion": 1, "dependencies": {}}))


def test_npm_lock_entry_cannot_hide_behind_an_installed_package_of_the_same_name(temp_dir):
    (temp_dir / "package-lock.json").write_text(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/other": {"name": "top", "version": "1.0.0", "optional": True,
                               "integrity": "sha512-AAAA",
                               "resolved": "https://registry.npmjs.org/other/-/other-1.0.0.tgz"},
    }), encoding="utf-8")
    part = collection("npm", [pkg("top", "1.0.0", license_expression="MIT")],
                      lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([part], temp_dir, POLICY)
    assert scope["problems"] == [
        "package-lock.json: node_modules/other is not resolved from the npm registry as top 1.0.0 "
        "(resolved: https://registry.npmjs.org/other/-/other-1.0.0.tgz)"]


def test_npm_scope_covers_every_pin_of_its_lock(temp_dir):
    (temp_dir / "package-lock.json").write_text(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/top/node_modules/dep": registry("dep", "0.1.0"),
        "node_modules/native-win": registry("native-win", "4.0.0", optional=True, license="MIT"),
    }), encoding="utf-8")
    part = collection("npm", [pkg("top", "1.0.0", license_expression="MIT"),
                              pkg("dep", "0.1.0", license_expression="MIT")],
                      lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([part], temp_dir, POLICY)
    # The optional pin was not installed. What the lock says about its license
    # is not evidence: the pin is unscanned, and the scope fails.
    assert (scope["pins"], scope["pins_covered"]) == (3, 2)
    expected = [
        "pinned in package-lock.json but not scanned: native-win==4.0.0",
        "optional in package-lock.json and installed on no scanned platform, so the license "
        "was not read: native-win==4.0.0",
    ]
    assert scope["problems"] == expected
    assert [p["name"] for p in scope["packages"]] == ["dep", "top"]

    # A second platform that does not install it either changes nothing, and
    # neither does another version of the same name.
    mac = collection("npm", part["packages"] + [pkg("native-win", "3.9.9", license_expression="MIT")],
                     platform="Darwin", lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([part, mac], temp_dir, POLICY)
    assert scope["problems"] == expected + [
        "installed at a version package-lock.json does not pin: native-win 3.9.9"]

    windows = collection("npm", [pkg("native-win", "4.0.0", license_expression="MIT")],
                         platform="Windows", lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([part, windows], temp_dir, POLICY)
    assert scope["problems"] == []  # installed on one scanned platform is enough
    assert (scope["pins"], scope["pins_covered"]) == (3, 3)

    with_optional = collection("npm", part["packages"] + [pkg("native-win", "4.0.0",
                                                               license_expression="MIT")],
                               lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([with_optional], temp_dir, POLICY)
    assert scope["problems"] == []
    assert (scope["pins"], scope["pins_covered"]) == (3, 3)
    native = next(p for p in scope["packages"] if p["name"] == "native-win")
    assert native["platforms"] == ["Linux"]


def test_npm_scope_reports_what_differs_from_its_lock(temp_dir):
    (temp_dir / "package-lock.json").write_text(npm_lock({
        "node_modules/top": registry("top", "1.0.0"),
        "node_modules/dep": registry("dep", "0.1.0"),
    }), encoding="utf-8")
    part = collection("npm", [pkg("top", "1.0.1", license_expression="MIT"),
                              pkg("stray", "9.9.9", license_expression="MIT")],
                      lock="package-lock.json", ecosystem="npm")
    (scope,) = ls.build_scopes([part], temp_dir, POLICY)
    text = "\n".join(scope["problems"])
    assert "not scanned: top==1.0.0" in text
    assert "not scanned: dep==0.1.0" in text
    assert "a version package-lock.json does not pin: top 1.0.1" in text
    assert "a version package-lock.json does not pin: stray 9.9.9" in text
    assert (scope["pins"], scope["pins_covered"]) == (2, 0)


def test_collect_npm_records_the_lock_and_the_report_checks_it(temp_dir, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for name in ("top", "stray"):
        directory = temp_dir / "tree" / "node_modules" / name
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(
            json.dumps({"name": name, "version": "1.0.0", "license": "MIT"}), encoding="utf-8")
    (temp_dir / "package-lock.json").write_text(
        npm_lock({"node_modules/top": registry("top", "1.0.0")}), encoding="utf-8")
    (temp_dir / "policy.toml").write_text('allow = ["MIT"]\n', encoding="utf-8")
    out = temp_dir / "in" / "npm.json"

    assert ls.main(["collect-npm", "--scope", "npm", "--title", "Npm", "--root", str(temp_dir / "tree"),
                    "--lock", "package-lock.json", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["lock"] == "package-lock.json"

    report = temp_dir / "report.md"
    code = ls.main(["report", "--policy", str(temp_dir / "policy.toml"), "--inputs", str(temp_dir / "in"),
                    "--repo", str(temp_dir), "--require-scope", "npm", "--markdown", str(report)])
    assert code == 1
    text = report.read_text(encoding="utf-8")
    assert "a version package-lock.json does not pin: stray 1.0.0" in text
    assert "| 1 of 1 |" in text


def test_installer_is_part_of_a_scope_only_when_the_lock_pins_it(temp_dir):
    (temp_dir / "tools.lock").write_text("pip==26.2.1\n", encoding="utf-8")
    (temp_dir / "plain.lock").write_text("click==8.4.2\n", encoding="utf-8")
    pinned = collection("tools", [pkg("pip", "26.2.1", license_expression="MIT")], lock="tools.lock")
    seeded = collection("runtime", [pkg("click", "8.4.2", license_expression="MIT"),
                                    pkg("pip", "24.0", license_expression="MIT"),
                                    pkg("setuptools", "79.0.1", license_expression="MIT")],
                        lock="plain.lock")
    tools, runtime = ls.build_scopes([pinned, seeded], temp_dir, POLICY)
    assert [p["name"] for p in tools["packages"]] == ["pip"] and tools["problems"] == []
    assert [p["name"] for p in runtime["packages"]] == ["click"]
    assert runtime["problems"] == ["installed but not pinned in plain.lock: setuptools 79.0.1 (Linux)"]


def test_locked_scope_with_no_packages_fails_and_an_optional_one_may_be_empty(temp_dir):
    (temp_dir / "req.lock").write_text("click==8.4.2\n", encoding="utf-8")
    locked = collection("runtime", [], lock="req.lock")
    nothing = collection("npm", [], ecosystem="npm")
    optional = collection("extras", [pkg("click", "8.4.2", license_expression="MIT")],
                          exclude_lock="req.lock", allow_empty=True)
    runtime, npm, extras = ls.build_scopes([locked, nothing, optional], temp_dir, POLICY)
    assert "no packages were scanned" in runtime["problems"]
    assert npm["problems"] == ["no packages were scanned"]
    assert extras["packages"] == [] and extras["problems"] == []


def test_unlocked_scope_drops_packages_that_belong_to_the_excluded_lock(temp_dir):
    (temp_dir / "req.lock").write_text("requests==2.33.1\n", encoding="utf-8")
    extras = collection("extras", [pkg("requests", "2.33.1", license_expression="Apache-2.0"),
                                   pkg("pip", "25.0", license_expression="MIT"),
                                   pkg("detect-secrets", "1.5.0", license_expression="Apache-2.0")],
                        exclude_lock="req.lock")
    (scope,) = ls.build_scopes([extras], temp_dir, POLICY)
    assert [p["name"] for p in scope["packages"]] == ["detect-secrets"]
    assert scope["pins"] is None
    assert scope["problems"] == []


def test_unlocked_scope_keeps_and_reports_a_locked_package_it_replaced(temp_dir):
    (temp_dir / "req.lock").write_text("requests==2.33.1\n", encoding="utf-8")
    extras = collection("extras", [pkg("requests", "3.0", license_expression="GPL-3.0-only"),
                                   pkg("setuptools", "80.0", license_expression="MIT")],
                        exclude_lock="req.lock")
    (scope,) = ls.build_scopes([extras], temp_dir, POLICY)
    assert [p["name"] for p in scope["packages"]] == ["requests", "setuptools"]
    text = "\n".join(scope["problems"])
    assert "changed a package pinned in req.lock: requests 3.0" in text
    assert "requests 3.0: not-allowed" in text


def run_report(temp_dir: Path, collections: list[dict], required: list[str],
               base_policy: str | None = None) -> tuple[int, str, dict]:
    inputs = temp_dir / "inputs"
    inputs.mkdir()
    for index, item in enumerate(collections):
        (inputs / f"{index}.json").write_text(json.dumps(item), encoding="utf-8")
    policy = temp_dir / "policy.toml"
    policy.write_text(
        'allow = ["MIT", "MPL-2.0"]\n'
        '[overrides.vague]\nversion = "1.0"\ndeclared = "BSD License"\nlicense = "MIT"\nreason = "r"\n'
        '[overrides.gone]\nversion = "1.0"\ndeclared = "x"\nlicense = "MIT"\nreason = "r"\n'
        '[notes]\nbundler = "bundles a compiler"\n',
        encoding="utf-8",
    )
    argv = ["report", "--policy", str(policy), "--inputs", str(inputs), "--repo", str(temp_dir),
            "--markdown", str(temp_dir / "out.md"), "--json", str(temp_dir / "out.json")]
    for scope in required:
        argv += ["--require-scope", scope]
    if base_policy is not None:
        (temp_dir / "base.toml").write_text(base_policy, encoding="utf-8")
        argv += ["--base-policy", str(temp_dir / "base.toml")]
    code = ls.main(argv)
    return (code, (temp_dir / "out.md").read_text(encoding="utf-8"),
            json.loads((temp_dir / "out.json").read_text(encoding="utf-8")))


def test_report_passes_and_describes_what_it_found(temp_dir, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    packages = [
        pkg("plain", license_expression="MIT"),
        pkg("weak", license_expression="MPL-2.0"),
        pkg("vague", classifiers=["License :: OSI Approved :: BSD License"]),
        pkg("bundler", license_expression="MIT"),
        pkg("native", license_expression="MIT", binaries=["native/_x.so"],
            vendored_libraries=["native.libs/libz-1.so"]),
    ]
    code, markdown, data = run_report(temp_dir, [collection("npm", packages, ecosystem="npm")], ["npm"])
    assert code == 0
    assert data["problems"] == []
    assert "**Result: PASS**" in markdown
    assert "weak 1.0: `MPL-2.0`, weak" in markdown
    assert "the package declares `BSD License`; recorded as `MIT`" in markdown
    assert "no longer apply" in markdown and "gone" in markdown
    assert "| bundler 1.0 | npm | 0 | - | bundles a compiler |" in markdown
    assert "| native 1.0 | npm | 1 | libz-1.so | - |" in markdown


@pytest.mark.parametrize(
    "bad, expected",
    [
        (pkg("nolicense"), "unknown"),
        (pkg("copyleft", license_expression="GPL-3.0-only"), "not-allowed"),
    ],
)
def test_report_fails_on_unknown_and_disallowed_licenses(temp_dir, monkeypatch, bad, expected):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    code, markdown, data = run_report(
        temp_dir, [collection("npm", [pkg("ok", license_expression="MIT"), bad], ecosystem="npm")],
        ["npm"])
    assert code == 1
    assert "**Result: FAIL**" in markdown
    assert any(bad["name"] in p and expected in p for p in data["problems"])


def test_report_fails_when_a_required_scope_has_no_results(temp_dir, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    code, _, data = run_report(
        temp_dir, [collection("npm", [pkg("ok", license_expression="MIT")], ecosystem="npm")],
        ["npm", "runtime"])
    assert code == 1
    assert any("'runtime' produced no scan results" in p for p in data["problems"])


def test_report_lists_what_a_pull_request_changes_in_the_policy(temp_dir, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    base = ('allow = ["MIT", "ISC"]\n'
            '[overrides.vague]\nversion = "0.9"\ndeclared = "BSD License"\nlicense = "MIT"\nreason = "r"\n')
    code, markdown, data = run_report(
        temp_dir, [collection("npm", [pkg("ok", license_expression="MIT")], ecosystem="npm")],
        ["npm"], base_policy=base)
    assert code == 0  # a policy change is shown, not refused
    assert data["policy_changes"] == [
        "licenses added to the allow list: MPL-2.0",
        "licenses removed from the allow list: ISC",
        "override added: gone -> MIT (version 1.0)",
        "override changed: vague -> MIT (version 1.0)",
    ]
    assert "## Policy changes in this pull request" in markdown
    assert "::warning::License policy change: licenses added to the allow list: MPL-2.0" in capsys.readouterr().out


def test_report_says_when_the_policy_file_is_new(temp_dir, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _, _, data = run_report(
        temp_dir, [collection("npm", [pkg("ok", license_expression="MIT")], ecosystem="npm")],
        ["npm"], base_policy="")
    assert data["policy_changes"] == ["the policy file is new in this change"]


def test_report_appends_to_the_actions_step_summary(temp_dir, monkeypatch):
    summary = temp_dir / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("LICENSE_SCAN_COMMIT", raising=False)
    monkeypatch.setenv("GITHUB_SHA", "abc123")
    run_report(temp_dir, [collection("npm", [pkg("ok", license_expression="MIT")], ecosystem="npm")],
               ["npm"])
    assert "commit `abc123`" in summary.read_text(encoding="utf-8")


# --- collection -----------------------------------------------------------


class FakeMetadata(dict):
    def get_all(self, key):
        value = self.get(key)
        if value is None:
            return None
        return value if isinstance(value, list) else [value]


def test_describe_distribution_ignores_generated_launchers_and_splits_vendored_libraries():
    dist = SimpleNamespace(
        metadata=FakeMetadata({
            "Name": "Demo_Pkg",
            "License-Expression": "MIT",
            "Classifier": ["License :: OSI Approved :: MIT License", "Programming Language :: Python"],
        }),
        version="2.0",
        files=[
            "../../Scripts/demo.exe",          # launcher pip generated for the entry point
            "../../Scripts/shipped-tool.exe",  # a real binary the wheel ships as a script
            "demo/_speed.cp311-win_amd64.pyd",
            "demo/lib/libfoo.so.3",
            "demo_pkg.libs/libz-1a2b.so.1",
            "demo/__init__.py",
            "demo_pkg-2.0.dist-info/licenses/LICENSE",
            "demo_pkg-2.0.dist-info/METADATA",
        ],
        entry_points=[SimpleNamespace(name="demo", group="console_scripts")],
    )
    described = ls.describe_distribution(dist)
    assert described["name"] == "demo-pkg"
    assert described["classifiers"] == ["License :: OSI Approved :: MIT License"]
    assert described["license_files"] == ["LICENSE"]
    assert described["binaries"] == [
        "../../Scripts/shipped-tool.exe", "demo/_speed.cp311-win_amd64.pyd", "demo/lib/libfoo.so.3"]
    assert described["vendored_libraries"] == ["demo_pkg.libs/libz-1a2b.so.1"]


def test_npm_tree_walk_finds_scoped_and_nested_packages(temp_dir):
    def write(path: str, manifest: dict) -> Path:
        directory = temp_dir / path
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        return directory

    top = write("node_modules/top", {"name": "top", "version": "1.0.0", "license": "MIT"})
    (top / "LICENSE").write_text("MIT", encoding="utf-8")
    (top / "build").mkdir()
    (top / "build" / "addon.node").write_bytes(b"\0")
    write("node_modules/@scope/pkg", {"name": "@scope/pkg", "version": "2.0.0",
                                      "license": {"type": "ISC"}})
    write("node_modules/top/node_modules/nested", {"name": "nested", "version": "0.1.0",
                                                   "licenses": [{"type": "MIT"}, {"type": "Apache-2.0"}]})
    write("node_modules/nolicense", {"name": "nolicense", "version": "3.0.0"})
    (temp_dir / "node_modules" / ".bin").mkdir()

    packages = {p["name"]: p for p in ls.iter_npm_packages(temp_dir)}
    assert set(packages) == {"top", "@scope/pkg", "nested", "nolicense"}
    assert packages["top"]["binaries"] == ["build/addon.node"]
    assert packages["top"]["license_files"] == ["LICENSE"]
    assert packages["@scope/pkg"]["license_expression"] == "ISC"
    assert packages["nested"]["license_expression"] == "MIT AND Apache-2.0"
    assert packages["nolicense"]["license_expression"] is None


def test_npm_copies_with_one_name_and_version_cannot_hide_each_other(temp_dir):
    def tree(name: str, licenses: list[str | None]) -> Path:
        root = temp_dir / name
        for index, license_value in enumerate(licenses):
            directory = root / "node_modules" / ("dup" if index == 0 else f"host{index}/node_modules/dup")
            directory.mkdir(parents=True)
            manifest = {"name": "dup", "version": "1.0.0"}
            if license_value:
                manifest["license"] = license_value
            (directory / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
            if index:
                (directory.parent.parent / "package.json").write_text(
                    json.dumps({"name": f"host{index}", "version": "1.0.0", "license": "MIT"}),
                    encoding="utf-8")
        return root

    def dup(name: str, licenses: list[str | None]) -> dict:
        (package,) = [p for p in ls.iter_npm_packages(tree(name, licenses)) if p["name"] == "dup"]
        return package

    assert dup("same", ["MIT", "MIT", "MIT"])["license_expression"] == "MIT"

    # Every policy here allows MIT; none of these may come out allowed.
    permissive = ls.Policy(allow=["MIT", "GPL-3.0-only"], overrides={
        "dup": {"version": "1.0.0", "declared": "", "license": "MIT", "reason": "filled in"}})
    cases = {
        "differ": ["MIT", "GPL-3.0-only"],
        "differ-reversed": ["GPL-3.0-only", "MIT"],
        "compound": ["GPL-3.0-only", "GPL-3.0-only OR MIT"],
        "unparseable": ["GPL-3.0-only", "MIT) OR (MIT"],
        "unparseable-reversed": ["MIT) OR (MIT", "GPL-3.0-only"],
        "missing-second": ["MIT", None],
        "missing-first": [None, "MIT"],
        "three": ["MIT", "MIT", "GPL-3.0-only"],
        "three-conflict-first": ["MIT", "GPL-3.0-only", "MIT"],
    }
    for name, licenses in cases.items():
        package = dup(name, licenses)
        for policy in (POLICY, permissive):
            result = ls.resolve(package, policy)
            assert result["status"] == "unknown", (name, result)
            assert "declare different licenses" in result["detail"], (name, result)
        for license_value in licenses:
            assert repr(license_value) in package["license_expression"], (name, package)


# --- workflow helpers and the committed policy ----------------------------


def test_optional_requirements_skips_the_named_extras():
    text = (
        '[project]\nname = "x"\n'
        '[project.optional-dependencies]\n'
        'safety = ["detect-secrets>=1.4.0"]\nall = ["detect-secrets>=1.4.0", "extra-one"]\n'
        'dev = ["pytest"]\n'
    )
    assert ls.optional_requirements(text, ["dev"]) == ["detect-secrets>=1.4.0", "extra-one"]


def test_committed_policy_loads_and_every_override_is_allowed():
    policy = ls.Policy.load(REPO_ROOT / ".github" / "license-policy.toml")
    assert "apache-2.0" in policy.allow
    for name, entry in policy.overrides.items():
        assert ls.is_allowed(ls.parse_expression(entry["license"]), policy.allow), name
        assert entry["reason"].strip(), name


@pytest.mark.parametrize(
    "text",
    [
        'allow = []\n',
        'allow = [""]\n',
        'allow = "MIT"\n',
        # an override must say what was read, for which version, and why
        'allow = ["MIT"]\n[overrides.x]\nversion = "1"\ndeclared = "BSD"\nlicense = "MIT"\n',
        'allow = ["MIT"]\n[overrides.x]\ndeclared = "BSD"\nlicense = "MIT"\nreason = "r"\n',
    ],
)
def test_policy_rejects_an_empty_allow_list_and_incomplete_overrides(temp_dir, text):
    path = temp_dir / "policy.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit):
        ls.Policy.load(path)
