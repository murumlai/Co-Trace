# Co-Trace

Co-Trace is a browser-based dashboard for manufacturing FTRunner logs. It parses uploaded log folders, files, or root-level zip archives and presents two views:

- **Engineer**: triage worklist and signature-keyed failure clusters, search/sort/pagination, per-unit inspection with retry-vs-final-pass comparison, structured RCA (confidence, category, owner, risk, next action) linked to its log evidence, feedback, investigation actions, and redacted debug-packet export.
- **Stakeholders**: scoped filtering, first-pass yield vs. attempts, yield trend, signature Pareto, station/tester and lot breakdowns, retest burden, qualified baseline comparison against prior batches, clickable drill-down into Engineer, and shift-review report export.

The app opens Home without sign-in. All visitors share newly created batches, feedback, and actions. Recent batches can be reopened, and explicit investigation URLs are restored after a page refresh. Browser filters and drafts are still local to each browser, not live-synchronized across users.

The current component, request-flow, and data-lifecycle reference is [architecture_v2.md](architecture_v2.md), reviewed against the implementation on 2026-10-07. Co-Trace supplies the investigation application, not test equipment, enterprise model hosting, or deployment security infrastructure. It does not train models, control equipment, or automatically approve manufacturing actions.

## Current State

- `ftrunnerlog01.txt` is the source of truth for identity, timing, PASS/FAIL, `ErrorMsg`, `Errorcode` (SIMS `.itf` no longer authoritative).
- Failed runs may attach a bounded, redacted `DebugLog.txt` excerpt from nested zips; each batch writes one redacted `<product_code>.json` per product before cleanup.
- Diagnosis uses `LLM_PROVIDER` (`copilot_http` default = enterprise GitHub Copilot over HTTPS, `copilot_cli` = local locked-down GitHub Copilot CLI gateway for laptop/dev use, or `offline_stub`; `copilot_sdk` is a deprecated alias for `copilot_http`); the public GitHub Models path is removed, and passing units never call the LLM.
- Ordinary use needs no Microsoft/GitHub identity or app login. **Admin** opens a maintenance-only sign-in; cache deletion and knowledge/playbook/acronym mutations remain protected by backend Admin checks.
- Successful model diagnoses are cached across uploads using a context-aware disk key. Within a batch, reuse is by failure signature alone; context changes do not automatically recompute saved results. See the cache limitations below.
- Admin-reviewed known-failure playbooks match exact failure signatures and are applied before the cache or Copilot.
- Engineer feedback and investigation actions (owner, status, handoff) persist per job under `WORK_DIR`.

## Reliability Update - 2026-09-24

- Shared investigations now remain in place when Admin access starts, ends, or expires; stale requests cannot restore old permissions or overwrite another job view.
- First/latest outcomes use explicit chronological ordering. Rates show their observed counts, and unavailable chronology or zero-denominator populations are not presented as zero success.
- Comparisons select only earlier, non-duplicate, non-overlapping batches with the same effective product scope. Current time filters do not get replayed onto the baseline period.
- Reused diagnoses distinguish currently available source references from evidence consumed when the diagnosis was generated.
- Investigation action updates are bound to their job, and unreadable or unwritable action storage fails closed without replacing audit data.
- Refresh, Back/Forward, and explicit investigation links restore compact authorized context, including running jobs and Stakeholders drill-downs larger than 1,000 attempts.
- Stakeholders places scope and primary metrics before comparison/action editing. CSV and print exports use one immutable scoped snapshot and distinguish assignees from non-personal shared actor labels.
- Engineer detail offers Back at every width, returns focus to the queue, retains feedback/action drafts during ordinary navigation, and preserves log search after reference navigation.

Optional manual baseline selection, global queue shortcuts, expanded family-action authoring, action-age sorting, and copy-summary controls remain deferred. Human representative-user validation and manual PDF pagination review remain release gates.

## Input Shape and Parsing

Expected input shape:

```text
Log_Files_Folder/
  All_LogFiles_<ProductCode>/
    <UnitRunFolder>/
      ftrunnerlog01.txt
      optional logs
      optional zip containing Sequencer N/DebugLog.txt
```

The parser reads scan metadata, per-step PASS/FAIL and durations, and the done-block result. Missing `ftrunnerlog01.txt` or unreachable `DebugLog.txt` files surface as UI warnings. Runs without a done block are classified by mode: **TestApp** treats no-done + no-ERR as PASS; **APSE** marks a no-done run FAIL when its time is below `max(5 s, avg_pass_time * 5%)` for that `(product_code, op_id)`.

## Quick Start

Backend:

```powershell
Set-Location C:\Users\lloganat\source\repos\Co_Trace
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --proxy=http://proxy-us.intel.com:912 -r backend\requirements.txt

$env:HTTPS_PROXY = "http://proxy-us.intel.com:912"
$env:HTTP_PROXY = "http://proxy-us.intel.com:912"
$env:NO_PROXY = "localhost,127.0.0.1"

# AI diagnosis uses enterprise GitHub Copilot over HTTPS by default (LLM_PROVIDER=copilot_http,
# required for shared/IIS servers). Use the endpoints and auth mode approved by the Phase 0
# probe in pure_python_deployment.md.
$env:LLM_PROVIDER = "copilot_http"
$env:COPILOT_GITHUB_TOKEN = Read-Host "Copilot fine-grained PAT" -MaskInput   # keeps the PAT out of shell history
$env:COPILOT_AUTH_MODE = "pat_bearer"                                          # or "exchange"
$env:COPILOT_API_BASE_URL = "https://copilot-api.intel-foundry.ghe.com"          # default; not the web host
# $env:COPILOT_TOKEN_URL = "https://<approved-token-exchange-host>/<path>"     # exchange mode only
$env:COPILOT_ALLOWED_HOSTS = "copilot-api.intel-foundry.ghe.com"               # default; comma-separated exact hosts

# Alternative 1 — Local developer laptop gateway via installed GitHub Copilot CLI (no PAT needed;
# run `copilot login --host https://intel-foundry.ghe.com` once beforehand; loopback-only).
# Defaults to Copilot Fusion standard tier (`fusion`, `--auto-tier balance`) for the mini pass
# and `claude-sonnet-5.5` for reasoning:
# $env:LLM_PROVIDER = "copilot_cli"

# Alternative 2 — Without Copilot access, use the deterministic local heuristic:
# $env:LLM_PROVIDER = "offline_stub"

$env:ADMIN_USERNAME = "admin"
$env:JWT_SECRET = [Convert]::ToBase64String([System.Security.Cryptography.RandomNumberGenerator]::GetBytes(48))
$env:FRONTEND_URL = "http://localhost:5173"
$env:COOKIE_SECURE = "false"

.\.venv\Scripts\python.exe backend\run_backend.py --debug
```

Frontend dev server:

```powershell
Set-Location C:\Users\lloganat\source\repos\Co_Trace\frontend
npm.cmd install --proxy=http://proxy-us.intel.com:912 --https-proxy=http://proxy-us.intel.com:912
npm.cmd run dev -- --host localhost
```

Open http://localhost:5173 for Vite development. The frontend proxies `/api` to the backend on port `8000` and opens Home directly. To enable **Admin**, set a private `ADMIN_PASSWORD` in the backend environment before starting it. There is no default password. **Exit Admin** returns to regular mode without clearing the current batch or drafts. No password or Copilot credential is stored in browser storage.

Health check:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health | ConvertTo-Json -Compress
```

Expected shape:

```json
{"status":"ok","llm_provider":"copilot_http","copilot_gh_host":"intel-foundry.ghe.com","debug":false,"llm_auth":{"copilot_http_configured":true,"copilot_cli_configured":false,"copilot_token_configured":true}}
```

GitHub app OAuth is retired; its old routes return HTTP 410. The Copilot PAT belongs to the backend process only; it is never sent to browsers, logged, or persisted. Confirm organizational approval and licensing for shared backend Copilot usage.

## Single-Server Run

Build the React app, then start FastAPI. The backend serves both API routes and `frontend/dist`.

```powershell
Set-Location C:\Users\lloganat\source\repos\Co_Trace\frontend
npm.cmd run build

Set-Location C:\Users\lloganat\source\repos\Co_Trace
.\.venv\Scripts\python.exe backend\run_backend.py
```

For single-server mode, set `FRONTEND_URL` to the exact origin used in the browser (for example `http://localhost:8000`) and open that URL. Set `CORS_ORIGINS` to any additional approved frontend origins. Unexpected browser origins are rejected for API mutations.

## Common Commands

```powershell
# Backend tests
Set-Location C:\Users\lloganat\source\repos\Co_Trace
.\.venv\Scripts\python.exe -m pytest backend\tests\ -q

# Frontend helper/component tests and build
Set-Location C:\Users\lloganat\source\repos\Co_Trace\frontend
npm.cmd test
npm.cmd exec playwright install chromium
npm.cmd run test:browser
npm.cmd run build

# Measure preprocessed JSON size
.\.venv\Scripts\python.exe backend\scripts\measure_preprocessed.py "Log_Files_Folder\All_LogFiles_M95113-001"

# Rebuild the product-knowledge pack from source docs (LLM required)
.\.venv\Scripts\python.exe backend\scripts\build_product_knowledge.py
```

The browser suite starts an isolated Vite server, intercepts every API request with synthetic fixtures, and fails on unexpected API traffic. It does not require the backend or an AI provider. It covers desktop, compact desktop, tablet, mobile, both themes, reduced motion, 200 percent zoom, keyboard focus, downloads, and print media. Screenshots, failure traces, and measurement artifacts are written under `frontend/test-results`; the HTML report is written under `frontend/playwright-report`.

## Configuration

Most-used environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `copilot_http` | `copilot_http` for enterprise Copilot over HTTPS (server/IIS), `copilot_cli` for the local locked-down Copilot CLI gateway (developer laptop only), or `offline_stub` for the deterministic local heuristic. `copilot_sdk` is a deprecated alias for `copilot_http`. Other values are rejected at startup. |
| `COPILOT_MINI_MODEL` | `gpt-5.4-mini` | Copilot HTTPS mini/enrichment model (`copilot_http`). |
| `COPILOT_REASONING_MODEL` | `claude-sonnet-5.5` | Copilot HTTPS final root-cause model (`copilot_http`). |
| `COPILOT_MINI_MIN_CONTEXT_CHARS` | `500` | Shorter failure contexts skip the mini pass and go straight to reasoning. |
| `COPILOT_CLI_PATH` | `copilot` | Executable name or full path for `LLM_PROVIDER=copilot_cli`. |
| `COPILOT_CLI_MINI_MODEL` | `fusion` | Copilot CLI mini/enrichment model (`fusion` = Copilot Fusion). |
| `COPILOT_CLI_AUTO_TIER` | `balance` | Copilot Fusion routing tier for `fusion`/`auto` (`balance` = standard tier; `standard` accepted as alias; or `intelligence`). |
| `COPILOT_CLI_REASONING_MODEL` | `claude-sonnet-5.5` | Copilot CLI final root-cause model (`claude-sonnet-5.5` = Claude Sonnet 5.5). |
| `COPILOT_CLI_TIMEOUT_S` | `90` | Per-call subprocess deadline in seconds for `LLM_PROVIDER=copilot_cli`. |
| `COPILOT_CLI_MAX_CONCURRENCY` | `1` | Max simultaneous `copilot` CLI child processes. |
| `COPILOT_CLI_CLEANUP_SESSION` | `1` | Deletes the per-call ephemeral CLI session folder under `~/.copilot/session-state/` after each completion. |
| `COPILOT_CLI_REASONING_EFFORT` | empty | Optional `--reasoning-effort` value passed to `copilot` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). |
| `COPILOT_GITHUB_TOKEN` | empty | Fine-grained PAT for the live provider. Required for `copilot_http`; backend-only. |
| `COPILOT_AUTH_MODE` | empty | `pat_bearer` (PAT is the inference credential) or `exchange` (PAT is traded for a short-lived Copilot token). Required for `copilot_http`. |
| `COPILOT_API_BASE_URL` | `https://copilot-api.intel-foundry.ghe.com` | Inference base URL. Required for `pat_bearer`; in `exchange` mode used only when the exchange returns no endpoint. The web host `intel-foundry.ghe.com` is rejected at startup (it answers with a 302 to `/login`). |
| `COPILOT_TOKEN_URL` | empty | Approved token-exchange URL. Required for `exchange`. |
| `COPILOT_ALLOWED_HOSTS` | `copilot-api.intel-foundry.ghe.com` | Comma-separated exact hostnames. Every configured or exchange-returned Copilot URL must be HTTPS and listed here. |
| `COPILOT_INTEGRATION_ID` | empty | Registered `Copilot-Integration-Id` header value, sent only when set. Never reuse another product's identifier. |
| `COPILOT_PROXY` | `http://proxy-us.intel.com:912` | Proxy for Copilot traffic. Ambient `HTTP(S)_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, and `.netrc` are ignored for Copilot calls. |
| `COPILOT_TLS_TRUST` | `system` | `system` (OS certificate store) or `certifi`. TLS verification cannot be disabled. |
| `COPILOT_CA_BUNDLE` | empty | Optional PEM CA bundle trusted in addition to `COPILOT_TLS_TRUST`. Needed under IIS when the corporate CA is only in a user's store: run `backend\scripts\export_ca_bundle.py <file.pem> --check` on the server, grant the app pool identity read access, and point this at the file. |
| `COPILOT_TIMEOUT_S` | `60` | Overall per-call deadline, including token refresh and the single retry. |
| `COPILOT_GH_HOST` | `intel-foundry.ghe.com` | Deprecated; display-only in logs and health. Public hosts such as `github.com` are still rejected. |
| `FRONTEND_URL` | `http://localhost:5173` | Approved browser origin for API mutations. Set to the deployed app origin. |
| `CORS_ORIGINS` | localhost and 127.0.0.1 on port 5173 | Additional approved browser origins for API reads/writes. Use exact origins, not a wildcard. |
| `JWT_SECRET` | random per process | Signs Admin cookies. Configure a strong stable secret (at least 32 characters) for persistent sessions or multiple workers; without it a restart ends Admin sessions. |
| `COOKIE_SECURE` | `0` | Set to `1` when serving over HTTPS in production/IIS. |
| `ADMIN_USERNAME` | `admin` | Username for maintenance Admin mode, not a workspace identity. |
| `ADMIN_PASSWORD` | empty | Private maintenance password. Empty disables Admin sign-in, not the shared app. |
| `WORK_DIR` | `.cotrace_work` | Per-job uploads, job state, and analysis cache location. |
| `JOB_TTL_S` | `2592000` (30 days) | Batch-state lifetime; feedback/actions carry the owning job's expiry. Not a universal retention limit for logs, cache, or knowledge. |
| `CLEANUP_JOB_WORKDIR_AFTER_RUN` | `1` | Deletes uploads/extracted files/preprocessed JSON after terminal job state. |
| `ANALYSIS_CACHE_ENABLED` | `1` | Reuses successful diagnoses across uploads. |
| `FEEDBACK_STORE_FILE` | `WORK_DIR/feedback.json` | Engineer diagnosis feedback. |
| `INVESTIGATION_ACTION_STORE_FILE` | `WORK_DIR/investigation_actions.json` | Investigation actions and handoffs. |
| `DEBUG_EXCERPT_CHAR_BUDGET` | `6000` (`4000` in prod) | Max characters in failed-unit DebugLog excerpt. |
| `PRODUCT_KNOWLEDGE_ENABLED` | `1` | Enables product-aware diagnosis (curated summaries in prompts). |
| `PRODUCT_KNOWLEDGE_SUMMARY_MODEL` | `gpt-5.4-mini` | Model that summarizes product docs at ingestion (LLM required). |
| `PRODUCT_KNOWLEDGE_SOURCE_DIRS` | `Log_Files_Folder`, `Product_Docs` | Folders scanned for supporting PDF/DOCX/XLSX docs (`os.pathsep`-joined). |
| `PRODUCT_KNOWLEDGE_PLAYBOOKS_FILE` | `admin_playbooks.json` (repo root) | Reviewed known-failure playbooks (maker-checker enforced). |
| `ENVIRONMENT` | `development` | `development` or `production`. Production fails closed on `AUTH_MODE=dev_local`, `LLM_PROVIDER=copilot_cli`, weak `JWT_SECRET`, insecure cookies, and tightens prompt budgets. |
| `AUTH_MODE` | `entra_oidc` | Pluggable SSO mode: `entra_oidc` (Microsoft Entra ID OIDC + PKCE), `iis_headers` (IIS Windows Integrated Auth trusted reverse-proxy headers), or `dev_local` (local dev only). |
| `AUDIT_LOG_FILE` | `WORK_DIR/audit.jsonl` | Append-only SHA-256 hash-chained security audit log (supports optional UDP syslog/SIEM forwarding via `AUDIT_SYSLOG_HOST`). |
| `KNOWLEDGE_INTEGRITY_KEY` | derived from `JWT_SECRET` | Secret-managed HMAC-SHA256 key (>=32 bytes in production) signing `knowledge_integrity.json` across all five grounding stores. |
| `ANALYSIS_CACHE_SHARED_MIN_CONFIDENCE` | `0.75` | Minimum model confidence required for cross-user reuse of unreviewed cached diagnoses. |
| `REDACTION_EXTRA_PATTERNS_FILE` | empty | Optional JSON or line-delimited regex file of custom DLP deny-patterns (fails closed if configured and unreadable). |
| `DLP_EGRESS_GATE_ENABLED` | `1` | Fail-closed pre-send DLP check (`check_egress_safe()`) before every outbound AI completion. |
| `PRODUCT_POLICY_FILE` | `WORK_DIR/product_policy.json` | Curator/admin-managed per-product sensitivity classifications (`standard`, `restricted`, `embargoed`). |
| `STRICT_PRODUCT_CLASSIFICATION` | `0` | When `1`, unclassified products fail closed to `offline_stub` and block LLM document summarization. |
| `AI_MAX_PROMPT_CHARS` | `24000` (`12000` in prod) | Hard upper character ceiling enforced before outbound AI calls. |

See [backend/app/config.py](backend/app/config.py) for the full settings list and defaults.

For the default `copilot_http` provider, the backend fails to start unless the PAT, auth mode, mode-specific URL, and allowlist are valid. For single-user local runs on a laptop with GitHub Copilot CLI installed, set `LLM_PROVIDER=copilot_cli` (loopback-only; invokes `copilot` over stdin with all tools, MCP servers, custom instructions, and session sync disabled, and deletes ephemeral session state after each call; do not use `copilot_cli` on shared/IIS servers). Local development without Copilot access uses `LLM_PROVIDER=offline_stub`; product-knowledge summarization requires `copilot_http` or `copilot_cli`. Public GitHub Models access is not available in this app.

## Product-Aware Diagnosis

Diagnosis can be grounded in curated product context. Supporting PDF/DOCX/XLSX docs are
ingested into a repo-root knowledge pack; at diagnosis time only a few selected
summaries (never whole documents) are sent alongside the redacted failure excerpt.

- **Add docs**: drop them in `Product_Docs/` or `Log_Files_Folder/`, or upload from the **Knowledge** tab (admin). If an uploaded filename already exists in `Product_Docs/`, choose whether to replace it or keep the old file; keeping an already-ingested file does no extra work.
- **Ingestion**: extracted document sections are sent to enterprise Copilot for summarization by `gpt-5.4-mini` (LLM required); ingestion does not send only pre-existing summaries. Generated artifacts (`product_knowledge*.json`, `*_sections.jsonl`) live at the repo root, are gitignored, and store curated knowledge without a raw-section-text field. Approve source documents for this external processing before ingestion.
- **Upload scope**: a new/replaced document normally triggers a background rebuild from all scanned source documents, not just that file. Upload progress is kept in memory and is lost on backend restart; the source documents and completed knowledge pack remain on disk.
- **Remove/rebuild**: **Remove from pack** prunes only generated knowledge artifacts and preserves the source document. Rebuild from the Knowledge tab or `backend/scripts/build_product_knowledge.py`; retained documents can be ingested again. Rebuilds affect subsequent knowledge/cache lookups, not diagnoses already saved in completed jobs.
- **Coverage and playbooks**: the Knowledge tab lists failure families lacking product coverage, and admins can create, edit, or delete reviewed known-failure playbooks (stored in gitignored `admin_playbooks.json`).

## Security and Storage

- **Identity, RBAC & Session Hardening (Phase 1):** Pluggable Enterprise SSO (`AUTH_MODE=entra_oidc` or `iis_headers`; `dev_local` is rejected when `ENVIRONMENT=production`) with 5-role RBAC (`viewer`, `engineer`, `stakeholder`, `curator`, `admin`), per-user job ownership, bounded privileged session TTLs, idle timeout, persistent `jti` session revocation, step-up authentication for destructive mutations, and an append-only SHA-256 hash-chained security audit log (`audit.jsonl`).
- **AI Grounding Governance & Integrity (Phase 2):** Playbooks and glossary acronyms enforce two-person maker-checker approval (`approved_by != created_by` and `approved_by != updated_by`) with immutable revision history and rollback. All five grounding stores are protected by a signed HMAC-SHA256 manifest (`knowledge_integrity.json`) verified at startup and before retrieval (fail-closed + critical audit log on tamper). Prompts fence untrusted excerpts and curated knowledge/glossary blocks inside explicit delimiters, post-LLM validation strips URLs/scripts/shell commands/out-of-schema payloads, cross-user cache reuse requires reviewed or high-confidence entries bound to `prompt_version` + `knowledge_hash`, and the Engineer UI renders explicit provenance badges alongside a persistent **Advisory — verify before manufacturing action** banner.
- **AI Egress Controls & Data Minimization (Phase 3):** Expanded redaction covers credentials, IPs, MACs, hostnames, serials, lot/wafer IDs, fab/site codes, emails, internal URLs, full UNC paths, PEM private keys, JWTs, API/cloud tokens, and configurable custom deny-patterns (`REDACTION_EXTRA_PATTERNS_FILE`). A fail-closed pre-send DLP gate (`check_egress_safe()`) runs immediately before every outbound AI call, aborting egress to `offline_stub` with an `ai.egress_blocked` audit event on failure. Knowledge documents are pre-redacted and support two-step curator staging preview (`POST /api/knowledge/stage` -> `POST /api/knowledge/stage/{id}/approve`) before LLM summarization. Per-product sensitivity classification (`product_policy.py`) forces `restricted`/`embargoed` (and unclassified products when `STRICT_PRODUCT_CLASSIFICATION=1`) to `offline_stub` with zero outbound AI calls. Every outbound AI call records forensic `ai.egress` metadata (`actor_id`, `product_code`, `model`, `prompt_sha256`, `input_chars`, `input_tokens`, `output_tokens`, `redaction_hits` — never raw prompts), and production mode automatically tightens prompt/context character budgets.
- **Storage & Pre-IAPM Posture:** Local/generated outputs are gitignored, including `.cotrace_work`, virtualenvs, `node_modules`, `frontend/dist`, `product_docs` / `Product_Docs`, `product_knowledge*.json` artifacts, `admin_playbooks.json`, `product_acronyms.json`, and `knowledge_integrity.json`. Uploads, extracted zips, and preprocessed JSON are removed after processing by default, while `job_state.json` retains run records for reopening batches — lock OS/NTFS permissions on `WORK_DIR` and knowledge artifacts to the dedicated least-privilege service account. Until formal IAPM sign-off and live `copilot_http` Go/No-Go checks complete, deploy production with `ENVIRONMENT=production` and `LLM_PROVIDER=offline_stub`.

## Project Layout

```text
backend/app/
  main.py             FastAPI routes, auth, static SPA serving
  preprocessor.py     FTRunner parsing and DebugLog discovery
  analyzer.py         Failure dedup, cache, provider routing
  copilot_client.py   Enterprise Copilot prompt/parsing pipeline and HTTPS adapter (httpx)
  copilot_cli_client.py  Local locked-down Copilot CLI subprocess adapter (dev/loopback only)
  knowledge/          Product-aware diagnosis pipeline and playbook store
  job_registry.py     Disk-backed job state and recent-batch listing
  analysis_cache.py   Disk-backed diagnosis cache
  comparison.py       Comparable batch baselines
  record_views.py     Signatures, serial grouping, debug-packet export
  feedback_store.py   Engineer diagnosis feedback
  investigation_action_store.py  Investigation actions and handoffs

frontend/src/
  App.jsx             Shared Home-first shell and tabs
  auth.jsx            Shared workspace context and Admin lifecycle
  api.js              Fetch wrapper and Admin permission expiry handling
  pages/              Upload, diagnostics, analytics, knowledge UI
  components/         UI primitives, recent batches, terminal log viewer
  *.js / *.test.js    Pure view-model helpers with node:test coverage
```

## Current Limitations

- DebugLog excerpt anchors and character budget may need tuning as more product families are validated.
- Per-product JSON artifacts are removed by default after processing; disable `CLEANUP_JOB_WORKDIR_AFTER_RUN` to inspect them.
- In-job diagnosis reuse is keyed by normalized failure signature, not product or full evidence. Disk keys include product/context and selected knowledge/acronym metadata, but do not independently hash every retrieved family-level section or playbook. Do not assume every knowledge edit invalidates all affected results; use explicit reanalysis where needed.
- Stakeholders first/latest metrics describe the observed, filtered attempts in an uploaded batch, not lifetime manufacturing yield. Missing or incomparable timestamps can make chronology-dependent metrics unavailable.
- Background processing and knowledge-upload progress are process-local, not a durable distributed queue. Batch state can be reopened, but interrupted running jobs restore as errors rather than resuming.
- Shared workspace access does not provide per-person authorization or reliable individual audit attribution. Do not expose it publicly. Legacy private batches are not automatically migrated.