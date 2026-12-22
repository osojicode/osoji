# osoji

**The garbage collector for your codebase**

[![PyPI version](https://img.shields.io/pypi/v/osojicode)](https://pypi.org/project/osojicode/)
[![Python 3.11+](https://img.shields.io/pypi/pyversions/osojicode)](https://pypi.org/project/osojicode/)
[![License](https://img.shields.io/github/license/osojicode/osoji)](https://github.com/osojicode/osoji/blob/main/LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/osojicode/osoji/ci.yml)](https://github.com/osojicode/osoji/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/osojicode/osoji/badge)](https://scorecard.dev/viewer/?uri=github.com/osojicode/osoji)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/12362/badge)](https://www.bestpractices.dev/projects/12362)

## What it does

osoji audits your codebase for dead code, stale documentation, misleading comments, and semantic contradictions. It produces structured, actionable findings — and ships with agent skill files that automate the entire triage-fix-feedback loop. Stop wasting time working around the garbage accumulating in your project.

## Quick start

```bash
pip install osojicode
export ANTHROPIC_API_KEY=your-key-here
osoji audit .
```

BYOK — you pay your LLM provider directly. No data leaves your machine except API calls.

## Agent workflow

osoji ships with bundled skill files that teach AI coding agents how to work with audit findings end-to-end:

1. **Audit** — `osoji audit .` scans your codebase
2. **Triage** — your agent classifies each finding as true positive, false positive, or informational
3. **Fix** — your agent applies fixes for confirmed issues and runs tests
4. **Improve** — your agent files GitHub issues on osoji for false positives and missed detections, improving detection for everyone

### Running the skills

**Claude Code** (slash commands):

```
/osoji-sweep          # Full end-to-end: audit, triage, fix, file issues
/osoji-triage         # Read-only triage: classify findings, produce report
```

**Other agents** — pipe skill content into your agent's prompt:

```bash
osoji skills show osoji-sweep | pbcopy    # macOS
osoji skills show osoji-sweep | clip      # Windows
osoji skills list                         # See all available skills
```

### Bundled skills

- **osoji-sweep** — Audit, triage every finding, fix true positives, file GitHub issues for pipeline improvements
- **osoji-triage** — Classify findings and produce a structured report without modifying any files

### Improving detection

osoji gets smarter the more people use it. When your agent finds a false positive or spots something osoji missed, the skill files help it file a structured issue automatically. Those issues improve detection for everyone — including you on your next audit.

## What it finds

- **Dead symbols** — unused exports, unreachable code
- **Dead parameters** — function args never passed by any caller
- **Stale documentation** — docs that drifted from the code they describe
- **Misleading comments** — outdated comments, inaccurate docstrings
- **Latent bugs** — unchecked returns, type confusion patterns
- **Obligation violations** — implicit string contracts broken across files
- **Unactuated config** — config fields declared but never enforced
- **Unused dependencies** — packages listed but never imported
- **Dead CI/CD** — stale pipeline jobs, unused Makefile targets
- **Orphaned files** — source files unreachable from any entry point
- **Nonexistent artifacts** — scripts and paths that docs name but the checkout does not declare (zero LLM cost)

## How it works

osoji generates shadow documentation to build a semantic model of your codebase, then compares that model against existing documentation and code structure. It uses tiered LLM analysis — cheap models for filtering, expensive models for deep verification — and produces structured JSON findings that agents and humans can act on. Analysis is semantic, not purely AST-based, so it works on any language. AST plugins can augment detection for supported languages (Python, TypeScript).

## Commands

| Command | Description |
|---------|-------------|
| `osoji init` | Interactive project setup (`.gitignore`, `.env`, `.osoji.toml`) |
| `osoji audit .` | Scan for dead code, stale docs, and semantic issues |
| `osoji verify` | Zero-LLM closure check: which baseline findings are now closed |
| `osoji claims .` | Verify literal doc claims (scripts, paths) against the checkout, no LLM |
| `osoji claims --code .` | Verify what the code claims about the tree (imports, member references, `implements`, call keys, duplicate declarations), no LLM |
| `osoji shadow .` | Generate shadow documentation |
| `osoji check .` | Check for stale or missing shadow docs |
| `osoji diff` | Show documentation impact of source changes |
| `osoji stats .` | Token statistics for source vs shadow docs |
| `osoji report .` | Re-render last audit in a different format |
| `osoji export .` | Export observatory bundle |
| `osoji push` | Push bundle to osoji-teams |
| `osoji skills list` | List bundled agent skill files |
| `osoji corpus emit` | Emit adjudicated findings as regression-corpus fixture stubs |
| `osoji config show` | Inspect resolved configuration |
| `osoji hooks install` | Manage git hooks |
| `osoji safety check` | Pre-commit safety checks |

Use `osoji <command> --help` for full options.

## Configuration

osoji is BYOK — bring your own key. It defaults to Anthropic but supports OpenAI, Google, and OpenRouter.

For API providers, set your API key:

```bash
export ANTHROPIC_API_KEY=your-key-here
```

Switch providers per command:

```bash
osoji audit . --provider openai --model gpt-5.2
osoji audit . --provider google --model gemini-2.0-flash
```

Or configure defaults in TOML:

```toml
# ~/.config/osoji/config.toml (global)
# .osoji.local.toml (per-project, gitignored)

default_provider = "openai"

[providers.openai]
small = "gpt-5-mini"
medium = "gpt-5.2"
large = "gpt-5.4"
```

Supported provider credentials: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`
Anthropic, OpenAI, and Google also support [keyless API access](#how-each-providers-models-can-be-reached).

Config precedence (highest to lowest):

1. CLI flags (`--provider`, `--model`)
2. Environment variables (`OSOJI_PROVIDER`, `OSOJI_MODEL`)
3. `.osoji.local.toml` (per-project)
4. `~/.config/osoji/config.toml` (global)
5. Built-in defaults

Run `osoji config show` to inspect the effective policy.

### Excluding paths from analysis

Scope expensive analysis away from low-value trees (e.g. a doc archive) with
`[audit] exclude` in `.osoji.toml`:

```toml
# .osoji.toml (per-project, committed)

[audit]
exclude = ["docs/archive/**", "vendor/**"]
```

Patterns are repo-relative [`fnmatch`](https://docs.python.org/3/library/fnmatch.html)
globs matched against each file's path relative to the project root. `*`
already matches any run of characters including `/`, so `**` behaves the
same as `*` — write it for readability. Matched paths are dropped from
repository discovery entirely: no shadow docs, no facts, no analysis, no
findings. There's no built-in catalog and no default excludes — this is an
explicit, per-project scope decision you declare, not a heuristic osoji
applies on your behalf.

### Subscription CLI providers

| Provider | Installed CLI | Optional executable override |
| --- | --- | --- |
| `claude-code` | Claude Code (`claude`) | `OSOJI_CLAUDE_PATH` |
| `codex` | OpenAI Codex (`codex`) | `OSOJI_CODEX_PATH` |

Install the CLI and sign in before running osoji. Select the backend with
`osoji init --provider codex` or set `OSOJI_PROVIDER` to the provider name.
Codex calls run with tools denied in an empty temporary directory. Usage counts
against your ChatGPT plan's limits.

### How each provider's models can be reached

The options differ between providers because each provider sets its own rules for access, not because of a choice made in osoji.

This table is a best-effort reading of each provider's published terms as of December 2026. It is not legal advice, and terms change. Before you use a route, read the provider's current terms yourself and decide whether your use fits them; that responsibility is yours.

| Provider | API route | Subscription CLI route | What shapes it |
|---|---|---|---|
| Anthropic | `anthropic`: API key in `ANTHROPIC_API_KEY`, browser sign-in via `ant auth login`, or a token in `ANTHROPIC_AUTH_TOKEN`. The SDK also supports workload identity federation. | `claude-code`: runs your installed Claude Code CLI under your own sign-in. Supported. | Anthropic documents a non-interactive mode for Claude Code ([headless mode](https://code.claude.com/docs/en/headless)). How non-interactive use counts against a plan is set by Anthropic and has changed over time; see [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance). |
| OpenAI | `openai`: API key in `OPENAI_API_KEY` or [workload identity federation](https://developers.openai.com/api/docs/guides/workload-identity-federation) for a workload that keeps a fresh identity JWT in a file. API access has no laptop browser sign-in. | `codex`: runs your installed Codex CLI (`codex exec`) under your own ChatGPT sign-in. Supported. | OpenAI documents `codex exec` for scripts and CI ([non-interactive mode](https://developers.openai.com/codex/noninteractive)) and recommends API keys for automation. The [Terms of Use](https://openai.com/policies/terms-of-use/) and [Usage Policies](https://openai.com/policies/usage-policies/) apply; plan limits apply, and on some plans conversations may be used to improve models unless you turn that off. |
| Google | `google`: API key in `GEMINI_API_KEY` or Application Default Credentials through Vertex AI. Use a Google Cloud project with Vertex AI enabled and run `gcloud auth application-default login`. | Antigravity CLI: **not offered.** An adapter exists and is held back. | Google's [Antigravity terms](https://antigravity.google/terms) (section 6) allow running the unmodified CLI headless but prohibit "repurposing the Antigravity harness to act as a raw model proxy for an external agent loop or inference backend". Whether osoji's use falls under that wording is not settled, so the route stays off. |
| OpenRouter | `openrouter`: API key in `OPENROUTER_API_KEY`, through the same adapter as OpenAI with a different address. | None. OpenRouter has no subscription CLI. | OpenRouter is an API service; its own [terms](https://openrouter.ai/terms) and those of the model you choose apply. |

The subscription CLI routes send single prompts to the vendor's own unmodified command-line tool with its tools switched off, in an empty temporary directory. osoji never reads or stores the tool's sign-in. Usage counts against your subscription's limits, and each vendor's terms for that tool apply to you.

## Requirements

- Python 3.11+
- Credentials for a supported LLM provider

## Links

- Website: [osojicode.ai](https://osojicode.ai)
- PyPI: [pypi.org/project/osojicode](https://pypi.org/project/osojicode/)
- Issues: [github.com/osojicode/osoji/issues](https://github.com/osojicode/osoji/issues)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing, and
contribution guidelines.

## Security

To report security vulnerabilities, see [SECURITY.md](SECURITY.md).

## License

Apache License 2.0. See [LICENSE](LICENSE) for the full text.

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md).
