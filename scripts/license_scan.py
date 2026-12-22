"""Dependency license scan.

Collects the license each dependency declares, then checks every
one against the allow list in ``.github/license-policy.toml``.

``collect``
    Run with the interpreter of the environment being scanned. Records, for
    every installed distribution, the license metadata it declares, the
    license files it ships and any compiled files it contains. Records the
    interpreter's marker environment alongside the packages.

``collect-distributions``
    Uses packaging to evaluate pins against the recorded marker environments.
    Uses PyPI's JSON Simple API to find archives for pins excluded everywhere,
    verifying the downloaded bytes against hashes in the lock.

``collect-npm``
    The same for an installed ``node_modules`` tree.

``report``
    Merges the collected files, resolves each package to an SPDX license
    expression, applies the policy and writes a Markdown and a JSON report.
    Exits 1 when a package has a license that is not allowed, a license that
    cannot be determined, or when a pinned package was not scanned at all.

Installed collection and reporting use the standard library only.

What this does not do: it reads the license a package *declares*. It does not
read source files for license headers, and it cannot see the licenses of
libraries that are statically linked into a compiled wheel.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections import defaultdict
from email import message_from_string
from pathlib import Path
from typing import Any, Iterable
from urllib import request
from urllib.parse import urljoin, urlsplit

# ---------------------------------------------------------------------------
# Names and lock files
# ---------------------------------------------------------------------------

_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")

# The installer every virtual environment starts with. It is part of a scope
# only when that scope's lock pins it.
_INSTALLER_PACKAGES = frozenset({"pip"})


def normalize_name(name: str) -> str:
    """PEP 503 normalisation: case-insensitive, runs of ``-_.`` are one ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> set[tuple[str, str]]:
    """Return every ``(normalised name, version)`` pin in a lock file.

    A universal lock can pin one name at two versions under different
    markers, so pins are pairs, not a name-to-version mapping.
    """
    return {pin for pin, _, _ in _lock_entries(text)}


def _lock_entries(text: str) -> Iterable[tuple[tuple[str, str], str | None, set[str]]]:
    """Read uv/pip-style lock pins, joining continuation lines before parsing."""
    text = re.sub(r"\\\r?\n", " ", text)
    for line in text.splitlines():
        line = re.split(r"(?:^|\s+)#", line, maxsplit=1)[0].strip()
        match = _PIN_RE.match(line)
        if match:
            pin = normalize_name(match[1]), match[2]
            requirement, *options = re.split(r"\s+--hash(?:=|\s+)", line)
            _, separator, marker = requirement.partition(";")
            hashes = {
                digest[1].lower() for option in options
                if (digest := re.match(r"sha256:([0-9a-fA-F]{64})(?:\s|$)", option))
            }
            yield pin, marker.strip() if separator else None, hashes


_NPM_REGISTRY = "https://registry.npmjs.org/"
_PLAIN_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$")


def parse_npm_lock(text: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]], list[str]]:
    """Return ``(pins, optional pins, problems)`` for a ``package-lock.json``.

    The first set holds every ``(name, version)`` pin. The second names the
    optional ones, which npm skips on a platform they do not support. An
    optional pin is still a pin: its license is read from the installed
    package, never from what the lock says about it, so it has to be
    installed on some scanned platform.

    Only what is installed under ``node_modules`` is a pin. Other entries
    are the project's own directories (the root, workspaces, ``file:``
    dependencies); one of those is counted through the ``node_modules`` link
    that points at it.

    The lock file is part of the change under review, and pins are compared
    by name and version. That is sound only if an entry is the package its
    name and version say it is, so each entry must be resolved from the npm
    registry at exactly that name and version, with a hash. Anything else
    (another registry, a git or tarball address, a name that does not match
    the address) is returned as a problem.

    A bundled package has no address of its own: it arrives inside the
    tarball of the package that bundles it. An entry is accepted without an
    address only as that: marked as bundled, nested directly under an
    installed package's entry, at a plain version number. npm reads any
    other kind of version (a file, an address) as a place to fetch from.
    """
    data = json.loads(text)
    packages = data.get("packages")
    if not isinstance(packages, dict):
        raise SystemExit("package-lock.json has no 'packages' table (lockfileVersion 2 or later is needed)")
    pins: set[tuple[str, str]] = set()
    optional: set[tuple[str, str]] = set()
    always: set[tuple[str, str]] = set()
    problems: list[str] = []
    for key, entry in packages.items():
        if "node_modules/" not in key:
            continue
        installed_name = key.rsplit("node_modules/", 1)[-1]
        if entry.get("link"):
            # npm leaves the name out when it equals the directory's name.
            directory = str(entry.get("resolved", ""))
            target = packages.get(directory, {})
            name = target.get("name") or directory.rsplit("/", 1)[-1] or installed_name
            version = target.get("version")
            if version is None:
                continue  # the installed side cannot describe a package with no version either
        else:
            name, version = entry.get("name") or installed_name, entry.get("version")
            if version is None:
                problems.append(f"{key} has no version in the lock file")
                continue
            if entry.get("inBundle") and "resolved" not in entry:
                parent_key = key[: -len("/node_modules/" + installed_name)]
                parent = packages.get(parent_key)
                if (not key.endswith("/node_modules/" + installed_name)
                        or "node_modules/" not in parent_key
                        or not isinstance(parent, dict) or parent.get("link")
                        or not _PLAIN_VERSION_RE.match(str(version))):
                    problems.append(
                        f"{key} is marked as bundled but is not a plain entry inside an "
                        "installed package (it must be nested under that package's entry, "
                        "at a plain version number)")
            else:
                expected = f"{_NPM_REGISTRY}{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
                if entry.get("resolved") != expected:
                    problems.append(
                        f"{key} is not resolved from the npm registry as {name} {version} "
                        f"(resolved: {entry.get('resolved') or 'nothing'})")
                elif not entry.get("integrity"):
                    problems.append(f"{key} has no integrity hash in the lock file")
        pins.add((name, version))
        (optional if entry.get("optional") else always).add((name, version))
    return pins, optional - always, problems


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
    "psfl": "PSF-2.0",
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


# Classifiers that name a family, not one license. They cannot resolve a
# package on their own; they are accepted beside a License field that names a
# member of the family.
_CLASSIFIER_FAMILIES = {
    "License :: OSI Approved :: BSD License": "bsd-",
}


def _classifier_covers(classifier: str, ident: str) -> bool:
    exact = _CLASSIFIER_IDS.get(classifier)
    if exact is not None:
        return exact.lower() == ident.lower()
    family = _CLASSIFIER_FAMILIES.get(classifier)
    return family is not None and ident.lower().startswith(family)


def _resolve_own_metadata(package: dict[str, Any], allow: frozenset[str]) -> tuple[Node | None, str, str]:
    """Resolve from the package's own statements: ``(tree, source, detail)``.

    Every statement the package makes has to be understood, and the License
    field and the classifiers have to agree. Otherwise the result is unknown:
    a clear statement never outvotes an unclear or conflicting one.
    """
    expression = package.get("license_expression")
    if expression and expression.startswith("conflicting copies: "):
        return None, "", ("installed copies of this name and version declare different "
                          f"licenses ({expression[len('conflicting copies: '):]})")
    if expression:
        # PEP 639: License-Expression is the authoritative statement.
        try:
            return parse_expression(expression), "license-expression", ""
        except LicenseParseError as exc:
            return None, "", f"License-Expression does not parse: {exc}"

    field = (package.get("license") or "").strip()
    if field.upper() == "UNKNOWN":
        field = ""
    classifiers = list(package.get("classifiers") or [])
    declared = declared_text(package)
    vague = f"declared license is not specific enough: {declared!r}"

    if not field:
        if not classifiers:
            return None, "", "no license declared in the package metadata"
        ids: list[str] = []
        for classifier in classifiers:
            ident = _CLASSIFIER_IDS.get(classifier)
            if ident is None:
                return None, "", vague
            if ident not in ids:
                ids.append(ident)
        # Several classifiers do not say whether they mean "and" or "or";
        # "and" is the reading that cannot under-report an obligation.
        tree: Node = ("id", ids[0]) if len(ids) == 1 else ("and", [("id", i) for i in ids])
        return tree, "classifier", ""

    tree_or_none = _from_field(field, allow)
    if tree_or_none is None:
        if "\n" in field or len(field) > _FIELD_MAX_LEN:
            return None, "", ("the License field holds free text, not a license name; "
                              f"classifiers: {declared!r}")
        return None, "", vague
    field_ids = [i.split(" WITH ")[0] for i in expression_ids(tree_or_none)]
    for classifier in classifiers:
        if not any(_classifier_covers(classifier, ident) for ident in field_ids):
            return None, "", f"License field and classifiers disagree: {declared!r}"
    if classifiers:
        for ident in field_ids:
            if not any(_classifier_covers(classifier, ident) for classifier in classifiers):
                return None, "", f"License field and classifiers disagree: {declared!r}"
    return tree_or_none, "license-field", ""


def resolve(package: dict[str, Any], policy: "Policy") -> dict[str, Any]:
    """Resolve one package to ``{expression, source, status, detail}``.

    ``status`` is ``allowed``, ``not-allowed`` or ``unknown``.
    """
    declared = declared_text(package)
    tree, source, detail = _resolve_own_metadata(package, policy.allow)

    # An override fills in for metadata that does not resolve. It never
    # replaces a license the package states clearly, and it holds only for the
    # version and the statement that were reviewed.
    override = policy.overrides.get(normalize_name(package["name"]))
    if (package.get("license_expression") or "").startswith("conflicting copies: "):
        override = None  # a disagreement between copies is not vague metadata
    if tree is None and override is not None:
        if override["version"] != package["version"]:
            detail += (f"; the override in the policy file was recorded for version "
                       f"{override['version']}: read this version's license file and update it")
        elif override["declared"] != declared:
            detail += "; the override in the policy file was recorded for a different statement"
        else:
            tree = parse_expression(override["license"])
            source = "override"
            detail = override["reason"]

    if tree is None:
        return {"expression": None, "source": source, "status": "unknown",
                "detail": detail, "declared": declared}
    status = "allowed" if is_allowed(tree, policy.allow) else "not-allowed"
    if status == "not-allowed":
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
        if not isinstance(allow, list) or not allow or not all(
            isinstance(item, str) and item.strip() for item in allow
        ):
            raise SystemExit(f"{path}: 'allow' must be a non-empty list of license identifiers")
        overrides = data.get("overrides") or {}
        for name, entry in overrides.items():
            missing = {"license", "declared", "reason", "version"} - set(entry)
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
    files = [str(f).replace("\\", "/") for f in (dist.files or [])]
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

    return _describe_python_metadata(dist.metadata, dist.version,
                                     [f for f in files if not is_launcher(f)])


def _describe_python_metadata(meta: Any, version: str, files: list[str],
                              *, sdist: bool = False) -> dict[str, Any]:
    license_files = list(meta.get_all("License-File") or [])
    if not license_files:
        license_files = [
            f.rsplit("/", 1)[-1]
            for f in files
            if ((".dist-info/" in f) or (sdist and "/" not in f))
            and _LICENSE_FILE_RE.search(f.rsplit("/", 1)[-1])
        ]
    binaries = sorted(f for f in files if _is_binary(f))
    return {
        "name": normalize_name(meta["Name"]),
        "version": version,
        "license_expression": meta.get("License-Expression"),
        "license": meta.get("License"),
        "classifiers": [c for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")],
        "license_files": sorted(license_files),
        "binaries": [b for b in binaries if not _is_vendored_library(b)],
        "vendored_libraries": [b for b in binaries if _is_vendored_library(b)],
    }


def marker_environment() -> dict[str, str]:
    """Record the platform and interpreter values used by packaging markers."""
    version = sys.implementation.version
    implementation_version = f"{version.major}.{version.minor}.{version.micro}"
    if version.releaselevel != "final":
        implementation_version += f"{version.releaselevel[0]}{version.serial}"
    return {
        "implementation_name": sys.implementation.name,
        "implementation_version": implementation_version,
        "os_name": os.name,
        "platform_machine": platform.machine(),
        "platform_release": platform.release(),
        "platform_system": platform.system(),
        "platform_version": platform.version(),
        "python_full_version": platform.python_version(),
        "platform_python_implementation": platform.python_implementation(),
        "python_version": ".".join(platform.python_version_tuple()[:2]),
        "sys_platform": sys.platform,
    }


def cmd_collect(args: argparse.Namespace) -> int:
    from importlib import metadata

    packages = [describe_distribution(d) for d in metadata.distributions()]
    packages.sort(key=lambda p: p["name"])
    _write_collection(args, "pypi", packages, environment=marker_environment())
    return 0


_ARCHIVE_PLATFORM = "Read from distribution (not installed)"


def excluded_pins(
    lock: Path, installed: set[tuple[str, str]], environments: list[dict[str, str]],
) -> dict[tuple[str, str], set[str]]:
    """Find uncovered pins whose markers exclude every installed environment."""
    from packaging.markers import Marker

    excluded: dict[tuple[str, str], set[str]] = defaultdict(set)
    applicable = set(installed)
    for pin, expression, hashes in _lock_entries(lock.read_text(encoding="utf-8")):
        if pin in applicable:
            continue
        marker = Marker(expression) if expression is not None else None
        if marker is None or any(marker.evaluate(environment=env) for env in environments):
            applicable.add(pin)
        else:
            excluded[pin].update(hashes)
    return {pin: hashes for pin, hashes in excluded.items() if pin not in applicable}


def _require_https(url: str) -> None:
    if urlsplit(url).scheme != "https":
        raise ValueError(f"expected an HTTPS URL: {url}")


class _HTTPSRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_distribution(name: str, version: str, hashes: set[str], dest: Path) -> Path:
    """Fetch an exact, hash-listed wheel or sdist via PyPI's JSON Simple API."""
    from packaging.utils import (
        InvalidSdistFilename, InvalidWheelFilename, parse_sdist_filename, parse_wheel_filename,
    )
    from packaging.version import Version

    index_url = f"https://pypi.org/simple/{name}/"
    opener = request.build_opener(_HTTPSRedirectHandler())
    index_request = request.Request(
        index_url, headers={"Accept": "application/vnd.pypi.simple.v1+json"},
    )
    with opener.open(index_request, timeout=30) as response:
        files = json.load(response)["files"]

    pinned_version = Version(version)
    candidates = []
    for entry in files:
        if entry["hashes"].get("sha256") not in hashes:
            continue
        filename = entry["filename"]
        wheel = filename.endswith(".whl")
        try:
            if wheel:
                project, release, *_ = parse_wheel_filename(filename)
            else:
                project, release = parse_sdist_filename(filename)
        except (InvalidWheelFilename, InvalidSdistFilename):
            continue
        if project == name and release == pinned_version:
            candidates.append((wheel, filename, entry))

    if not candidates:
        raise ValueError("no file for this version matches the pinned hashes on PyPI")
    wheel, filename, entry = min(
        candidates, key=lambda item: (not item[0], bool(item[2].get("yanked")), item[1]),
    )
    url = urljoin(index_url, entry["url"])
    _require_https(url)
    suffix = ".whl" if wheel else ".zip" if filename.endswith(".zip") else ".tar.gz"
    path = dest / ("distribution" + suffix)
    with opener.open(request.Request(url), timeout=30) as response, path.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    return path


def describe_archive(path: Path) -> dict[str, Any]:
    """Read a wheel's METADATA or an sdist's root PKG-INFO in place."""
    wheel = path.suffix == ".whl"
    if wheel:
        metadata_path = re.compile(r"[^/]+\.dist-info/METADATA")
    else:
        metadata_path = re.compile(r"[^/]+/PKG-INFO")

    def read_metadata(files: list[str], read: Any) -> dict[str, Any]:
        matches = [f for f in files if metadata_path.fullmatch(f)]
        if len(matches) != 1:
            expected = "METADATA" if wheel else "PKG-INFO"
            raise ValueError(f"archive must contain exactly one top-level {expected}")
        meta = message_from_string(read(matches[0]).decode("utf-8"))
        if not meta.get("Name") or not meta.get("Version"):
            raise ValueError("archive metadata has no Name or Version")
        if not wheel:
            versions = meta.get_all("Metadata-Version", [])
            dynamic = {field.strip().lower() for field in meta.get_all("Dynamic", [])}
            license_fields = {"license", "license-expression", "license-file", "classifier"}
            if (len(versions) != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+", versions[0])
                    or tuple(map(int, versions[0].split("."))) < (2, 2)
                    or dynamic & license_fields):
                raise ValueError("sdist license metadata is not reliable")
            files = [f.partition("/")[2] for f in files]
        package = _describe_python_metadata(meta, meta["Version"], files, sdist=not wheel)
        package["distribution_type"] = "wheel" if wheel else "sdist"
        return package

    if wheel or path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            return read_metadata([f.filename for f in archive.infolist() if not f.is_dir()],
                                 archive.read)
    with tarfile.open(path) as archive:
        members = [m.name for m in archive.getmembers() if m.isfile()]

        def read_member(name: str) -> bytes:
            with archive.extractfile(name) as handle:
                return handle.read()

        return read_metadata(members, read_member)


def cmd_collect_distributions(args: argparse.Namespace) -> int:
    try:
        from packaging.markers import default_environment
        from packaging.version import Version
    except ImportError as exc:
        raise SystemExit("collect-distributions requires packaging") from exc

    lock = Path(args.lock)
    lock_path = lock.resolve()
    marker_keys = default_environment().keys()
    installed: set[tuple[str, str]] = set()
    environments = []
    for path in Path(args.inputs).rglob("*.json"):
        part = json.loads(path.read_text(encoding="utf-8"))
        if (part["scope"] != args.scope or part["ecosystem"] != "pypi"
                or part["platform"] == _ARCHIVE_PLATFORM or not part.get("lock")
                or Path(part["lock"]).resolve() != lock_path):
            continue
        environment = part.get("marker_environment")
        if (not isinstance(environment, dict) or environment.keys() != marker_keys
                or any(not isinstance(value, str) for value in environment.values())):
            raise SystemExit(f"{path}: installed collection needs a complete marker environment")
        environments.append(environment)
        installed.update((p["name"], p["version"]) for p in part["packages"])

    if not environments:
        raise SystemExit(f"{args.scope}: no installed collection matches {lock}")

    packages = []
    for (name, version), hashes in sorted(excluded_pins(lock, installed, environments).items()):
        pin = f"{name}=={version}"
        if not hashes:
            raise SystemExit(f"{pin}: no SHA-256 hashes in {lock}")
        with tempfile.TemporaryDirectory() as temp:
            try:
                archive = download_distribution(name, version, hashes, Path(temp))
            except Exception as exc:
                raise SystemExit(f"{pin}: distribution download failed: {exc}") from exc
            try:
                with archive.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if digest not in hashes:
                    raise ValueError(f"SHA-256 hash mismatch: {digest} is not pinned in {lock}")
                package = describe_archive(archive)
                if package["name"] != name or Version(package["version"]) != Version(version):
                    raise ValueError(f"archive metadata identifies {package['name']}=={package['version']}")
            except Exception as exc:
                raise SystemExit(f"{pin}: cannot read distribution: {exc}") from exc
        package["version"] = version
        packages.append(package)

    _write_collection(args, "pypi", packages, platform_label=_ARCHIVE_PLATFORM)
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
        # The legacy array does not say "and" or "or"; read it as "and".
        declared = " AND ".join(types) or None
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


# Marks a record built from installed copies that disagree about their license.
_CONFLICTING_COPIES = "conflicting copies: "


def _merge_npm_copies(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """One record for two installed copies with the same name and version.

    Copies of one registry package are identical. If two copies declare
    different licenses they are not the same package, and neither may stand
    for the other. The record then carries a statement that names every
    version of the claim and resolves to no license at all, so the scan
    fails until someone looks.
    """
    merged = dict(first)
    one, other = first["license_expression"], second["license_expression"]
    if one != other:
        earlier = one[len(_CONFLICTING_COPIES):] if (one or "").startswith(_CONFLICTING_COPIES) else repr(one)
        merged["license_expression"] = f"{_CONFLICTING_COPIES}{earlier} | {other!r}"
    for field in ("license_files", "binaries"):
        merged[field] = sorted(set(first[field]) | set(second[field]))
    return merged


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
                    key = (package["name"], package["version"])
                    found[key] = _merge_npm_copies(found[key], package) if key in found else package
                pending.append(candidate / "node_modules")
    return [found[key] for key in sorted(found)]


def cmd_collect_npm(args: argparse.Namespace) -> int:
    packages = iter_npm_packages(Path(args.root))
    if not packages:
        print(f"no packages found under {args.root}/node_modules", file=sys.stderr)
        return 1
    _write_collection(args, "npm", packages)
    return 0


def _write_collection(args: argparse.Namespace, ecosystem: str, packages: list[dict[str, Any]],
                      *, platform_label: str | None = None, environment: dict[str, str] | None = None) -> None:
    payload = {
        "scope": args.scope,
        "title": args.title,
        "ecosystem": ecosystem,
        "lock": getattr(args, "lock", None),
        "exclude_lock": getattr(args, "exclude_lock", None),
        "allow_empty": bool(getattr(args, "allow_empty", False)),
        "platform": platform_label or platform.system(),
        "python": platform.python_version(),
        "packages": packages,
    }
    if environment is not None:
        payload["marker_environment"] = environment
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
        pins: set[tuple[str, str]] | None = None
        optional_pins: set[tuple[str, str]] = set()
        lock_problems: list[str] = []
        if first.get("lock"):
            lock_text = (repo / first["lock"]).read_text(encoding="utf-8")
            if first["ecosystem"] == "npm":
                pins, optional_pins, lock_problems = parse_npm_lock(lock_text)
            else:
                pins = parse_lock(lock_text)
        pin_names = {name for name, _ in pins} if pins is not None else set()
        excluded = (
            parse_lock((repo / first["exclude_lock"]).read_text(encoding="utf-8"))
            if first.get("exclude_lock")
            else set()
        )
        excluded_names = {name for name, _ in excluded}
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        unexpected: set[str] = set()
        changed: set[str] = set()
        for part in parts:
            for package in part["packages"]:
                name, version = package["name"], package["version"]
                if part["ecosystem"] == "pypi" and pins is not None:
                    if name not in pin_names:
                        if name not in _INSTALLER_PACKAGES:
                            unexpected.add(f"{name} {version} ({part['platform']})")
                        continue
                elif part["ecosystem"] == "pypi":
                    if (name, version) in excluded:
                        continue  # belongs to the excluded lock's scope, unchanged
                    if name in excluded_names:
                        # Installing this scope replaced a locked package: it
                        # is part of this scope now, and worth saying so.
                        changed.add(f"{name} {version} ({part['platform']})")
                    elif name in _INSTALLER_PACKAGES:
                        continue
                entry = merged.setdefault((name, version), {**package, "platforms": []})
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
            missing = sorted(f"{n}=={v}" for n, v in pins - scanned)
            covered = len(pins) - len(missing)
            problems += [f"pinned in {first['lock']} but not scanned: {m}" for m in missing]
            skipped = sorted(f"{n}=={v}" for n, v in (pins - scanned) & optional_pins)
            if skipped:
                problems.append(
                    f"optional in {first['lock']} and installed on no scanned platform, so the "
                    "license was not read: " + ", ".join(skipped)
                )
            problems += [f"{first['lock']}: {p}" for p in lock_problems]
            problems += [
                f"installed at a version {first['lock']} does not pin: {p['name']} {p['version']}"
                for p in packages if (p["name"], p["version"]) not in pins
            ]
            problems += [f"installed but not pinned in {first['lock']}: {u}" for u in sorted(unexpected)]
        problems += [
            f"installing this scope changed a package pinned in {first['exclude_lock']}: {c}"
            for c in sorted(changed)
        ]
        if not packages and not all(part.get("allow_empty") for part in parts):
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
            "platforms": sorted({p["platform"] for p in parts
                                 if p["platform"] != _ARCHIVE_PLATFORM or p["packages"]}),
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
              "| Scope | Id | Packages | Lock pins scanned | Platforms or distribution | Result |",
              "|---|---|---:|---|---|---|"]
    for scope in scopes:
        pins = "not locked" if scope["pins"] is None else f"{scope['pins_covered']} of {scope['pins']}"
        lines.append(
            f"| {scope['title']} | {scope['scope']} | {len(scope['packages'])} | {pins} | "
            f"{', '.join(scope['platforms'])} | {'FAIL' if scope['problems'] else 'pass'} |"
        )

    lines += ["", "## Needs attention", ""]
    lines += [f"- {p}" for p in problems] or ["Nothing: every package resolved to an allowed license."]

    archives = [
        f"- {p['name']} {p['version']} ({scope['scope']}): read from a pinned "
        f"{p['distribution_type']} (not installed)."
        for scope in scopes for p in scope["packages"] if "distribution_type" in p
    ]
    if archives:
        lines += ["", "## Read from distributions", "", *archives]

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


def policy_changes(base: Policy | None, head: Policy) -> list[str]:
    """What a pull request changes in the policy, for a reviewer to see."""
    if base is None:
        return ["the policy file is new in this change"]
    changes: list[str] = []
    added = sorted(set(head.allow) - set(base.allow))
    removed = sorted(set(base.allow) - set(head.allow))
    shown = {a.lower(): a for a in head.allow_display + base.allow_display}
    if added:
        changes.append("licenses added to the allow list: " + ", ".join(shown[a] for a in added))
    if removed:
        changes.append("licenses removed from the allow list: " + ", ".join(shown[a] for a in removed))
    for name in sorted(set(head.overrides) | set(base.overrides)):
        before, after = base.overrides.get(name), head.overrides.get(name)
        if before != after:
            verb = "added" if before is None else "removed" if after is None else "changed"
            changes.append(f"override {verb}: {name}"
                           + (f" -> {after['license']} (version {after['version']})" if after else ""))
    return changes


def cmd_report(args: argparse.Namespace) -> int:
    policy = Policy.load(Path(args.policy))
    changes: list[str] = []
    if args.base_policy:
        base_path = Path(args.base_policy)
        has_base = base_path.is_file() and base_path.read_text(encoding="utf-8").strip()
        changes = policy_changes(Policy.load(base_path) if has_base else None, policy)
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
    if changes:
        markdown += "\n".join(
            ["## Policy changes in this pull request", "",
             "This change edits the policy the scan enforces. Review these on their own merits:", ""]
            + [f"- {c}" for c in changes] + [""])
    if args.markdown:
        Path(args.markdown).write_text(markdown, encoding="utf-8")
    if args.json:
        Path(args.json).write_text(
            json.dumps({"commit": commit, "generated": when, "allow": policy.allow_display,
                        "policy_changes": changes, "problems": problems, "scopes": scopes},
                       indent=1) + "\n",
            encoding="utf-8",
        )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")

    for scope in scopes:
        print(f"{scope['title']}: {len(scope['packages'])} packages, "
              f"{len(scope['problems'])} problems")
    for change in changes:
        print(f"::warning::License policy change: {change}")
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
    collect.add_argument("--allow-empty", action="store_true",
                         help="the scope may legitimately contain no packages")
    collect.set_defaults(func=cmd_collect)

    distributions = sub.add_parser("collect-distributions",
                                   help="read pinned archives for uncovered, marker-excluded pins")
    scope_args(distributions)
    distributions.add_argument("--lock", required=True, help="lock file that defines the scope")
    distributions.add_argument("--inputs", required=True, help="directory of installed collections")
    distributions.set_defaults(func=cmd_collect_distributions)

    npm = sub.add_parser("collect-npm", help="record license metadata of a node_modules tree")
    scope_args(npm)
    npm.add_argument("--root", required=True, help="directory that contains node_modules")
    npm.add_argument("--lock", help="package-lock.json the tree was installed from (repo-relative)")
    npm.set_defaults(func=cmd_collect_npm)

    report = sub.add_parser("report", help="apply the policy and write the report")
    report.add_argument("--policy", required=True)
    report.add_argument("--inputs", required=True, help="directory of collected JSON files")
    report.add_argument("--repo", default=".", help="repository root, to read lock files")
    report.add_argument("--require-scope", action="append", default=[],
                        help="fail unless this scope has results (repeatable)")
    report.add_argument("--base-policy",
                        help="the policy file on the base branch; differences are reported")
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
