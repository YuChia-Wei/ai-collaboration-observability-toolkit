# AI Collaboration Observability Toolkit

A privacy-first local observability toolkit with the OpenTelemetry Collector as
the only host-facing telemetry ingress. Grafana, Loki, Tempo, and Prometheus
provide execution and usage evidence. In Evaluation mode, Phoenix receives only
already-redacted spans that declare an OpenInference span kind, with an explicit
header-based opt-out.

## Evidence layers

v0.2.0 stores privacy-filtered LGTM analytical data without a source archive.

- Native provider telemetry: privacy-filtered codex.* and antigravity_* data.
- Canonical AI-agent usage: bounded ai_agent.* copies created by the Collector.
- Framework evidence: ai_context.* is reserved for independently emitted skills,
  rules, validation, waits, retries, and outcomes. The repository currently has
  schema/fixtures only, not a production emitter or dashboard.

Dashboards never use cross-contract fallback queries. A public API base-price
estimate is produced only when provider-reported tokens, an exact model, and a
versioned rate card all exist. Extension-observed gauges are never presented as
counters or billing.

## Modes

| Mode | Purpose | Policy |
| --- | --- | --- |
| core | Personal LGTM baseline | Privacy-filtered LGTM analysis; no source archive |
| evaluation | Phoenix annotations/datasets/experiments | redacted OpenInference-compatible spans reach Phoenix by default; `x-ai-observability-phoenix: false` opts out |
| corporate | Company workstation metadata baseline | Exact allowlist, unknown fields dropped, no Phoenix |

## Compose-first quick start

    Copy-Item .env.example .env
    docker compose -f compose.yaml up -d

Evaluation (Core LGTM, plus Phoenix):

    docker compose -f compose.yaml -f compose.evaluation.yaml up -d

Corporate:

    docker compose -f compose.yaml -f compose.corporate.yaml up -d

Stopping with docker compose down retains named volumes. Do not use down -v
without explicit authorization and exact project verification.

Python is optional for starting the stack. It provides policy validation,
smoke orchestration, and evidence reports:

    python -m pip install -r requirements.txt
    python scripts/toolkit.py validate --mode all
    python scripts/toolkit.py smoke --mode evaluation --persistence-check

For a one-off offline comparison, use an existing Python 3.11+ runtime.
This example needs only the standard library, reads synthetic rollouts and
prints Markdown without creating an export, key file or history store.

    uv run --offline --no-python-downloads --no-project --quiet python -B scripts/toolkit.py session-insights --source-root fixtures/session-resets --include-account-usage --start 2026-10-09 --end 2026-10-11

Normal operation publishes only the Collector (its existing OTLP gRPC 4317,
OTLP HTTP 4318, and health 13133 ports), Grafana 3000, and Phoenix 6006 in
Evaluation mode. All published ports are loopback-bound. Prometheus, Loki,
Tempo, and Postgres remain internal. AI tools send OTLP only to the Collector.
Grafana reads the backends across the Compose network; normal validation and
smoke checks need no backend host ports.

For direct backend API troubleshooting, explicitly add the loopback-only
`compose.debug.yaml` after the selected mode override, for example:

    docker compose -f compose.yaml -f compose.evaluation.yaml -f compose.debug.yaml up -d

This additionally publishes Prometheus 9090, Loki 3100, and Tempo 3200 to
127.0.0.1. Their host ports can be changed with `PROMETHEUS_PORT`, `LOKI_PORT`,
and `TEMPO_PORT` in `.env`. For Core, use `-f compose.yaml -f compose.debug.yaml`.
Evaluation also accepts `EVALUATION_BACKENDS=debug`, `EVALUATION_GRAFANA=insights`
and an optional `EVALUATION_TEMPO_CONFIG` file in the private `.env`.
See [Operations](docs/OPERATIONS.md).

## Verified provider surfaces

- Codex CLI 0.146.1 / app-server 0.147.0-alpha.6.5: versioned fixture, native
  dashboard, role-aware ai_agent.* normalization, and separate versioned public
  API USD and Codex credits estimates for exact mapped models.
- Codex lifecycle Hooks: [`examples/codex-hooks`](examples/codex-hooks/README.en.md)
  provides an opt-in metadata-only `AGENT`/`TOOL` Phoenix trace experiment. It
  does not synthesize LLM, token/cost, or prompt-effectiveness data.
- Google Antigravity: direct Hooks and CLI status-line extension; values are
  observed metadata, not billing. Preview user-level setup with
  `python scripts/install_antigravity.py`, then add `--apply` to install it;
  starting the stack alone does not enable callbacks.
- Claude Code has upstream OpenTelemetry support and GitHub Copilot has upstream
  organization/enterprise usage metrics. This repository has documentation only;
  normalization is not claimed without a version-pinned fixture.

See the [provider support matrix](docs/PROVIDER-SUPPORT.md),
[data contract](docs/DATA-CONTRACT.md), and
[privacy policy](docs/PRIVACY.md).

## Dashboards

Opt-in [session usage reports](docs/SESSION-USAGE.md) read an explicitly
selected local Codex rollout directory and export metadata-only JSON/CSV by
pseudonymous session and configured model/effort. Native response usage feeds
public credit equivalents; actual routed model, honored tier, and credit debit
remain distinct. Company JSON merging validates and deduplicates response
keys using the same private HMAC key. This offline workflow requires no
service restart and adds no session identifiers to backend index labels.
Use `--include-account-usage` for offline credit/quota snapshots, or
`--official-usage` for optional read-only account and thread usage requests.
Signed v3 exports retain operation/charge classifications and pricing-policy
provenance while keeping account balances, provider estimates, and local
equivalents separate, with explicit missing-data status. Legacy v1/v2 exports
require their matching archived card when merged.

- Collector 健康狀態 (Collector Health)
- Codex 原生 Telemetry (Codex Native Telemetry)
- Codex Auto-review 用量 (Approval Reviewer)
- AI Agent 用量 (AI Agent Usage)
- AI Agent 活動 (Metadata and Trace)
- Antigravity 用量 (observed, not billing)

The provisioned dashboards use zh-TW-first human-facing text while keeping English search terms,
canonical identifiers, UIDs, and queries stable. See the
[zh-TW Phoenix reading guide](docs/PHOENIX-READING-GUIDE.zh-TW.md) and
[telemetry glossary](docs/TELEMETRY-GLOSSARY.zh-TW.md).

The former AI Context effectiveness/workflow dashboards were retired because no
production framework emitter exists. Prompts alone cannot independently prove
that a rule was loaded, applied, or caused a better outcome. The contract remains
available for a future explicit emitter.

API USD and Codex public-credit equivalents are separate estimates; neither is
the official remaining subscription allowance, enterprise contract, debit, or
invoice. Cached input follows its applicable discounted rate. The official
ChatGPT credit policy exempts approval safety auto-review and excludes it from
plan usage. The supported v3 credit-equivalent scope identifies non-billable
approval operations separately; the actual model remains unmapped and its API
equivalent remains unavailable. GitHub/local code review and ordinary subagents
retain applicable pricing. API-key and Enterprise USD exemptions are not inferred.
Historical v3 panels integrate stored rate samples at a fixed 30-second step;
legacy v2 cards/views stay unchanged. Two-minute transition/range smoothing,
missing samples, and retention still limit precision. No old usage is backfilled
as free without an established official effective date. See
[the official pricing review](docs/PRICING-REVIEW-2026-10-07.md).
Antigravity status-line
token/context/quota values remain unpriced observed snapshots. Claude has an
implemented, synthetic-fixture-tested native metrics mapping; exact-client
capture provenance remains a follow-up. Copilot has no repository adapter.
Both remain unpriced. Claude attribution values are bounded before native/canonical export.

## Validation

Validation has three explicit tiers: static repository/unit checks, native
Compose/backend configuration checks, and runtime Evaluation/Corporate privacy,
reconciliation, and persistence checks.

    python scripts/toolkit.py validate --mode all --static-only
    python -m unittest discover -s tests -v

Unavailable checks are reported as not-executed, never passed.

## Release information

[v0.2.0 release notes](docs/RELEASE-NOTES-v0.2.0.md),
[readiness and issue review](docs/RELEASE-READINESS-v0.2.0.md), and
[changelog](CHANGELOG.md) describe the scope, validation, and limitations.

The 0.1.3 policy protects the new ingestion window. It does not silently erase
legacy data in persistent volumes; irreversible cleanup requires an explicit
Owner decision.

## Company / 32 GB workstation

Use Corporate mode: five services, no Phoenix/PostgreSQL or source archive,
1664 MiB total container memory limits, shorter retention, bounded query work.
See [company setup and limits](docs/COMPANY-LOW-RESOURCE.md).
