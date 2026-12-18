"""Dependency license scan.

Collects the license each installed dependency declares, then checks every
one against the allow list in ``.github/license-policy.toml``.

Three steps, each a subcommand:

``collect``
    Run with the interpreter of the environment being scanned. Records, for
    every installed distribution, the license metadata it declares, the
    license files it ships and any compiled files it contains.

``collect-npm``
    The same for an installed ``node_modules`` tree.

``report``
    Merges the collected files, resolves each package to an SPDX license
    expression, applies the policy and writes a Markdown and a JSON report.
    Exits 1 when a package has a license that is not allowed, a license that
    cannot be determined, or when a pinned package was not scanned at all.

Standard library only, so the scan adds no dependencies of its own.

What this does not do: it reads the license a package *declares*. It does not
read source files for license headers, and it cannot see the licenses of
libraries that are statically linked into a compiled wheel.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import platform
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Names and lock files
# ---------------------------------------------------------------------------

_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")

# Installed by `python -m venv` itself; never part of a scanned scope unless a
# lock pins them.
_INSTALLER_PACKAGES = frozenset({"pip", "setuptools", "wheel"})


def normalize_name(name: str) -> str:
    """PEP 503 normalisation: case-insensitive, runs of ``-_.`` are one ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> dict[str, str]:
    """Return ``{normalised name: version}`` for every pin in a lock file."""
    pins: dict[str, str] = {}
    for line in text.splitlines():
        match = _PIN_RE.match(line)
        if match:
            pins[normalize_name(match.group(1))] = match.group(2)
    return pins


# ---------------------------------------------------------------------------
# SPDX expressions
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\s*(\(|\)|[A-Za-z0-9][A-Za-z0-9.+-]*)")

# Tree nodes: ("id", "MIT") | ("and", [node, ...]) | ("or", [node, ...])
Node = tuple[str, Any]


class LicenseParseError(ValueError):
    pass


def parse_expression(text: str) -> Node:
    """Parse an SPDX license expression into a tree."""
    tokens: list[str] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        match = _TOKEN_RE.match(text, pos)
        if not match:
            raise LicenseParseError(f"unexpected text at {text[pos:pos + 20]!r}")
        tokens.append(match.group(1))
        pos = match.end()
    if not tokens:
        raise LicenseParseError("empty expression")

    index = 0

    def peek() -> str | None:
        return tokens[index] if index < len(tokens) else None

    def take() -> str:
        nonlocal index
        token = tokens[index]
        index += 1
        return token

    def is_op(token: str | None, op: str) -> bool:
        return token is not None and token.upper() == op

    def atom() -> Node:
        token = peek()
        if token is None:
            raise LicenseParseError("expression ends early")
        if token == "(":
            take()
            node = or_expr()
            if peek() != ")":
                raise LicenseParseError("missing closing parenthesis")
            take()
            return node
        if token == ")" or token.upper() in {"AND", "OR", "WITH"}:
            raise LicenseParseError(f"unexpected {token!r}")
        ident = take()
        if is_op(peek(), "WITH"):
            take()
            exception = peek()
            if exception is None or exception in "()":
                raise LicenseParseError("WITH needs an exception name")
            ident = f"{ident} WITH {take()}"
        return ("id", ident)

    def and_expr() -> Node:
        parts = [atom()]
        while is_op(peek(), "AND"):
            take()
            parts.append(atom())
        return parts[0] if len(parts) == 1 else ("and", parts)

    def or_expr() -> Node:
        parts = [and_expr()]
        while is_op(peek(), "OR"):
            take()
            parts.append(and_expr())
        return parts[0] if len(parts) == 1 else ("or", parts)

    tree = or_expr()
    if index != len(tokens):
        raise LicenseParseError(f"unexpected {tokens[index]!r}")
    return tree


def expression_ids(node: Node) -> list[str]:
    """Every license identifier in the tree, in order, without duplicates."""
    if node[0] == "id":
        return [node[1]]
    seen: list[str] = []
    for child in node[1]:
        for ident in expression_ids(child):
            if ident not in seen:
                seen.append(ident)
    return seen


def format_expression(node: Node, _top: bool = True) -> str:
    if node[0] == "id":
        return node[1]
    joined = f" {node[0].upper()} ".join(format_expression(c, False) for c in node[1])
    return joined if _top else f"({joined})"


def _id_allowed(ident: str, allow: frozenset[str]) -> bool:
    lowered = ident.lower()
    if lowered in allow:
        return True
    # "X+" means "X or any later version": allowed when X itself is.
    return lowered.endswith("+") and lowered[:-1] in allow


def is_allowed(node: Node, allow: frozenset[str]) -> bool:
    """True when the expression can be satisfied using allowed licenses only.

    ``A OR B`` needs one allowed side (we may choose it). ``A AND B`` needs
    both. ``allow`` holds lower-cased identifiers.
    """
    if node[0] == "id":
        return _id_allowed(node[1], allow)
    if node[0] == "and":
        return all(is_allowed(child, allow) for child in node[1])
    return any(is_allowed(child, allow) for child in node[1])


# ---------------------------------------------------------------------------
# Turning package metadata into an SPDX expression
# ---------------------------------------------------------------------------

# Trove classifiers that name exactly one license. Classifiers that name a
# family ("BSD License") are deliberately absent: they stay unresolved until a
# person reads the license file and records the answer in the policy file.
_CLASSIFIER_IDS = {
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: MIT No Attribution License (MIT-0)": "MIT-0",
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: The Unlicense (Unlicense)": "Unlicense",
    "License :: OSI Approved :: zlib/libpng License": "Zlib",
    "License :: OSI Approved :: GNU General Public License v2 (GPLv2)": "GPL-2.0-only",
    "License :: OSI Approved :: GNU General Public License v2 or later (GPLv2+)": "GPL-2.0-or-later",
    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "License :: OSI Approved :: GNU General Public License v3 or later (GPLv3+)": "GPL-3.0-or-later",
    "License :: OSI Approved :: GNU Lesser General Public License v2 (LGPLv2)": "LGPL-2.0-only",
    "License :: OSI Approved :: GNU Lesser General Public License v2 or later (LGPLv2+)": "LGPL-2.0-or-later",
    "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0-only",
    "License :: OSI Approved :: GNU Lesser General Public License v3 or later (LGPLv3+)": "LGPL-3.0-or-later",
    "License :: OSI Approved :: GNU Affero General Public License v3": "AGPL-3.0-only",
    "License :: OSI Approved :: GNU Affero General Public License v3 or later (AGPLv3+)": "AGPL-3.0-or-later",
    "License :: OSI Approved :: Eclipse Public License 2.0 (EPL-2.0)": "EPL-2.0",
}

# Common free-text spellings in the legacy ``License`` field (lower-cased).
_FIELD_ALIASES = {
    "mit": "MIT",
    "mit license": "MIT",
    "the mit license": "MIT",
    "apache 2": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache-2": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "apache license version 2.0": "Apache-2.0",
    "apache software license": "Apache-2.0",
    "apache software license 2.0": "Apache-2.0",
    "bsd 3-clause": "BSD-3-Clause",
    "bsd 3-clause license": "BSD-3-Clause",
    "3-clause bsd license": "BSD-3-Clause",
    "bsd 2-clause": "BSD-2-Clause",
    "bsd 2-clause license": "BSD-2-Clause",
    "isc license": "ISC",
    "mpl 2.0": "MPL-2.0",
    "mozilla public license 2.0": "MPL-2.0",
    "psf": "PSF-2.0",
    "python software foundation license": "PSF-2.0",
    "the unlicense": "Unlicense",
}

# Identifiers we recognise in free text even though the policy may not allow
# them, so the report can say "not allowed" instead of "unknown".
_KNOWN_ID_RE = re.compile(
    r"^(MIT|MIT-0|ISC|0BSD|Zlib|Unlicense|CC0-1\.0|PSF-2\.0|Python-2\.0"
    r"|Apache-(1\.1|2\.0)|BSD-[1234]-Clause|BlueOak-1\.0\.0"
    r"|MPL-(1\.1|2\.0)|EPL-(1\.0|2\.0)|CDDL-1\.[01]"
    r"|(GPL|LGPL|AGPL)-[123]\.[01](-only|-or-later)?\+?)$",
    re.IGNORECASE,
)

_COPYLEFT_STRONG_RE = re.compile(r"^(GPL|AGPL|SSPL|OSL|EUPL|CC-BY-SA|CC-BY-NC)", re.IGNORECASE)
_COPYLEFT_WEAK_RE = re.compile(r"^(LGPL|MPL|EPL|CDDL)", re.IGNORECASE)

_FIELD_MAX_LEN = 120


def copyleft_class(ident: str) -> str | None:
    """``"strong"``, ``"weak"`` or ``None`` for one license identifier."""
    if _COPYLEFT_STRONG_RE.match(ident):
        return "strong"
    if _COPYLEFT_WEAK_RE.match(ident):
        return "weak"
    return None


def declared_text(package: dict[str, Any]) -> str:
    """The raw license statement a package makes, for display and overrides."""
    if package.get("license_expression"):
        return package["license_expression"]
    parts: list[str] = []
    field = (package.get("license") or "").strip()
    if field and "\n" not in field and len(field) <= _FIELD_MAX_LEN:
        parts.append(field)
    parts.extend(c.split(" :: ")[-1] for c in package.get("classifiers") or [])
    return "; ".join(dict.fromkeys(parts))


def _from_field(field: str, allow: frozenset[str]) -> Node | None:
    field = field.strip()
    if not field or "\n" in field or len(field) > _FIELD_MAX_LEN:
        return None
    alias = _FIELD_ALIASES.get(field.lower())
    if alias:
        return ("id", alias)
    try:
        tree = parse_expression(field)
    except LicenseParseError:
        return None
    # Free text parses as an "expression" far too easily ("BSD", "Proprietary
    # see file"), so accept it only when every identifier is one we know.
    for ident in expression_ids(tree):
        base = ident.split(" WITH ")[0]
        if not (_id_allowed(base, allow) or _KNOWN_ID_RE.match(base)):
            return None
    return tree


def _from_classifiers(classifiers: Iterable[str]) -> Node | None:
    ids: list[str] = []
    for classifier in classifiers:
        ident = _CLASSIFIER_IDS.get(classifier)
        if ident is None:
            return None
        if ident not in ids:
            ids.append(ident)
    if not ids:
        return None
    # Several classifiers do not say whether they mean "and" or "or"; treating
    # them as "and" is the reading that cannot under-report an obligation.
    return ("id", ids[0]) if len(ids) == 1 else ("and", [("id", i) for i in ids])


def resolve(package: dict[str, Any], policy: "Policy") -> dict[str, Any]:
    """Resolve one package to ``{expression, source, status, detail}``.

    ``status`` is ``allowed``, ``not-allowed`` or ``unknown``.
    """
    declared = declared_text(package)
    override = policy.overrides.get(normalize_name(package["name"]))
    tree: Node | None = None
    source = ""
    detail = ""

    if override is not None and override.get("declared", "") == declared:
        tree = parse_expression(override["license"])
        source = "override"
        detail = override.get("reason", "")
    elif package.get("license_expression"):
        try:
            tree = parse_expression(package["license_expression"])
            source = "license-expression"
        except LicenseParseError as exc:
            detail = f"License-Expression does not parse: {exc}"
    else:
        tree = _from_field(package.get("license") or "", policy.allow)
        source = "license-field"
        if tree is None:
            tree = _from_classifiers(package.get("classifiers") or [])
            source = "classifier"
        if tree is None:
            source = ""
            detail = (
                f"declared license is not specific enough: {declared!r}"
                if declared
                else "no license declared in the package metadata"
            )

    if tree is None:
        return {"expression": None, "source": source, "status": "unknown",
                "detail": detail, "declared": declared}
    status = "allowed" if is_allowed(tree, policy.allow) else "not-allowed"
    if status == "not-allowed" and not detail:
        refused = [i for i in expression_ids(tree) if not _id_allowed(i, policy.allow)]
        detail = "not on the allow list: " + ", ".join(refused)
    return {"expression": format_expression(tree), "source": source,
            "status": status, "detail": detail, "declared": declared}


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


class Policy:
    def __init__(self, allow: Iterable[str], overrides: dict[str, dict[str, str]],
                 notes: dict[str, str] | None = None):
        self.allow_display = list(allow)
        self.allow = frozenset(a.lower() for a in self.allow_display)
        self.overrides = {normalize_name(k): v for k, v in overrides.items()}
        self.notes = {normalize_name(k): v for k, v in (notes or {}).items()}

    @classmethod
    def load(cls, path: Path) -> "Policy":
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        allow = data.get("allow")
        if not isinstance(allow, list) or not allow:
            raise SystemExit(f"{path}: 'allow' must be a non-empty list")
        overrides = data.get("overrides") or {}
        for name, entry in overrides.items():
            missing = {"license", "declared", "reason"} - set(entry)
            if missing:
                raise SystemExit(f"{path}: override {name!r} lacks {sorted(missing)}")
            parse_expression(entry["license"])
        return cls(allow, overrides, data.get("notes") or {})


# ---------------------------------------------------------------------------
# collect
# ---------------------------------------------------------------------------

_BINARY_SUFFIXES = (".so", ".pyd", ".dll", ".dylib", ".exe", ".node")
_LICENSE_FILE_RE = re.compile(r"(licen[cs]e|copying|notice|copyright)", re.IGNORECASE)


def _is_binary(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name.endswith(_BINARY_SUFFIXES) or ".so." in name


def _is_vendored_library(path: str) -> bool:
    # auditwheel / delocate / delvewheel copy third-party shared libraries into
    # a "<package>.libs" or ".dylibs" directory inside the wheel.
    return any(part.endswith(".libs") or part == ".dylibs" for part in path.split("/")[:-1])


def describe_distribution(dist: Any) -> dict[str, Any]:
    """License-relevant facts about one ``importlib.metadata`` distribution."""
    meta = dist.metadata
    files = [str(f).replace("\\", "/") for f in (dist.files or [])]
    license_files = list(meta.get_all("License-File") or [])
    if not license_files:
        license_files = [
            f.rsplit("/", 1)[-1]
            for f in files
            if ".dist-info/" in f and _LICENSE_FILE_RE.search(f.rsplit("/", 1)[-1])
        ]
    # On Windows pip writes a small .exe launcher next to the interpreter for
    # every console script. Those are generated at install time, not shipped
    # by the package, so they are not counted as its compiled code.
    launchers = {
        ep.name.lower() for ep in dist.entry_points
        if ep.group in ("console_scripts", "gui_scripts")
    }

    def is_launcher(path: str) -> bool:
        name = path.rsplit("/", 1)[-1].lower()
        return path.startswith("../") and name.removesuffix(".exe") in launchers

    binaries = sorted(f for f in files if _is_binary(f) and not is_launcher(f))
    return {
        "name": normalize_name(meta["Name"]),
        "version": dist.version,
        "license_expression": meta.get("License-Expression"),
        "license": meta.get("License"),
        "classifiers": [c for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")],
        "license_files": sorted(license_files),
        "binaries": [b for b in binaries if not _is_vendored_library(b)],
        "vendored_libraries": [b for b in binaries if _is_vendored_library(b)],
    }


def cmd_collect(args: argparse.Namespace) -> int:
    from importlib import metadata

    packages = [describe_distribution(d) for d in metadata.distributions()]
    packages.sort(key=lambda p: p["name"])
    _write_collection(args, "pypi", packages)
    return 0


def describe_npm_package(directory: Path) -> dict[str, Any] | None:
    manifest = directory / "package.json"
    if not manifest.is_file():
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if "name" not in data or "version" not in data:
        return None
    declared = data.get("license")
    if isinstance(declared, dict):
        declared = declared.get("type")
    if not declared and isinstance(data.get("licenses"), list):
        types = [e.get("type") for e in data["licenses"] if isinstance(e, dict) and e.get("type")]
        declared = " OR ".join(types) or None
    binaries = sorted(
        p.relative_to(directory).as_posix()
        for p in directory.rglob("*")
        if p.is_file() and _is_binary(p.name)
        and "node_modules" not in p.relative_to(directory).parts
    )
    return {
        "name": data["name"],
        "version": data["version"],
        "license_expression": declared if isinstance(declared, str) else None,
        "license": None,
        "classifiers": [],
        "license_files": sorted(
            p.name for p in directory.iterdir() if p.is_file() and _LICENSE_FILE_RE.search(p.name)
        ),
        "binaries": binaries,
        "vendored_libraries": [],
    }


def iter_npm_packages(root: Path) -> list[dict[str, Any]]:
    """Every package under ``root/node_modules``, nested copies included."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    pending = [root / "node_modules"]
    while pending:
        modules = pending.pop()
        if not modules.is_dir():
            continue
        for entry in sorted(modules.iterdir()):
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            candidates = sorted(entry.iterdir()) if entry.name.startswith("@") else [entry]
            for candidate in candidates:
                if not candidate.is_dir():
                    continue
                package = describe_npm_package(candidate)
                if package:
                    found[(package["name"], package["version"])] = package
                pending.append(candidate / "node_modules")
    return [found[key] for key in sorted(found)]


def cmd_collect_npm(args: argparse.Namespace) -> int:
    packages = iter_npm_packages(Path(args.root))
    if not packages:
        print(f"no packages found under {args.root}/node_modules", file=sys.stderr)
        return 1
    _write_collection(args, "npm", packages)
    return 0


def _write_collection(args: argparse.Namespace, ecosystem: str, packages: list[dict[str, Any]]) -> None:
    payload = {
        "scope": args.scope,
        "title": args.title,
        "ecosystem": ecosystem,
        "lock": getattr(args, "lock", None),
        "exclude_lock": getattr(args, "exclude_lock", None),
        "platform": platform.system(),
        "python": platform.python_version(),
        "packages": packages,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{args.scope}: {len(packages)} packages on {payload['platform']} -> {out}")


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def build_scopes(collections: list[dict[str, Any]], repo: Path, policy: Policy) -> list[dict[str, Any]]:
    """Merge per-platform collections into one evaluated entry per scope."""
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for collection in collections:
        by_scope[collection["scope"]].append(collection)

    scopes: list[dict[str, Any]] = []
    for scope_id, parts in by_scope.items():
        first = parts[0]
        pins = parse_lock((repo / first["lock"]).read_text(encoding="utf-8")) if first.get("lock") else None
        excluded = (
            parse_lock((repo / first["exclude_lock"]).read_text(encoding="utf-8"))
            if first.get("exclude_lock")
            else {}
        )
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        unexpected: set[str] = set()
        for part in parts:
            for package in part["packages"]:
                name = package["name"]
                if part["ecosystem"] == "pypi":
                    if pins is not None and name not in pins:
                        if name not in _INSTALLER_PACKAGES:
                            unexpected.add(f"{name} {package['version']} ({part['platform']})")
                        continue
                    if pins is None and (name in excluded or name in _INSTALLER_PACKAGES):
                        continue
                entry = merged.setdefault((name, package["version"]), {**package, "platforms": []})
                entry["platforms"].append(part["platform"])
                for key in ("binaries", "vendored_libraries"):
                    entry[key] = sorted(set(entry[key]) | set(package[key]))

        packages = []
        for key in sorted(merged):
            package = merged[key]
            package.update(resolve(package, policy))
            packages.append(package)

        problems: list[str] = []
        covered = None
        if pins is not None:
            scanned = {(p["name"], p["version"]) for p in packages}
            missing = sorted(f"{n}=={v}" for n, v in pins.items() if (n, v) not in scanned)
            covered = len(pins) - len(missing)
            problems += [f"pinned in {first['lock']} but not scanned: {m}" for m in missing]
            problems += [f"installed but not pinned in {first['lock']}: {u}" for u in sorted(unexpected)]
        if not packages:
            problems.append("no packages were scanned")
        for package in packages:
            if package["status"] != "allowed":
                problems.append(
                    f"{package['name']} {package['version']}: {package['status']} "
                    f"({package['detail']})"
                )
        scopes.append({
            "scope": scope_id,
            "title": first["title"],
            "ecosystem": first["ecosystem"],
            "lock": first.get("lock"),
            "pins": len(pins) if pins is not None else None,
            "pins_covered": covered,
            "platforms": sorted({p["platform"] for p in parts}),
            "packages": packages,
            "problems": problems,
        })
    return scopes


def unused_overrides(scopes: list[dict[str, Any]], policy: Policy) -> list[str]:
    used = {
        normalize_name(p["name"])
        for s in scopes for p in s["packages"] if p["source"] == "override"
    }
    return sorted(set(policy.overrides) - used)


def render_markdown(scopes: list[dict[str, Any]], policy: Policy, problems: list[str],
                    commit: str, when: str) -> str:
    lines: list[str] = ["# Dependency license scan", ""]
    lines.append(f"**Result: {'FAIL' if problems else 'PASS'}** | commit `{commit}` | {when}")
    lines.append("")
    lines.append(
        "Each package is resolved to the license it declares in its own metadata "
        "and checked against the allow list in `.github/license-policy.toml`. "
        "A package with no usable license statement fails the scan."
    )
    lines += ["", "## What was scanned", "",
              "| Scope | Id | Packages | Lock pins scanned | Platforms | Result |",
              "|---|---|---:|---|---|---|"]
    for scope in scopes:
        pins = "not locked" if scope["pins"] is None else f"{scope['pins_covered']} of {scope['pins']}"
        lines.append(
            f"| {scope['title']} | {scope['scope']} | {len(scope['packages'])} | {pins} | "
            f"{', '.join(scope['platforms'])} | {'FAIL' if scope['problems'] else 'pass'} |"
        )

    lines += ["", "## Needs attention", ""]
    lines += [f"- {p}" for p in problems] or ["Nothing: every package resolved to an allowed license."]

    lines += ["", "## Licenses by scope", ""]
    for scope in scopes:
        groups: dict[str, list[str]] = defaultdict(list)
        for package in scope["packages"]:
            groups[package["expression"] or "UNKNOWN"].append(package["name"])
        lines += [f"### {scope['title']}", "", "| License | Packages | Names |", "|---|---:|---|"]
        for expression, names in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            lines.append(f"| {expression} | {len(names)} | {', '.join(names)} |")
        lines.append("")

    lines += ["## Copyleft terms", ""]
    copyleft: dict[str, list[str]] = defaultdict(list)
    for scope in scopes:
        for package in scope["packages"]:
            if not package["expression"]:
                continue
            tree = parse_expression(package["expression"])
            classes = {copyleft_class(i) for i in expression_ids(tree)} - {None}
            if not classes:
                continue
            kind = "strong" if "strong" in classes else "weak (file- or library-level)"
            permissive_only = frozenset(a for a in policy.allow if not copyleft_class(a))
            choice = (" A non-copyleft alternative is offered and can be chosen."
                      if is_allowed(tree, permissive_only) else "")
            copyleft[
                f"{package['name']} {package['version']}: `{package['expression']}`, "
                f"{kind} copyleft.{choice}"
            ].append(scope["scope"])
    lines += [f"- {text} Scopes: {', '.join(found)}." for text, found in copyleft.items()] or ["None."]

    lines += ["", "## Licenses set by hand", ""]
    overridden = [
        f"- {p['name']} {p['version']}: the package declares `{p['declared']}`; recorded as "
        f"`{p['expression']}`. {p['detail']}"
        for s in scopes for p in s["packages"] if p["source"] == "override"
    ]
    overridden = list(dict.fromkeys(overridden))
    lines += overridden or ["None."]
    stale = unused_overrides(scopes, policy)
    if stale:
        lines += ["", "Overrides in the policy file that no longer apply (the package is gone or "
                  "its metadata changed): " + ", ".join(stale) + "."]

    lines += ["", "## Compiled and bundled code inside dependencies", "",
              "Packages that ship compiled files, or that a reviewer has noted as bundling "
              "someone else's code. A package-level license does not describe third-party "
              "code bundled or statically linked into a package; the notes column records "
              "what a person found when they looked.", "",
              "| Package | Scopes | Compiled files | Bundled shared libraries | Reviewer note |",
              "|---|---|---:|---|---|"]
    bundled: dict[tuple[str, str], dict[str, Any]] = {}
    for scope in scopes:
        for package in scope["packages"]:
            note = policy.notes.get(normalize_name(package["name"]), "")
            if not (package["binaries"] or package["vendored_libraries"] or note):
                continue
            row = bundled.setdefault(
                (package["name"], package["version"]),
                {"scopes": [], "binaries": set(), "vendored": set(), "note": note},
            )
            row["scopes"].append(scope["scope"])
            row["binaries"] |= set(package["binaries"])
            row["vendored"] |= {v.rsplit("/", 1)[-1] for v in package["vendored_libraries"]}
    for (name, version), row in sorted(bundled.items()):
        lines.append(
            f"| {name} {version} | {', '.join(row['scopes'])} | {len(row['binaries'])} | "
            f"{', '.join(sorted(row['vendored'])) or '-'} | {row['note'] or '-'} |"
        )
    if not bundled:
        lines.append("| none | - | 0 | - | - |")
    lines.append("")
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    policy = Policy.load(Path(args.policy))
    inputs = sorted(Path(args.inputs).rglob("*.json"))
    collections = [json.loads(p.read_text(encoding="utf-8")) for p in inputs]
    order = {scope: i for i, scope in enumerate(args.require_scope)}
    collections.sort(key=lambda c: (order.get(c["scope"], len(order)), c["scope"], c["platform"]))
    scopes = build_scopes(collections, Path(args.repo), policy)

    problems: list[str] = []
    present = {s["scope"] for s in scopes}
    for required in args.require_scope:
        if required not in present:
            problems.append(f"scope {required!r} produced no scan results")
    for scope in scopes:
        problems += [f"[{scope['title']}] {p}" for p in scope["problems"]]

    # On pull requests GITHUB_SHA is a temporary merge commit; the workflow
    # passes the commit that was actually pushed.
    commit = os.environ.get("LICENSE_SCAN_COMMIT") or os.environ.get("GITHUB_SHA", "local")
    when = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    markdown = render_markdown(scopes, policy, problems, commit, when)
    if args.markdown:
        Path(args.markdown).write_text(markdown, encoding="utf-8")
    if args.json:
        Path(args.json).write_text(
            json.dumps({"commit": commit, "generated": when, "allow": policy.allow_display,
                        "problems": problems, "scopes": scopes}, indent=1) + "\n",
            encoding="utf-8",
        )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")

    for scope in scopes:
        print(f"{scope['title']}: {len(scope['packages'])} packages, "
              f"{len(scope['problems'])} problems")
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


# ---------------------------------------------------------------------------
# Small helpers for the workflow
# ---------------------------------------------------------------------------


def cmd_allow_list(args: argparse.Namespace) -> int:
    print(", ".join(Policy.load(Path(args.policy)).allow_display))
    return 0


def optional_requirements(pyproject_text: str, skip: Iterable[str]) -> list[str]:
    """Requirement strings of every optional extra except those in ``skip``."""
    extras = tomllib.loads(pyproject_text).get("project", {}).get("optional-dependencies", {})
    skipped = set(skip)
    found: list[str] = []
    for extra in sorted(extras):
        if extra in skipped:
            continue
        for requirement in extras[extra]:
            if requirement not in found:
                found.append(requirement)
    return found


def cmd_extras(args: argparse.Namespace) -> int:
    text = Path(args.pyproject).read_text(encoding="utf-8")
    print("\n".join(optional_requirements(text, args.skip)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def scope_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--scope", required=True, help="short scope id, e.g. runtime")
        p.add_argument("--title", required=True, help="scope name shown in the report")
        p.add_argument("--out", required=True)

    collect = sub.add_parser("collect", help="record license metadata of this interpreter's packages")
    scope_args(collect)
    collect.add_argument("--lock", help="lock file that defines the scope (repo-relative)")
    collect.add_argument("--exclude-lock", help="lock file whose pins belong to another scope")
    collect.set_defaults(func=cmd_collect)

    npm = sub.add_parser("collect-npm", help="record license metadata of a node_modules tree")
    scope_args(npm)
    npm.add_argument("--root", required=True, help="directory that contains node_modules")
    npm.set_defaults(func=cmd_collect_npm)

    report = sub.add_parser("report", help="apply the policy and write the report")
    report.add_argument("--policy", required=True)
    report.add_argument("--inputs", required=True, help="directory of collected JSON files")
    report.add_argument("--repo", default=".", help="repository root, to read lock files")
    report.add_argument("--require-scope", action="append", default=[],
                        help="fail unless this scope has results (repeatable)")
    report.add_argument("--markdown")
    report.add_argument("--json")
    report.set_defaults(func=cmd_report)

    allow = sub.add_parser("allow-list", help="print the allowed licenses, comma-separated")
    allow.add_argument("--policy", required=True)
    allow.set_defaults(func=cmd_allow_list)

    extras = sub.add_parser("extras", help="print requirements of the optional extras")
    extras.add_argument("--pyproject", default="pyproject.toml")
    extras.add_argument("--skip", action="append", default=[], help="extra to leave out (repeatable)")
    extras.set_defaults(func=cmd_extras)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
