"""Mechanical claim extraction from markdown (Tier A of decisions/0031).

Only literal, checkable claims are extracted here: a script a doc tells the
reader to run, a repo-relative path a doc names. Anything that reads as a
placeholder, URL, absolute path, glob or shell expansion is not a claim.
Prose claims that need judgement (behaviour, signatures, counts) are Tier B
and are not this module's job.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace

# `npm run x`, `pnpm run x`, `yarn run x`, `pnpm x`, `yarn x`, `npm test|start`
_SCRIPT_RE = re.compile(
    r"\b(?P<pm>npm|pnpm|yarn)\s+(?:run\s+(?P<run>[\w:.\-]+)|(?P<bare>[\w:.\-]+))"
)
# A make invocation is the word followed by at least one argument; the
# target is picked out of the arguments by `_make_target` (options, the
# argument an option consumes, and VAR=value assignments are not targets).
_MAKE_RE = re.compile(r"\bmake\b(?P<args>(?:[ \t]+\S+)+)")
# GNU make options that consume the following token.
_MAKE_OPTS_WITH_ARG = {
    "-C", "-f", "-I", "-o", "-W", "--directory", "--file", "--makefile",
    "--include-dir", "--old-file", "--assume-old", "--new-file", "--what-if",
    "--assume-new", "--eval",
}
_MAKE_TARGET_RE = re.compile(r"[A-Za-z_][\w.\-]*")
# A trailing shell comment is not part of the command the reader runs
# (`# make sure ...` in a bash fence names no target).
_SHELL_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")

_PROMPT_RE = re.compile(r"^\s*(?:[$>]\s+)?")
_MAKE_SELECTORS = {"--file", "--makefile", "--directory"}
# GNU make accepts short switches in a group, e.g. -sCclient. Only
# argument-free switches can precede the selector in the same token.
_MAKE_SHORT_SELECTOR = re.compile(r"^-[bBmdehikLnpqrRsStvw]*[fC]")
_PM_SELECTORS = {
    "--prefix", "--dir", "--cwd", "--workspace", "--workspaces", "--workspace-root",
    "--include-workspace-root", "--filter", "--filter-prod", "-r", "--recursive",
}


def _pm_script_name(match: re.Match[str]) -> str | None:
    """The script named by a package-manager command, if it names one."""
    name = match.group("run") or match.group("bare")
    if name.startswith("-") or name in _PM_BUILTINS:
        return None
    if match.group("bare") and match.group("pm") == "npm" and name not in _NPM_SCRIPT_ALIASES:
        return None
    return name


def _plain_runner_start(source: str) -> int | None:
    """Offset of the command itself, never a runner mentioned in an argument."""
    start = _PROMPT_RE.match(source).end()
    command = source[start:]
    make = _MAKE_RE.match(command)
    pm = _SCRIPT_RE.match(command)
    if not make and not (pm and _pm_script_name(pm)):
        return None
    # Accept simple shell words only. Do not interpret pipelines, substitutions,
    # redirections, continuations or compound commands as a single invocation.
    if re.search(r"[;&|<>()$`\\]", command):
        return None
    try:
        args = shlex.split(command)[1:]
    except ValueError:
        return None
    # Extraction also finds partial tokens and words inside quoted values.
    # Those matches cannot establish what the shell actually passes.
    if pm and pm.end() < len(command) and not command[pm.end()].isspace():
        return None
    if make:
        target = _make_target(make.group("args").split())
        if target is None or target != _make_target(args):
            return None
    for arg in args:
        if arg == "--":
            break
        option = arg.partition("=")[0]
        if make and (option in _MAKE_SELECTORS or _MAKE_SHORT_SELECTOR.match(arg)):
            return None
        if pm and (option in _PM_SELECTORS or arg.startswith(("-C", "-w", "-W", "-F"))):
            return None
    return start


def _fence_instructions(lines: list[str], first: int) -> dict[int, int]:
    """Line to command offset, discarded as a unit on any unrecognized line."""
    offsets = {}
    prompted = None
    for i in range(first, len(lines)):
        if _FENCE_RE.match(lines[i]):
            break
        source = _SHELL_COMMENT_RE.sub("", lines[i])
        if not source.strip():
            continue
        start = _plain_runner_start(source)
        if start is None:
            return {}
        # In a prompted transcript, unprompted output can resemble a command.
        has_prompt = bool(source[:start].strip())
        if prompted is not None and prompted != has_prompt:
            return {}
        prompted = has_prompt
        offsets[i + 1] = start
    return offsets


def _make_target(args: list[str]) -> str | None:
    """The first literal target of a ``make`` invocation, or None.

    Skips options, the argument an option consumes, ``VAR=value``
    assignments and bare numbers (``-j 4``); gives up on anything that is
    not a literal target name (``$(TARGET)``, ``./configure``).
    """
    skip_next = False
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            skip_next = tok in _MAKE_OPTS_WITH_ARG
            continue
        if "=" in tok or tok.isdigit():
            continue
        return tok if _MAKE_TARGET_RE.fullmatch(tok) else None
    return None
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_FENCE_RE = re.compile(r"^\s*(```|~~~)\s*(\S*)")
# `[label](target)` -- an inline markdown link. The target is everything up
# to whitespace (a link title, if any, follows a space) or the closing paren.
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)")
# A bare, unquoted whitespace-delimited token on a fenced command line --
# the same shape a backtick span already looks for, applied to code that
# marks itself as a command without also quoting the path in backticks.
_FENCE_TOKEN_RE = re.compile(r"\S+")
# Fence languages that are shell transcripts, where a bare argument is a
# command the reader is told to run -- not a language whose own syntax
# (an object literal, a JSON value, a type signature) would otherwise be
# misread as a path argument.
_SHELL_FENCE_LANGS = {"bash", "sh", "shell", "zsh", "console", "cmd", "bat", "powershell", "ps1"}

# Package-manager verbs that are never project scripts. Principle: a bare
# `pm <word>` is a script claim only when the word is not a verb the package
# manager itself defines; npm's `test`/`start` are script aliases.
_PM_BUILTINS = {
    "install", "i", "ci", "add", "remove", "rm", "uninstall", "update", "upgrade",
    "link", "unlink", "publish", "pack", "init", "exec", "dlx", "create", "cache",
    "config", "audit", "outdated", "why", "ls", "list", "info", "view", "login",
    "logout", "whoami", "version", "help", "run", "workspace", "workspaces", "dedupe",
    "prune", "rebuild", "store", "setup", "import", "patch", "fetch", "env", "up",
}
_NPM_SCRIPT_ALIASES = {"test", "start", "stop", "restart"}

_PLACEHOLDER_SEGMENTS = {"path", "to", "your", "my", "some", "example", "foo", "bar"}

# Principle: instructions to create do not assert existence. A line that tells
# the reader to make the artifact ("Create `src/x.ts` with:", "save it as
# `config/local.json`") is correct precisely *while* the artifact is absent,
# so checking it against the checkout inverts the doc's meaning. The verb is
# what separates the two readings, and it is looked for as a whole word so
# that past-tense and derived forms ("created", "generator") -- which describe
# a state rather than instruct -- are left alone.
_CREATION_RE = re.compile(
    r"\b(?:create|add|new|save|write|generate|mkdir|touch|put|place|scaffold)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DocClaim:
    kind: str                # "script_exists" | "path_exists"
    name: str                # the script name or normalized relative path
    doc_path: str
    line: int                # 1-based
    text: str                # the literal token as written
    ecosystem: str | None    # "npm" | "make" | None
    in_fence: bool
    # "exact": the doc points at an artifact it says is there.
    # "creation": the same line instructs the reader to create it, so the
    # line asserts nothing about the current checkout (see _CREATION_RE).
    # Appended with a default so the positional order above is unchanged.
    modality: str = "exact"
    # False for a bare `pnpm <word>` / `yarn <word>`: those package managers
    # fall back to a node_modules/.bin binary when no script of that name is
    # declared, so the doc line does not by itself claim a script exists.
    # True for every explicit `run` form, npm's script aliases and make.
    explicit_run: bool = True
    # The doc's own parent directory ("" at the repo root). A path claim
    # resolves relative to this directory before it resolves relative to the
    # repo root -- see tier_a.py's doc-relative candidate resolution.
    # Appended with a default so the positional order above is unchanged.
    doc_dir: str = ""
    # True when the claim was read from a markdown link target
    # (`[label](target)`) rather than a backtick span or fenced command
    # line. A markdown link resolves relative to the file that contains it
    # by convention, dot-prefix or not -- unlike a bare backticked path,
    # which is ambiguous between "relative to this doc" and "relative to
    # the repo root" until the verifier tries both.
    from_link: bool = False
    # A standalone invocation here, in an inline span or a runner-only shell fence.
    instruction: bool = False


def is_placeholder(token: str) -> bool:
    if any(ch in token for ch in "<>{}$*"):
        return True
    if "..." in token:
        return True
    segments = [s.lower() for s in token.replace("\\", "/").split("/")]
    return any(seg in _PLACEHOLDER_SEGMENTS for seg in segments)


def _looks_like_repo_path(token: str) -> bool:
    t = token.strip()
    if not t or is_placeholder(t):
        return False
    # A leading `@` marks a package scope/handle in every ecosystem (npm,
    # several Python/Go tools) -- never a relative repo path, same principle
    # as the `~` (home dir) exclusion below.
    if "://" in t or t.startswith(("/", "~", "\\", "@")) or re.match(r"^[A-Za-z]:[\\/]", t):
        return False
    if t.startswith("-") or " " in t:
        return False
    # `KEY=value` (an env-var assignment) or `--flag=value` is a name/value
    # pair, not a path argument, even when the value side contains a "/" --
    # same principle as excluding a bare `-`-prefixed flag.
    if "=" in t:
        return False
    # A separator is required. Bare `name.ext` tokens are ambiguous with dotted
    # identifiers (`process.env`, `Client.close`) and would produce false
    # "nonexistent path" findings; they are left to a later, registry-aware
    # extraction. Losing `README.md`-style bare claims costs little recall.
    # The separator has to survive normalization: a trailing slash is
    # punctuation marking "this is a directory" (`shadow/`, `findings/` in an
    # ASCII tree), not a path separator, and `_norm_path` strips it -- so a
    # token whose only "/" is the trailing one is a bare word by the time it
    # reaches the registry, and is excluded by the same principle.
    return "/" in t.rstrip("/")


def _norm_path(token: str) -> str:
    s = token.replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    # A doc that names `src/a.ts:42` or `docs/guide.md#usage` is still making
    # a claim about the file, not about a token that happens to include the
    # line/anchor suffix — strip the suffix so the claim's `name` matches the
    # registry entry. `text` (the literal token as written) is left alone.
    # Suffix-stripping runs before the trailing-slash strip so a trailing
    # slash left behind by an anchor (`docs/architecture/#overview`) is
    # still removed.
    # `file:line`, `file:line-line` and compiler-style `file:line:col`.
    s = re.sub(r"(?::\d+)+(?:-\d+)?$", "", s)
    s = re.sub(r"#[^/]*$", "", s)
    return s.rstrip("/")


def extract_doc_claims(doc_path: str, content: str) -> list[DocClaim]:
    claims: list[DocClaim] = []
    # The parent directory of the doc itself, forward-slashed and rooted at
    # "" -- the base a relative path claim on this doc resolves against
    # before it resolves against the repo root.
    norm_doc_path = doc_path.replace("\\", "/")
    doc_dir = norm_doc_path.rsplit("/", 1)[0] if "/" in norm_doc_path else ""
    # The ecosystem is part of the claim's identity: `make test` and `npm test`
    # on one line are two claims against two different namespaces, and a key
    # that omits it silently drops whichever came second.
    seen: dict[tuple[str, str, int, str | None], int] = {}
    in_fence = False
    fence_lang = ""
    fence_instructions: dict[int, int] = {}

    modality = "exact"

    def add(kind: str, name: str, line: int, text: str, eco: str | None,
            explicit_run: bool = True, from_link: bool = False,
            instruction: bool = False) -> None:
        key = (kind, name, line, eco)
        if key in seen:
            idx = seen[key]
            previous = claims[idx]
            claims[idx] = replace(
                previous, instruction=previous.instruction or instruction,
                explicit_run=previous.explicit_run or explicit_run,
            )
            return
        seen[key] = len(claims)
        claims.append(
            DocClaim(kind, name, doc_path, line, text, eco, in_fence, modality,
                     explicit_run, doc_dir, from_link, instruction)
        )

    lines = content.splitlines()
    for i, raw in enumerate(lines, start=1):
        modality = "creation" if _CREATION_RE.search(raw) else "exact"
        fence_m = _FENCE_RE.match(raw)
        if fence_m:
            in_fence = not in_fence
            fence_lang = fence_m.group(2).lower() if in_fence else ""
            fence_instructions = _fence_instructions(lines, i) if fence_lang in _SHELL_FENCE_LANGS else {}
            continue

        # A command is "a script a doc tells the reader to run" — that's a
        # fenced code line, or a backtick span in prose. Ordinary prose
        # ("make sure", "pnpm monorepo") is never scanned for commands; only
        # what the doc marks as code is.
        command_sources = [raw] if in_fence else [m.group(1) for m in _BACKTICK_RE.finditer(raw)]
        for source in command_sources:
            source = _SHELL_COMMENT_RE.sub("", source)
            start = fence_instructions.get(i) if in_fence else _plain_runner_start(source)
            for m in _SCRIPT_RE.finditer(source):
                name = _pm_script_name(m)
                if name is None:
                    continue
                # `test`/`start` are `run` aliases in every package manager,
                # so they name a script wherever they appear. Any other bare
                # `pnpm x` / `yarn x` resolves to a script if one is declared
                # and to a node_modules/.bin binary otherwise.
                bare_word = bool(m.group("bare")) and name not in _NPM_SCRIPT_ALIASES
                add("script_exists", name, i, name, "npm", explicit_run=not bare_word,
                    instruction=m.start() == start)
            for m in _MAKE_RE.finditer(source):
                target = _make_target(m.group("args").split())
                if target is not None:
                    add("script_exists", target, i, target, "make", instruction=m.start() == start)

        for m in _BACKTICK_RE.finditer(raw):
            token = m.group(1).strip()
            if _SCRIPT_RE.search(token) or _MAKE_RE.search(token):
                continue  # already handled as a command
            if _looks_like_repo_path(token):
                add("path_exists", _norm_path(token), i, token, None)

        if in_fence:
            if fence_lang in _SHELL_FENCE_LANGS:
                # A fenced command line marks its whole content as code the
                # same way a backtick span marks a prose token as code -- a
                # bare (unquoted) argument here is as much a literal claim as
                # a backticked one, just without the extra punctuation.
                # Scoped to shell-transcript languages: an undeclared fence
                # is as likely to be an ASCII directory tree as a command,
                # and a typed-language fence (`typescript`, `json`) has its
                # own token grammar that reads nothing like a shell argument.
                for tok_m in _FENCE_TOKEN_RE.finditer(raw):
                    token = tok_m.group(0).strip("\"'(),;")
                    if _SCRIPT_RE.search(token) or _MAKE_RE.search(token):
                        continue  # already handled as a command
                    if _looks_like_repo_path(token):
                        add("path_exists", _norm_path(token), i, token, None)
        else:
            # A markdown link target is a claim about where the file lives,
            # the same as a backticked path -- just wrapped in `[label](...)`
            # instead of backticks. Only scanned in prose: fenced code has
            # its own syntax (e.g. array literals) that can coincidentally
            # look like `[...](...)`. URLs and in-page anchors are excluded
            # by the same repo-path heuristic and an explicit anchor check.
            for m in _MD_LINK_RE.finditer(raw):
                target = m.group(1).strip()
                if target.startswith("#"):
                    continue
                if _looks_like_repo_path(target):
                    add("path_exists", _norm_path(target), i, target, None, from_link=True)
    return claims
