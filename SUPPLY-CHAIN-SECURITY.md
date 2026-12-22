# Supply Chain Security

This document describes how osoji protects its software supply chain. It is
intended for users evaluating whether to trust osoji as a dependency, and for
contributors understanding the project's security model.

## Governance model

osoji is developed in an **agent-first model**: AI coding agents perform all
implementation work, and the CI pipeline is the primary quality gate. There is
no human code reviewer — the project owner operates at the intent level
(deciding *what* to build and *when* to ship) while automated systems validate
the implementation.

This is a deliberate design choice. Automated controls are more consistent
than human review for a project with a single developer. Every check runs on
every PR, every time, without fatigue or shortcuts.

## Threat model

### What we defend against

- **Compromised dependencies.** A package in our dependency tree is backdoored
  or contains a known vulnerability (e.g. the litellm v1.82.7/v1.82.8
  supply chain attack of March 2026, which motivated this document; litellm
  has since been removed entirely — osoji calls provider SDKs directly).
- **Compromised agent instructions.** The instruction files that guide AI
  agents (CLAUDE.md, .claude/) are modified to instruct agents to introduce
  malicious code.
- **Direct push attacks.** Malicious code is pushed directly to main,
  bypassing all quality checks.
- **Stale or tampered lock files.** The dependency lock file is out of date
  or has been modified to point to compromised package versions.

### What is out of scope

- **Full GitHub account compromise.** If an attacker gains admin access to the
  GitHub account, they can disable all protections. This is an account security
  problem, not a supply chain problem.
- **Novel zero-day exploits.** Automated scanning catches known vulnerabilities.
  Zero-days are discovered through other channels (security advisories, news).
- **Slow poisoning.** Many small, individually innocuous changes that combine
  into a vulnerability over time. Per-PR review cannot detect emergent
  properties of accumulated changes.

## Supply chain controls

### Dependency integrity

Three lock files enforce hash-pinned reproducibility across the CI lifecycle:

| Lock file | Source | Used by | Audited? |
|-----------|--------|---------|----------|
| `requirements.lock` | `pyproject.toml` (runtime deps) | Downstream reproducers; referenced for parity | Yes |
| `requirements-dev.lock` | `pyproject.toml` (runtime + dev extras) | CI test jobs (3.11/3.12/3.13) | Yes |
| `requirements-tools.lock` | `requirements-tools.in` (CI tooling: pip-audit, uv, build) | CI audit and publish jobs, scheduled security scan | Not audited — these tools have legitimate PyPI metadata but are not part of our supply chain, so we pin for integrity without auditing for CVEs |

| Control | Purpose | Enforcement |
|---------|---------|-------------|
| SHA-256-hashed lock files | Reproducible, tamper-evident installs | CI installs every lock with `pip install --require-hashes`; registry tampering fails the install |
| Lock freshness gate | Prevents drift between source (`pyproject.toml` or `requirements-tools.in`) and committed lock | Required status check: re-runs `uv pip compile` in place and fails if `git diff` shows any change |
| pip-audit in CI | Catches known-vulnerable dependencies in what we ship and what CI executes | Required status check: two separate runs, `pip-audit -r requirements.lock` and `pip-audit -r requirements-dev.lock` (the locks pin different versions of shared transitive deps, so one combined env would conflict); the second runs even when the first fails, so one run reports both — no suppression flags, real vulns fail CI |
| Daily scheduled pip-audit | Background monitoring between commits: audits the committed `requirements.lock` and `requirements-dev.lock`, the same files the CI check gates on, then a fresh resolution of the runtime ranges in `pyproject.toml` | Creates GitHub issue if vulnerabilities found |
| Dependabot (pip + github-actions) | Automated update PRs for security patches | Weekly, creates PRs automatically |
| License scan | Keeps every dependency, direct and transitive, under a license on the allow list in `.github/license-policy.toml` | Required status check (`license-scan`): the `License Scan` workflow runs on every pull request, on every push to `main` and weekly. It installs each lock file, reads the license each package declares, and fails on a license that is not allowed, a package with no usable license statement, or a lock pin that was not scanned. Also covers the optional extras and the TypeScript plugin's npm packages, which are not locked. GitHub's dependency review action runs beside it on pull requests as a second opinion |

When a Python pin's marker is false in every recorded environment for its
lock, the license scan selects a file from PyPI's JSON Simple API and
verifies its bytes against the SHA-256 hashes in the lock before reading
metadata. It prefers a wheel, and accepts source distribution license
metadata only when the metadata version is at least 2.2 and no license
field is marked dynamic. The report identifies the archive type. The scan
reads archives without installing or executing them.

### Build and publish integrity

| Control | Purpose | Enforcement |
|---------|---------|-------------|
| OIDC trusted publishing | No long-lived PyPI tokens to steal | GitHub OIDC identity, not API keys |
| Sigstore attestations | Users can verify package provenance | Generated on every PyPI publish |
| SHA-pinned GitHub Actions | Immutable action references | Tag mutation attacks blocked |
| OpenSSF Scorecard | Third-party security assessment | Weekly scan, badge on README |

### Change control

| Control | Purpose | Enforcement |
|---------|---------|-------------|
| Branch protection on main | No direct pushes, even for admin | `enforce_admins: true`, server-side |
| Required CI status checks | Tests, audit and license scan must pass before merge | Named checks: `test (3.11/3.12/3.13)`, `audit`, `license-scan` |
| `strict: true` | PR must be up-to-date with main | Prevents merging stale branches |
| No force pushes, no deletions | Protect git history | Branch protection rule |
| Manual merge only | Project owner decides when changes land | Agents create PRs but do not merge |
| Manual release only | Project owner decides when to ship | GitHub Release triggers publish workflow |

### Instruction integrity

AI agents follow instructions from files like CLAUDE.md and .claude/commands/.
If these files are compromised, the agent follows malicious instructions. The
automated defense is:

**Instruction file flagging.** A CI job detects when a PR modifies control-plane
files (CLAUDE.md, .claude/, .github/workflows/, .github/dependabot.yml) and
adds an `instruction-files-changed` label. This is a regex-based check — no
LLM, no tool execution — so it is not itself susceptible to prompt injection.
Control-plane changes become visible even in a quick PR summary scan, which
ensures elevated human scrutiny for the changes most capable of weakening
security posture.

An earlier version of this workflow also ran an "adversarial review agent"
(an LLM reviewing every PR diff for security concerns) via
`anthropics/claude-code-action`. That agent was removed: automatically feeding
untrusted PR content to an LLM that has any write capability is, by
construction, a prompt-injection target, and the available mitigations (tool
lockdown, permission scoping) patch symptoms rather than the underlying shape.
When a security-focused LLM review of a specific PR is wanted, a maintainer
can invoke Claude on demand (`@claude` in a PR comment via
`.github/workflows/claude.yml`, or locally via Claude Code) after deciding the
PR is worth engaging with.

### Pre-commit safety

The pre-commit hook installed by `osoji hooks install` runs two steps:

1. `osoji safety check` — blocks the commit if staged files contain:
   - Personal filesystem paths (e.g. `/Users/jsmith/`, `C:\Users\`)
   - Secrets and API keys (via detect-secrets)
2. `osoji check .` — marks stale shadow docs and stages the refreshed
   `.osoji/shadow/` docs and staleness manifest; informational only (no LLM
   calls, never blocks the commit)

Only step 1 is a security control; step 2 is documentation hygiene that rides
the same hook.

## Verifying package authenticity

osoji publishes to PyPI with sigstore attestations. To verify a downloaded
package was built by the osoji GitHub repository:

```bash
pip install pypi-attestation-models
python -m pypi_attestation_models verify osojicode
```

Or check the attestation directly on PyPI at the package's "Provenance" tab.

## Incident response

If you discover a vulnerability in osoji's dependencies or code:

- **External reporters:** Email security@osojicode.ai (see SECURITY.md)
- **Maintainers:** Run `/security-incident <package>` in Claude Code for a
  structured incident response workflow covering triage, containment,
  investigation, remediation, communication, and post-mortem.
- **Automated detection:** The daily security scan workflow creates GitHub
  issues when pip-audit finds vulnerabilities. Run `/security-scan` for an
  on-demand local check.

## Emergency access

Branch protection can be temporarily disabled for emergency fixes:

```bash
# Disable (leaves audit log entry)
gh api repos/osojicode/osoji/branches/main/protection --method DELETE

# Re-enable
gh api repos/osojicode/osoji/branches/main/protection --method PUT --input ...
```

This is an auditable action recorded in the GitHub audit log. It should be
used only for genuine emergencies where the PR/CI workflow is itself broken.

## Accepted risks

Specific vulnerabilities we have analyzed and decided not to block on, with
explicit rationale. These are targeted exceptions, not blanket suppressions,
and each has a re-evaluation trigger.

*No current accepted risks.*

## Known limitations

These controls make compromise **costly and visible**, not impossible.

- **Admin override.** The repository admin can disable branch protection with
  a single API call. The GitHub audit log records this, but no automated
  system monitors the audit log.
- **Prompt injection (manual invocation).** When a maintainer invokes Claude
  on demand (via `@claude` in a PR comment, or locally), the diff or comment
  content can attempt prompt injection. Risk is bounded by the workflow's
  declared permissions and whatever tools the invocation enables.
- **Slow poisoning.** Many small, individually benign changes that combine
  into a vulnerability are not detectable by per-PR review.
- **Advisory lag.** pip-audit and Dependabot only catch vulnerabilities after
  they are published in advisory databases. Zero-day compromises (like the
  litellm incident) are discovered through other channels first.

## Continuous improvement

Security posture is monitored through:
- **OpenSSF Scorecard** — weekly third-party assessment (badge on README)
- **Scheduled pip-audit** — daily background scan of the committed lock files and a fresh resolution, auto-creates issues
- **Dependabot** — weekly dependency update PRs
- **Instruction-file flagging** — CI labels PRs that touch control-plane files (CLAUDE.md, `.claude/`, workflows) for elevated scrutiny
- **Pre-commit safety checks** — blocks secrets and personal paths at commit time
