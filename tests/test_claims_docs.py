"""Tests for mechanical claim extraction from markdown (Tier A)."""

import textwrap

import pytest

from osoji.claims_docs import DocClaim, extract_doc_claims, is_placeholder


def _claims(md: str) -> list[DocClaim]:
    return extract_doc_claims("docs/guide.md", textwrap.dedent(md))


def test_extracts_npm_and_pnpm_script_claims_with_ecosystem():
    claims = _claims("""\
        Build with `npm run build:packages`, then run `pnpm run test:ui`.

        ```bash
        pnpm test:e2e
        yarn lint
        ```
        """)
    scripts = [(c.name, c.ecosystem, c.in_fence, c.line) for c in claims if c.kind == "script_exists"]
    assert ("build:packages", "npm", False, 1) in scripts
    assert ("test:ui", "npm", False, 1) in scripts
    assert ("test:e2e", "npm", True, 4) in scripts
    assert ("lint", "npm", True, 5) in scripts


def test_package_manager_builtins_are_not_script_claims():
    claims = _claims("Run `npm install` then `pnpm install --frozen-lockfile` and `npm ci`.\n")
    assert [c for c in claims if c.kind == "script_exists"] == []


def test_pnpm_run_options_are_not_script_names():
    claims = _claims("`pnpm run -r --if-present build:adapter`")
    assert [c.name for c in claims if c.kind == "script_exists"] == []


def test_partial_script_names_and_words_inside_assignments_are_not_instructions():
    claims = _claims('Run `npm run build:*`, `npm run package/task` or `make MSG="first second last" work`.')
    assert [(c.name, c.instruction) for c in claims] == [
        ("build:", False), ("package", False), ("second", False),
    ]


def test_instruction_is_scoped_to_the_invocation():
    claims = _claims("Run `rm -f out.log && make check`, `make CC=gcc build` or `> npm test`.")
    assert [(c.name, c.instruction) for c in claims] == [
        ("check", False), ("build", True), ("test", True),
    ]
    assert all(c.modality == "exact" for c in claims)


def test_quoted_make_assignments_with_different_shell_targets_are_not_instructions():
    claims = _claims('Run `make CC="ccache gcc" build` or `make TESTARGS="-k smoke -v" test`.\n')
    assert [(c.name, c.instruction) for c in claims] == [("smoke", False)]


def test_unclosed_quotes_do_not_mark_commands_as_instructions():
    claims = _claims('Run `make FOO="unclosed check` or `npm run build "unclosed`.\n')
    assert [(c.name, c.instruction) for c in claims] == [("check", False), ("build", False)]


def test_duplicate_script_mentions_keep_instructions_and_explicit_runs():
    claims = _claims("""\
        Instead of `cd client && make check`, run `make check`.
        | `npm run test --workspace=client` | `npm test` |
        `pnpm lint` or `pnpm run lint --filter client`
        `pnpm run lint --filter client` or `pnpm lint`
    """)
    assert [(c.line, c.name) for c in claims] == [(1, "check"), (2, "test"), (3, "lint"), (4, "lint")]
    assert all(c.instruction and c.explicit_run for c in claims)


def test_only_the_invoked_runner_is_an_instruction():
    claims = _claims("`npm run cli -- make check` and `echo npm run build`")
    assert [(c.name, c.instruction) for c in claims] == [
        ("cli", True), ("check", False), ("build", False),
    ]


def test_whole_shell_fence_must_be_runner_commands():
    claims = _claims("""\
        ```console
        # local checks
        $ make -j4 check  # parallel

        > yarn run lint
        ```
        ~~~sh
        make check
        npm run lint
        output
        ~~~
    """)
    assert [(c.name, c.instruction) for c in claims] == [
        ("check", True), ("lint", True), ("check", False), ("lint", False),
    ]


@pytest.mark.parametrize("line", [
    'npm error Missing script: "test"', "npm install", "pnpm run -r build", "make -j4",
])
def test_runner_line_without_a_script_claim_disqualifies_the_fence(line):
    claims = _claims(f"```sh\nnpm test\n{line}\n```")
    assert [(c.name, c.instruction) for c in claims] == [("test", False)]


def test_transcript_output_rules_out_instructions_and_preserves_claims():
    claims = _claims("""\
        ```console
        $ npm test
        npm error Missing script: "test"
        ```

        ```console
        $ yarn test
        yarn run v1.22.19
        ```

        ```sh
        make check
        > npm test
        ```
    """)
    assert [(c.line, c.name, c.instruction) for c in claims] == [
        (2, "test", False), (7, "test", False), (8, "v1.22.19", False),
        (12, "check", False), (13, "test", False),
    ]


def test_instruction_does_not_replace_creation_modality():
    claims = _claims("Create `src/x.ts` with `make scaffold`.")
    assert [(c.name, c.modality, c.instruction) for c in claims] == [
        ("scaffold", "creation", True), ("src/x.ts", "creation", False),
    ]


def test_extracts_make_targets():
    claims = _claims("Type `make docker-e2e` to run the suite.\n")
    assert [(c.name, c.ecosystem) for c in claims if c.kind == "script_exists"] == [("docker-e2e", "make")]


def test_extracts_repo_relative_path_claims_from_backticks():
    claims = _claims("""\
        See `src/server/tool-schemas.ts` and the `docs/architecture/` folder.
        The entry point is `packages/mcp-debugger/dist/index.js`.
        """)
    paths = sorted(c.name for c in claims if c.kind == "path_exists")
    assert paths == ["docs/architecture", "packages/mcp-debugger/dist/index.js", "src/server/tool-schemas.ts"]


def test_rejects_placeholders_urls_absolute_and_bare_words():
    claims = _claims("""\
        Use `path/to/your/file.ts` or `<project>/src/x.ts` or `src/**/*.ts` or `${ROOT}/a.ts`.
        Open `https://example.com/docs/x.md` or `/usr/local/bin/node` or `C:\\Users\\me\\a.ts`.
        Call `initialize` and pass `--stdio`.
        """)
    assert claims == []
    assert is_placeholder("path/to/file") is True
    assert is_placeholder("src/a.ts") is False


def test_claim_carries_source_span_and_text():
    claims = _claims("Edit `packages/shared/README.md` first.\n")
    (claim,) = claims
    assert claim.doc_path == "docs/guide.md"
    assert claim.line == 1
    assert claim.text == "packages/shared/README.md"
    assert claim.in_fence is False


def test_prose_command_words_outside_backticks_are_not_script_claims():
    # Regression for fix round 1, finding 1: "make sure" and "pnpm -r" are
    # ordinary English, not commands, when they appear un-backticked in prose.
    claims = _claims(
        "Always make sure the cache is warm, then pnpm -r build.\n"
    )
    assert claims == []


def test_backticked_prose_command_is_still_extracted():
    # Companion to the above: a *backticked* command in prose is still a
    # claim -- only raw, un-backticked prose is excluded.
    claims = _claims("Then run `npm run build`.\n")
    scripts = [(c.name, c.ecosystem) for c in claims if c.kind == "script_exists"]
    assert scripts == [("build", "npm")]


def test_strips_line_and_anchor_suffixes_from_path_claim_name():
    # Regression for fix round 1, finding 2: a `:line` or `#anchor` suffix
    # is part of how the doc points at the file, not part of the path
    # itself -- `name` should match what a path registry holds, while
    # `text` keeps the literal token as written.
    claims = _claims("See `src/a.ts:42` and `docs/guide.md#usage`.\n")
    by_name = {c.name: c.text for c in claims if c.kind == "path_exists"}
    assert by_name == {
        "src/a.ts": "src/a.ts:42",
        "docs/guide.md": "docs/guide.md#usage",
    }


def test_strips_line_range_and_trailing_slash_before_anchor():
    claims = _claims(
        "See `src/a.ts:10-20` and `docs/architecture/#overview`.\n"
    )
    names = sorted(c.name for c in claims if c.kind == "path_exists")
    assert names == ["docs/architecture", "src/a.ts"]


def test_scoped_package_name_is_not_a_path_claim():
    # A leading `@` marks a package scope/handle in every ecosystem (npm,
    # some Python/Go tooling) -- never a relative repo path. Same principle
    # as the existing `~` exclusion.
    claims = _claims(
        "The image vendors CodeLLDB under `@debugmcp/codelldb-common`, "
        "resolved via `CODELLDB_PATH`.\n"
    )
    assert [c for c in claims if c.kind == "path_exists"] == []


def test_package_manager_flag_after_pm_name_is_not_a_script_claim():
    # `pnpm --filter <pkg> build` -- `--filter` is a pnpm CLI flag, not a
    # script name. Only npm requires `run`; pnpm/yarn allow a bare script
    # name directly after the package manager, but a `-`-prefixed token is
    # never a script name in any package manager.
    claims = _claims("Run `pnpm --filter @debugmcp/mcp-debugger build`.\n")
    assert [c for c in claims if c.kind == "script_exists"] == []


def test_extracts_path_claim_from_markdown_link_target():
    # Real doc line (mcp-debugger docs/architecture/README.md:278): a footer
    # pointer written as a markdown link, not a backtick span.
    claims = _claims(
        "For the refactoring history, see "
        "[refactoring-summary.md](./refactoring-summary.md).\n"
    )
    names = [(c.name, c.kind) for c in claims if c.kind == "path_exists"]
    assert ("refactoring-summary.md", "path_exists") in names


def test_markdown_link_to_url_or_anchor_is_not_a_path_claim():
    claims = _claims(
        "See the [project homepage](https://example.com/docs) or "
        "[jump to usage](#usage).\n"
    )
    assert [c for c in claims if c.kind == "path_exists"] == []


def test_extracts_bare_path_argument_from_fenced_shell_line():
    # Real doc line (mcp-debugger CONTRIBUTING.md:189): a fenced ```bash```
    # block naming a test file with no backticks around it.
    claims = _claims("""\
        ```bash
        npx vitest run tests/unit/session/session-manager.test.ts
        ```
        """)
    names = [(c.name, c.kind, c.in_fence) for c in claims if c.kind == "path_exists"]
    assert ("tests/unit/session/session-manager.test.ts", "path_exists", True) in names


def test_fenced_shell_flag_or_assignment_token_is_not_a_path_claim():
    # A `VAR=value` assignment or `--flag=value` token that happens to
    # contain a "/" is not a path argument -- same principle as excluding
    # `-`-prefixed flags from script names.
    claims = _claims("""\
        ```bash
        MCP_WORKSPACE_ROOT=/workspace/project run.sh
        ```
        """)
    assert [c for c in claims if c.kind == "path_exists"] == []


def test_same_name_in_two_ecosystems_on_one_line_yields_two_claims():
    # Fix round 4, finding 4: the dedup key omitted the ecosystem, so `make
    # test` and `npm test` on one line collapsed into a single claim and the
    # other was never verified -- a silent coverage hole, not a visible error.
    claims = _claims("Run `make test` or `npm test`.\n")
    assert sorted((c.name, c.ecosystem) for c in claims if c.kind == "script_exists") == [
        ("test", "make"),
        ("test", "npm"),
    ]


def test_bare_directory_name_with_only_a_trailing_slash_is_not_a_path_claim():
    # Fix round 4: `_looks_like_repo_path` required a "/" but tested the raw
    # token, while `_norm_path` strips a trailing slash -- so ASCII-tree
    # entries like `shadow/` became bare-word path claims, exactly the shape
    # the module's own comment says is too ambiguous to check.
    claims = _claims("""\
        The layout is:

        - `shadow/` -- generated docs
        - `facts/` -- extracted facts
        """)
    assert [c for c in claims if c.kind == "path_exists"] == []


def test_directory_claim_with_a_real_separator_survives_the_trailing_slash_rule():
    claims = _claims("See the `docs/architecture/` folder.\n")
    assert [c.name for c in claims if c.kind == "path_exists"] == ["docs/architecture"]


# --- rulings wave: the creation-instruction guard ----------------------------


def test_creation_instruction_marks_the_claim_creation_modality():
    # An instruction to create the artifact does not assert that it exists;
    # a how-to that says "Create `x` with:" is right precisely while `x` is
    # absent, so verifying it against the checkout inverts its meaning.
    claims = _claims("Create `src/handlers/new_tool.ts` with:\n")
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.name == "src/handlers/new_tool.ts"
    assert claim.modality == "creation"


def test_a_pointer_to_an_existing_artifact_keeps_exact_modality():
    claims = _claims("See `src/handlers/tool.ts`\n")
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.modality == "exact"


def test_creation_verbs_are_matched_as_whole_words_case_insensitively():
    for line in ("Add `docs/new-page.md` to the index.\n",
                 "Then SAVE `config/local.json` alongside it.\n",
                 "Run mkdir and put `assets/logo/icon.svg` there.\n"):
        claims = [c for c in _claims(line) if c.kind == "path_exists"]
        assert claims and all(c.modality == "creation" for c in claims), line
    # "created"/"describes" are not the imperative: past tense and prose
    # describe a state, they do not instruct the reader to make something.
    claims = [c for c in _claims("The generator created `dist/out.js` already.\n")
              if c.kind == "path_exists"]
    assert [c.modality for c in claims] == ["exact"]


# --- rulings wave: bare package-manager words --------------------------------


def test_bare_pnpm_or_yarn_word_is_marked_not_explicitly_run():
    # `pnpm vitest` may run a node_modules/.bin binary rather than a declared
    # script -- the two are indistinguishable from the doc line alone.
    claims = _claims("Run `pnpm vitest` or `yarn tsc`.\n")
    assert [(c.name, c.explicit_run) for c in claims if c.kind == "script_exists"] == [
        ("vitest", False), ("tsc", False),
    ]


def test_explicit_run_and_npm_aliases_stay_decidable():
    claims = _claims("Run `pnpm run vitest`, `yarn run lint`, `npm run build` or `npm test`.\n")
    assert all(c.explicit_run for c in claims if c.kind == "script_exists")
    assert sorted(c.name for c in claims if c.kind == "script_exists") == [
        "build", "lint", "test", "vitest",
    ]


def test_make_target_is_explicitly_run():
    claims = _claims("Type `make docker-e2e`.\n")
    assert [(c.name, c.explicit_run) for c in claims if c.kind == "script_exists"] == [
        ("docker-e2e", True),
    ]


def test_npm_script_aliases_stay_decidable_under_every_package_manager():
    # `test`/`start` are `run` aliases in pnpm and yarn exactly as in npm --
    # they cannot resolve to a node_modules/.bin binary, so they stay
    # decidable whichever package manager the doc names.
    claims = _claims("Run `pnpm test` or `yarn start`.\n")
    assert [(c.name, c.explicit_run) for c in claims if c.kind == "script_exists"] == [
        ("test", True), ("start", True),
    ]


# --- rulings fix wave: doc-relative resolution -------------------------------


def test_claim_carries_the_doc_directory():
    # `_claims` fixes doc_path at "docs/guide.md" -- every claim it produces
    # should know its doc lives under "docs", so the verifier can resolve a
    # relative token against that directory instead of only the repo root.
    claims = _claims("See `src/server.ts`.\n")
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.doc_dir == "docs"


def test_claim_at_the_repo_root_has_an_empty_doc_dir():
    claims = extract_doc_claims("README.md", "See `src/server.ts`.\n")
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.doc_dir == ""


def test_claim_at_a_nested_doc_path_has_the_full_parent_as_doc_dir():
    claims = extract_doc_claims(
        "packages/adapter-dotnet/docs/README.md", "See `src/DotnetDebugAdapter.ts`.\n"
    )
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.doc_dir == "packages/adapter-dotnet/docs"


def test_markdown_link_target_is_marked_from_link():
    claims = _claims(
        "For the refactoring history, see "
        "[refactoring-summary.md](./refactoring-summary.md).\n"
    )
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.from_link is True


def test_backtick_path_claim_is_not_marked_from_link():
    claims = _claims("See `src/server.ts`.\n")
    (claim,) = [c for c in claims if c.kind == "path_exists"]
    assert claim.from_link is False



def test_shell_comment_in_a_fence_is_not_a_make_claim():
    # Review finding (PR #206): `# make sure ...` inside a bash fence became a
    # `make sure` script claim graded error on any repo with a Makefile.
    claims = _claims("```bash\n# make sure you run this from the repo root\nmake test  # the suite\n```\n")
    assert [(c.name, c.ecosystem) for c in claims if c.kind == "script_exists"] == [("test", "make")]


def test_make_assignments_and_option_arguments_are_not_targets():
    claims = _claims("Run `make DEBUG=1 test`, `make -C build all`, `make -j 4 lint`, `make -j4 CC=clang` and `make`.\n")
    assert [c.name for c in claims if c.kind == "script_exists"] == ["test", "all", "lint"]


def test_strips_line_and_column_suffixes_from_path_claim_name():
    # Compiler and linter output is `file:line:col`; the claim is about the file.
    claims = _claims("The error points at `src/foo.ts:12:5`.\n")
    assert [(c.name, c.text) for c in claims if c.kind == "path_exists"] == [("src/foo.ts", "src/foo.ts:12:5")]
