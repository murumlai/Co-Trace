"""Central configuration. All values overridable via environment variables."""
from __future__ import annotations

import logging
import os
import secrets
import shutil
from collections.abc import Iterable
from urllib.parse import urlsplit

log = logging.getLogger("cotrace.config")


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_hosts(name: str, default: str = "") -> list[str]:
    return [h.strip().lower().rstrip(".") for h in os.getenv(name, default).split(",") if h.strip()]


def _env_csv(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# Repo root = two levels above this file (backend/app/config.py -> repo root).
# Product-knowledge artifacts are generated here regardless of the process CWD.
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _repo_path(*parts: str) -> str:
    return os.path.join(_REPO_ROOT, *parts)


# Enterprise Copilot is the ONLY sanctioned AI backend. Public GitHub Models and
# public github.com Copilot sessions are not permitted.
COPILOT_ENTERPRISE_HOST = "intel-foundry.ghe.com"
# The web host answers API calls with a 302 to /login; inference lives on this host.
COPILOT_ENTERPRISE_API_HOST = f"copilot-api.{COPILOT_ENTERPRISE_HOST}"
_PUBLIC_COPILOT_HOSTS = frozenset({"", "github.com", "api.github.com", "www.github.com"})
_DEPRECATED_PROVIDER_ALIASES = {"copilot_sdk": "copilot_http"}
COPILOT_AUTH_MODES = frozenset({"pat_bearer", "exchange"})
_COPILOT_TLS_TRUST_OPTIONS = frozenset({"system", "certifi"})
_COPILOT_CLI_REASONING_EFFORTS = frozenset({"", "none", "minimal", "low", "medium", "high", "xhigh", "max"})
_COPILOT_CLI_AUTO_TIERS = frozenset({"", "balance", "intelligence"})
_COPILOT_CLI_AUTO_TIER_ALIASES = {"standard": "balance"}
ENVIRONMENTS = frozenset({"development", "production"})
AUTH_MODES = frozenset({"iis_headers", "entra_oidc", "dev_local"})


def normalize_cli_auto_tier(value: str | None) -> str:
    tier = (value or "").strip().lower()
    return _COPILOT_CLI_AUTO_TIER_ALIASES.get(tier, tier)


def normalize_llm_provider(value: str | None) -> str:
    provider = (value or "").strip().lower()
    return _DEPRECATED_PROVIDER_ALIASES.get(provider, provider)


def resolve_copilot_cli_executable(cli_path: str) -> str:
    """Resolve ``cli_path`` to an existing executable file or raise ``ValueError``."""
    raw = (cli_path or "").strip()
    if not raw:
        raise ValueError("COPILOT_CLI_PATH must not be empty.")
    expanded = os.path.expanduser(raw)
    if os.path.sep in expanded or (os.path.altsep and os.path.altsep in expanded) or os.path.splitdrive(expanded)[0]:
        candidate = os.path.abspath(expanded)
        if not os.path.isfile(candidate):
            raise ValueError(f"COPILOT_CLI_PATH does not point to an existing file: {raw!r}.")
        if os.name != "nt" and not os.access(candidate, os.X_OK):
            raise ValueError(f"COPILOT_CLI_PATH is not executable: {raw!r}.")
        return candidate
    resolved = shutil.which(expanded)
    if not resolved:
        raise ValueError(f"Copilot CLI executable {raw!r} was not found on PATH.")
    return os.path.abspath(resolved)


def validate_copilot_url(url: str, allowed_hosts: Iterable[str], label: str) -> str:
    """Return ``url`` if it is HTTPS with an allowlisted host; raise ``ValueError`` otherwise."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host:
        raise ValueError(f"{label} must be an https:// URL.")
    if parts.username or parts.password:
        raise ValueError(f"{label} must not embed credentials.")
    if host not in set(allowed_hosts):
        raise ValueError(f"{label} host {host!r} is not in COPILOT_ALLOWED_HOSTS.")
    return url.strip()


class Settings:
    # --- LLM provider selection (enterprise Copilot only) ---
    # One of: "copilot_http" (enterprise GitHub Copilot over HTTPS) |
    # "copilot_cli" (local GitHub Copilot CLI gateway) | "offline_stub"
    # (local deterministic heuristic). "copilot_sdk" is a deprecated alias for
    # "copilot_http". Other values are rejected by validate_enterprise_only().
    LLM_PROVIDER: str = normalize_llm_provider(os.getenv("LLM_PROVIDER", "copilot_http"))

    # --- LLM (enterprise GitHub Copilot HTTPS provider) ---
    # Two-tier model policy: a cheap "mini" model summarizes/classifies the
    # bounded redacted excerpt; a larger "reasoning" model produces the final
    # root cause and suggested solution.
    COPILOT_MINI_MODEL: str = os.getenv("COPILOT_MINI_MODEL", "gpt-5.4-mini")
    COPILOT_REASONING_MODEL: str = os.getenv("COPILOT_REASONING_MODEL", "claude-sonnet-5.5")
    COPILOT_GITHUB_TOKEN: str = os.getenv("COPILOT_GITHUB_TOKEN", "")
    # "pat_bearer" sends the PAT to the inference API; "exchange" trades it for a
    # short-lived Copilot token first. Chosen by the Phase 0 enterprise probe.
    COPILOT_AUTH_MODE: str = os.getenv("COPILOT_AUTH_MODE", "").strip().lower()
    COPILOT_TOKEN_URL: str = os.getenv("COPILOT_TOKEN_URL", "").strip()
    COPILOT_API_BASE_URL: str = os.getenv(
        "COPILOT_API_BASE_URL", f"https://{COPILOT_ENTERPRISE_API_HOST}"
    ).strip()
    # Exact hostnames every configured or exchange-returned Copilot URL must match.
    COPILOT_ALLOWED_HOSTS: list[str] = _env_hosts("COPILOT_ALLOWED_HOSTS", COPILOT_ENTERPRISE_API_HOST)
    # Registered integration identifier; never reuse another product's value.
    COPILOT_INTEGRATION_ID: str = os.getenv("COPILOT_INTEGRATION_ID", "").strip()
    # Deprecated: display-only in logs/health; never used to build request URLs.
    COPILOT_GH_HOST: str = os.getenv("COPILOT_GH_HOST", COPILOT_ENTERPRISE_HOST)
    COPILOT_PROXY: str = os.getenv("COPILOT_PROXY", "http://proxy-us.intel.com:912")
    # "system" uses the OS certificate store; "certifi" uses the Mozilla bundle.
    # COPILOT_CA_BUNDLE, when set, is trusted in addition to either.
    COPILOT_TLS_TRUST: str = os.getenv("COPILOT_TLS_TRUST", "system").strip().lower()
    COPILOT_CA_BUNDLE: str = os.getenv("COPILOT_CA_BUNDLE", "").strip()
    # Overall per-call deadline, including token refresh and the single retry.
    COPILOT_TIMEOUT_S: float = float(os.getenv("COPILOT_TIMEOUT_S", "60"))
    COPILOT_TOKEN_REFRESH_SKEW: float = float(os.getenv("COPILOT_TOKEN_REFRESH_SKEW", "120"))
    COPILOT_MAX_RESPONSE_BYTES: int = int(os.getenv("COPILOT_MAX_RESPONSE_BYTES", str(1024 * 1024)))
    # 0 omits max_tokens from requests; set only after Phase 0 confirms support.
    COPILOT_MAX_TOKENS: int = int(os.getenv("COPILOT_MAX_TOKENS", "0"))
    # Run the mini enrichment/summarization pass before the reasoning call.
    COPILOT_ENABLE_MINI_ENRICH: bool = _env_flag("COPILOT_ENABLE_MINI_ENRICH", True)
    COPILOT_MINI_MIN_CONTEXT_CHARS: int = int(os.getenv("COPILOT_MINI_MIN_CONTEXT_CHARS", "500"))
    # --- LLM (local GitHub Copilot CLI gateway; developer/local-only mode) ---
    COPILOT_CLI_PATH: str = os.getenv("COPILOT_CLI_PATH", "copilot").strip()
    COPILOT_CLI_MINI_MODEL: str = os.getenv("COPILOT_CLI_MINI_MODEL", "fusion").strip()
    COPILOT_CLI_REASONING_MODEL: str = os.getenv("COPILOT_CLI_REASONING_MODEL", "claude-sonnet-5.5").strip()
    # Copilot Fusion routing tier: "balance" (standard tier) or "intelligence".
    # "standard" is accepted as an alias for "balance".
    COPILOT_CLI_AUTO_TIER: str = normalize_cli_auto_tier(os.getenv("COPILOT_CLI_AUTO_TIER", "balance"))
    COPILOT_CLI_TIMEOUT_S: float = float(os.getenv("COPILOT_CLI_TIMEOUT_S", "90"))
    COPILOT_CLI_MAX_CONCURRENCY: int = int(os.getenv("COPILOT_CLI_MAX_CONCURRENCY", "1"))
    COPILOT_CLI_CLEANUP_SESSION: bool = _env_flag("COPILOT_CLI_CLEANUP_SESSION", True)
    COPILOT_CLI_REASONING_EFFORT: str = os.getenv("COPILOT_CLI_REASONING_EFFORT", "").strip().lower()
    # Cost display uses token-credit estimates unless a provider returns exact
    # usage. Adjust this if your internal credit accounting uses a different unit.
    LLM_TOKEN_CREDIT_SIZE: int = int(os.getenv("LLM_TOKEN_CREDIT_SIZE", "1000"))

    # --- Environment, Authentication & RBAC ---
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").strip().lower()
    AUTH_MODE: str = os.getenv("AUTH_MODE", "entra_oidc").strip().lower()
    RBAC_GROUP_VIEWER: list[str] = _env_csv("RBAC_GROUP_VIEWER")
    RBAC_GROUP_ENGINEER: list[str] = _env_csv("RBAC_GROUP_ENGINEER")
    RBAC_GROUP_STAKEHOLDER: list[str] = _env_csv("RBAC_GROUP_STAKEHOLDER")
    RBAC_GROUP_CURATOR: list[str] = _env_csv("RBAC_GROUP_CURATOR")
    RBAC_GROUP_ADMIN: list[str] = _env_csv("RBAC_GROUP_ADMIN")
    # Optional explicit user-to-role allowlists for pilot testing (e.g. "AMR\\alice,GAR\\bob").
    RBAC_USER_VIEWER: list[str] = _env_csv("RBAC_USER_VIEWER")
    RBAC_USER_ENGINEER: list[str] = _env_csv("RBAC_USER_ENGINEER")
    RBAC_USER_STAKEHOLDER: list[str] = _env_csv("RBAC_USER_STAKEHOLDER")
    RBAC_USER_CURATOR: list[str] = _env_csv("RBAC_USER_CURATOR")
    RBAC_USER_ADMIN: list[str] = _env_csv("RBAC_USER_ADMIN")
    # Optional stakeholder product-scope map: "group_or_login=PROD1,PROD2;other=PROD3"
    RBAC_STAKEHOLDER_PRODUCT_SCOPES: str = os.getenv("RBAC_STAKEHOLDER_PRODUCT_SCOPES", "").strip()

    # --- IIS Windows Integrated Auth (AUTH_MODE=iis_headers) ---
    IIS_PROXY_SHARED_SECRET: str = os.getenv("IIS_PROXY_SHARED_SECRET", "").strip()
    IIS_PROXY_SECRET_HEADER: str = os.getenv("IIS_PROXY_SECRET_HEADER", "X-CoTrace-Proxy-Secret").strip()
    IIS_TRUSTED_PROXY_IPS: list[str] = _env_csv("IIS_TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    IIS_USER_HEADER: str = os.getenv("IIS_USER_HEADER", "X-Authenticated-User").strip()
    IIS_GROUPS_HEADER: str = os.getenv("IIS_GROUPS_HEADER", "X-Authenticated-Groups").strip()
    IIS_EMAIL_HEADER: str = os.getenv("IIS_EMAIL_HEADER", "X-Authenticated-Email").strip()
    IIS_NAME_HEADER: str = os.getenv("IIS_NAME_HEADER", "X-Authenticated-Name").strip()
    IIS_PRODUCTS_HEADER: str = os.getenv("IIS_PRODUCTS_HEADER", "X-Authenticated-Products").strip()
    # Resolve Windows AD/AGS groups from {LOGON_USER} when IIS does not inject X-Authenticated-Groups.
    IIS_RESOLVE_AD_GROUPS: bool = _env_flag("IIS_RESOLVE_AD_GROUPS", os.name == "nt")
    IIS_AD_GROUP_CACHE_TTL_S: int = int(os.getenv("IIS_AD_GROUP_CACHE_TTL_S", "300"))

    # --- Microsoft Entra ID OIDC (AUTH_MODE=entra_oidc) ---
    ENTRA_TENANT_ID: str = os.getenv("ENTRA_TENANT_ID", "").strip()
    ENTRA_CLIENT_ID: str = os.getenv("ENTRA_CLIENT_ID", "").strip()
    ENTRA_CLIENT_SECRET: str = os.getenv("ENTRA_CLIENT_SECRET", "").strip()
    ENTRA_REDIRECT_URI: str = os.getenv("ENTRA_REDIRECT_URI", "").strip()
    ENTRA_ISSUER: str = os.getenv("ENTRA_ISSUER", "").strip()
    ENTRA_AUTHORIZE_URL: str = os.getenv("ENTRA_AUTHORIZE_URL", "").strip()
    ENTRA_TOKEN_URL: str = os.getenv("ENTRA_TOKEN_URL", "").strip()
    ENTRA_JWKS_URL: str = os.getenv("ENTRA_JWKS_URL", "").strip()
    ENTRA_SCOPES: str = os.getenv("ENTRA_SCOPES", "openid profile email").strip()
    ENTRA_REQUIRE_MFA_FOR_PRIVILEGED: bool = _env_flag("ENTRA_REQUIRE_MFA_FOR_PRIVILEGED", True)
    OIDC_TX_COOKIE_NAME: str = os.getenv("OIDC_TX_COOKIE_NAME", "cotrace_oidc_tx").strip()

    JWT_SECRET: str = os.getenv("JWT_SECRET") or secrets.token_urlsafe(48)
    FRONTEND_URL: str = os.getenv("FRONTEND_URL", "http://localhost:5173")
    COOKIE_SECURE: bool = _env_flag("COOKIE_SECURE", False)
    SESSION_COOKIE_NAME: str = os.getenv("SESSION_COOKIE_NAME", "session")
    SESSION_TTL_S: int = int(os.getenv("SESSION_TTL_S", str(60 * 60 * 24 * 30)))
    ADMIN_SESSION_TTL_S: int = int(os.getenv("ADMIN_SESSION_TTL_S", str(60 * 60 * 8)))
    SESSION_IDLE_TIMEOUT_S: int = int(os.getenv("SESSION_IDLE_TIMEOUT_S", str(60 * 30)))
    STEP_UP_MAX_AGE_S: int = int(os.getenv("STEP_UP_MAX_AGE_S", str(60 * 15)))
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")

    # --- Rate limiting ---
    RATE_LIMIT_ENABLED: bool = _env_flag("RATE_LIMIT_ENABLED", True)
    RATE_LIMIT_WINDOW_S: int = int(os.getenv("RATE_LIMIT_WINDOW_S", "60"))
    RATE_LIMIT_MAX_REQUESTS: int = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "300"))
    RATE_LIMIT_MUTATION_MAX_REQUESTS: int = int(os.getenv("RATE_LIMIT_MUTATION_MAX_REQUESTS", "120"))

    # --- Jobs / storage ---
    WORK_DIR: str = os.getenv("WORK_DIR", os.path.join(os.getcwd(), ".cotrace_work"))
    JOB_TTL_S: int = int(os.getenv("JOB_TTL_S", str(60 * 60 * 24 * 30)))  # 30 days
    SESSION_REVOCATION_FILE: str = os.getenv(
        "SESSION_REVOCATION_FILE",
        os.path.join(WORK_DIR, "revoked_sessions.json"),
    )

    # --- Logging & Security Audit ---
    APP_DEBUG: bool = _env_flag("COTRACE_DEBUG", False) or _env_flag("APP_DEBUG", False)
    LOG_DIR: str = os.getenv("LOG_DIR", os.getcwd())
    BACKEND_LOG_FILE: str = os.getenv("BACKEND_LOG_FILE", os.path.join(LOG_DIR, "backendLog.txt"))
    FRONTEND_LOG_FILE: str = os.getenv("FRONTEND_LOG_FILE", os.path.join(LOG_DIR, "frontend_Log.txt"))
    FRONTEND_LOG_MAX_CONTEXT_CHARS: int = int(os.getenv("FRONTEND_LOG_MAX_CONTEXT_CHARS", "4000"))
    LOG_MAX_BYTES: int = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))
    LOG_BACKUP_COUNT: int = int(os.getenv("LOG_BACKUP_COUNT", "5"))
    AUDIT_LOG_FILE: str = os.getenv("AUDIT_LOG_FILE", os.path.join(WORK_DIR, "audit.jsonl"))
    AUDIT_SYSLOG_HOST: str = os.getenv("AUDIT_SYSLOG_HOST", "").strip()
    AUDIT_SYSLOG_PORT: int = int(os.getenv("AUDIT_SYSLOG_PORT", "514"))
    REDACTION_EXTRA_PATTERNS_FILE: str = os.getenv("REDACTION_EXTRA_PATTERNS_FILE", "").strip()
    DLP_EGRESS_GATE_ENABLED: bool = _env_flag("DLP_EGRESS_GATE_ENABLED", True)
    AI_MAX_PROMPT_CHARS: int = int(
        os.getenv("AI_MAX_PROMPT_CHARS", "12000" if os.getenv("ENVIRONMENT", "development").strip().lower() == "production" else "24000")
    )
    ANALYSIS_CACHE_ENABLED: bool = _env_flag("ANALYSIS_CACHE_ENABLED", True)
    ANALYSIS_CACHE_FILE: str = os.getenv("ANALYSIS_CACHE_FILE", os.path.join(WORK_DIR, "analysis_cache.json"))
    ANALYSIS_CACHE_SHARED_MIN_CONFIDENCE: float = float(
        os.getenv("ANALYSIS_CACHE_SHARED_MIN_CONFIDENCE", "0.75")
    )
    FEEDBACK_STORE_FILE: str = os.getenv("FEEDBACK_STORE_FILE", os.path.join(WORK_DIR, "feedback.json"))
    INVESTIGATION_ACTION_STORE_FILE: str = os.getenv("INVESTIGATION_ACTION_STORE_FILE", os.path.join(WORK_DIR, "investigation_actions.json"))
    PRODUCT_POLICY_FILE: str = os.getenv("PRODUCT_POLICY_FILE", os.path.join(WORK_DIR, "product_policy.json"))
    STRICT_PRODUCT_CLASSIFICATION: bool = _env_flag("STRICT_PRODUCT_CLASSIFICATION", False)
    UPLOAD_ZIP_MAX_FILES: int = int(os.getenv("UPLOAD_ZIP_MAX_FILES", "20000"))
    UPLOAD_ZIP_MAX_TOTAL_BYTES: int = int(os.getenv("UPLOAD_ZIP_MAX_TOTAL_BYTES", str(2 * 1024 * 1024 * 1024)))
    UPLOAD_ZIP_MAX_FILE_BYTES: int = int(os.getenv("UPLOAD_ZIP_MAX_FILE_BYTES", str(512 * 1024 * 1024)))
    CLEANUP_JOB_WORKDIR_AFTER_RUN: bool = _env_flag("CLEANUP_JOB_WORKDIR_AFTER_RUN", True)

    # --- Preprocessing (FTRunner-primary) ---
    DEBUG_EXCERPT_CHAR_BUDGET: int = int(os.getenv("DEBUG_EXCERPT_CHAR_BUDGET", "6000"))
    FTRUNNER_SNIPPET_CHAR_BUDGET: int = int(os.getenv("FTRUNNER_SNIPPET_CHAR_BUDGET", "2000"))
    ZIP_MAX_TOTAL_BYTES: int = int(os.getenv("ZIP_MAX_TOTAL_BYTES", str(200 * 1024 * 1024)))
    ZIP_MAX_FILE_BYTES: int = int(os.getenv("ZIP_MAX_FILE_BYTES", str(100 * 1024 * 1024)))
    ZIP_MAX_DEPTH: int = int(os.getenv("ZIP_MAX_DEPTH", "3"))

    # --- Preprocessed JSON artifact ---
    # schema_version is stamped into every emitted <product_code>.json so
    # consumers can detect the compact contract. "compact" mode omits empty/
    # default fields, drops always-empty diagnosis placeholders, caps snippets
    # and writes minified JSON. "legacy" mode preserves the original pretty,
    # fully-populated shape. PRETTY forces indentation for debugging; GZIP
    # writes an additional <product_code>.json.gz alongside the raw file.
    PREPROCESSED_SCHEMA_VERSION: int = 2
    PREPROCESSED_JSON_FORMAT: str = os.getenv("PREPROCESSED_JSON_FORMAT", "compact")  # compact | legacy
    PREPROCESSED_JSON_PRETTY: bool = _env_flag("PREPROCESSED_JSON_PRETTY", False)
    PREPROCESSED_JSON_GZIP: bool = _env_flag("PREPROCESSED_JSON_GZIP", False)

    # --- Product-aware diagnosis (knowledge pack) ---
    # When enabled, failed-unit diagnosis retrieves curated product summaries by
    # PRODUCTCODE and sends only those summaries (never whole documents or raw
    # extracted text) alongside the bounded redacted failure excerpt.
    PRODUCT_KNOWLEDGE_ENABLED: bool = _env_flag("PRODUCT_KNOWLEDGE_ENABLED", True)
    # Repo-root generated artifacts (gitignored; may contain proprietary summaries).
    PRODUCT_KNOWLEDGE_MANIFEST_FILE: str = os.getenv(
        "PRODUCT_KNOWLEDGE_MANIFEST_FILE", _repo_path("product_knowledge.json")
    )
    PRODUCT_KNOWLEDGE_INDEX_FILE: str = os.getenv(
        "PRODUCT_KNOWLEDGE_INDEX_FILE", _repo_path("product_knowledge_index.json")
    )
    PRODUCT_KNOWLEDGE_SECTIONS_FILE: str = os.getenv(
        "PRODUCT_KNOWLEDGE_SECTIONS_FILE", _repo_path("product_knowledge_sections.jsonl")
    )
    PRODUCT_KNOWLEDGE_PLAYBOOKS_FILE: str = os.getenv(
        "PRODUCT_KNOWLEDGE_PLAYBOOKS_FILE", _repo_path("admin_playbooks.json")
    )
    PRODUCT_KNOWLEDGE_INTEGRITY_FILE: str = os.getenv(
        "PRODUCT_KNOWLEDGE_INTEGRITY_FILE", _repo_path("knowledge_integrity.json")
    )
    KNOWLEDGE_INTEGRITY_ENABLED: bool = _env_flag("KNOWLEDGE_INTEGRITY_ENABLED", True)
    KNOWLEDGE_INTEGRITY_KEY: str = os.getenv("KNOWLEDGE_INTEGRITY_KEY", "").strip()
    # Source folders scanned for supporting product documents. Both are optional.
    PRODUCT_KNOWLEDGE_SOURCE_DIRS: list[str] = [
        p for p in os.getenv(
            "PRODUCT_KNOWLEDGE_SOURCE_DIRS",
            os.pathsep.join([_repo_path("Log_Files_Folder"), _repo_path("Product_Docs")]),
        ).split(os.pathsep) if p.strip()
    ]
    # Curated-docs folder used by the Knowledge UI upload route.
    PRODUCT_KNOWLEDGE_DOCS_DIR: str = os.getenv(
        "PRODUCT_KNOWLEDGE_DOCS_DIR", _repo_path("Product_Docs")
    )
    # Filename globs treated as supported source documents.
    PRODUCT_KNOWLEDGE_SCAN_GLOBS: list[str] = [
        g for g in os.getenv(
            "PRODUCT_KNOWLEDGE_SCAN_GLOBS", "*.pdf,*.docx,*.xlsx"
        ).split(",") if g.strip()
    ]
    # Retrieval / prompt budgets.
    PRODUCT_KNOWLEDGE_TOP_K: int = int(os.getenv("PRODUCT_KNOWLEDGE_TOP_K", "4"))
    PRODUCT_KNOWLEDGE_MAX_CONTEXT_CHARS: int = int(
        os.getenv("PRODUCT_KNOWLEDGE_MAX_CONTEXT_CHARS", "4000")
    )
    # Sectioning bounds for parsed documents (chars).
    PRODUCT_KNOWLEDGE_SECTION_MAX_CHARS: int = int(
        os.getenv("PRODUCT_KNOWLEDGE_SECTION_MAX_CHARS", "6000")
    )
    PRODUCT_KNOWLEDGE_SECTION_MIN_CHARS: int = int(
        os.getenv("PRODUCT_KNOWLEDGE_SECTION_MIN_CHARS", "200")
    )
    # Upload limits for the Knowledge UI (single-document uploads).
    PRODUCT_KNOWLEDGE_UPLOAD_MAX_BYTES: int = int(
        os.getenv("PRODUCT_KNOWLEDGE_UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    )
    # Ingestion-time summarization model (GPT 5.4-mini per plan).
    PRODUCT_KNOWLEDGE_SUMMARY_MODEL: str = os.getenv(
        "PRODUCT_KNOWLEDGE_SUMMARY_MODEL", "gpt-5.4-mini"
    )

    # --- Authoritative acronym glossary ---
    # A repo-local glossary that injects APPROVED acronym expansions into every
    # diagnosis prompt and records unknown acronyms as pending review instead of
    # letting the LLM invent full forms. Pending entries are never authoritative.
    PRODUCT_ACRONYM_GLOSSARY_ENABLED: bool = _env_flag("PRODUCT_ACRONYM_GLOSSARY_ENABLED", True)
    # Repo-root store (gitignored; may contain proprietary terminology). Commit
    # only the example/schema (product_acronyms.example.json).
    PRODUCT_ACRONYM_GLOSSARY_FILE: str = os.getenv(
        "PRODUCT_ACRONYM_GLOSSARY_FILE", _repo_path("product_acronyms.json")
    )
    # Append newly observed, undefined acronyms as needs_review entries.
    PRODUCT_ACRONYM_UNKNOWN_APPEND_ENABLED: bool = _env_flag(
        "PRODUCT_ACRONYM_UNKNOWN_APPEND_ENABLED", True
    )
    # Cap how many approved expansions are injected into a single prompt.
    PRODUCT_ACRONYM_MAX_PROMPT_ENTRIES: int = int(
        os.getenv("PRODUCT_ACRONYM_MAX_PROMPT_ENTRIES", "40")
    )
    # Candidate acronym token length bounds (pure-uppercase tokens only).
    PRODUCT_ACRONYM_MIN_LEN: int = int(os.getenv("PRODUCT_ACRONYM_MIN_LEN", "2"))
    PRODUCT_ACRONYM_MAX_LEN: int = int(os.getenv("PRODUCT_ACRONYM_MAX_LEN", "6"))
    # Extra stopwords (comma-separated) folded into the built-in noise filter.
    PRODUCT_ACRONYM_EXTRA_STOPWORDS: list[str] = [
        w.strip().upper() for w in os.getenv("PRODUCT_ACRONYM_EXTRA_STOPWORDS", "").split(",")
        if w.strip()
    ]

    # --- CORS (dev) ---
    CORS_ORIGINS: list[str] = os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")

    # Production-hardened prompt minimization ceilings applied when ENVIRONMENT=production
    # unless explicitly overridden by environment variable.
    _PRODUCTION_BUDGET_DEFAULTS: dict[str, int] = {
        "DEBUG_EXCERPT_CHAR_BUDGET": 4000,
        "FTRUNNER_SNIPPET_CHAR_BUDGET": 1500,
        "PRODUCT_KNOWLEDGE_MAX_CONTEXT_CHARS": 2500,
        "PRODUCT_KNOWLEDGE_SECTION_MAX_CHARS": 4000,
        "PRODUCT_KNOWLEDGE_TOP_K": 3,
        "PRODUCT_ACRONYM_MAX_PROMPT_ENTRIES": 25,
        "AI_MAX_PROMPT_CHARS": 12000,
    }

    def apply_production_prompt_budgets(self) -> None:
        """Tighten prompt/context budgets to production ceilings unless explicitly overridden."""
        if (self.ENVIRONMENT or "").strip().lower() != "production":
            return
        for attr, prod_cap in self._PRODUCTION_BUDGET_DEFAULTS.items():
            if os.getenv(attr) is not None:
                continue
            current = int(getattr(self, attr))
            if current > prod_cap:
                setattr(self, attr, prod_cap)

    def validate_security_posture(self) -> None:
        """Fail fast on invalid environment/auth settings or unsafe production defaults."""
        env = (self.ENVIRONMENT or "").strip().lower()
        if env not in ENVIRONMENTS:
            raise RuntimeError(
                f"ENVIRONMENT={self.ENVIRONMENT!r} is invalid. Expected one of: "
                f"{', '.join(sorted(ENVIRONMENTS))}."
            )
        self.ENVIRONMENT = env
        self.apply_production_prompt_budgets()

        auth_mode = (self.AUTH_MODE or "").strip().lower()
        if auth_mode not in AUTH_MODES:
            raise RuntimeError(
                f"AUTH_MODE={self.AUTH_MODE!r} is invalid. Expected one of: "
                f"{', '.join(sorted(AUTH_MODES))}."
            )
        self.AUTH_MODE = auth_mode

        provider = normalize_llm_provider(self.LLM_PROVIDER)
        if self.ADMIN_SESSION_TTL_S <= 0 or self.ADMIN_SESSION_TTL_S > 28800:
            raise RuntimeError(
                "ADMIN_SESSION_TTL_S must be between 1 and 28800 seconds (8 hours)."
            )
        if self.SESSION_IDLE_TIMEOUT_S <= 0:
            raise RuntimeError("SESSION_IDLE_TIMEOUT_S must be greater than 0.")
        if self.STEP_UP_MAX_AGE_S <= 0:
            raise RuntimeError("STEP_UP_MAX_AGE_S must be greater than 0.")

        if env == "production":
            if auth_mode == "dev_local":
                raise RuntimeError(
                    "AUTH_MODE='dev_local' is forbidden when ENVIRONMENT='production'. "
                    "Configure 'iis_headers' or 'entra_oidc'."
                )
            if (self.ADMIN_PASSWORD or "").strip():
                raise RuntimeError(
                    "ADMIN_PASSWORD is retired and must not be set when ENVIRONMENT='production'. "
                    "Grant admin access exclusively via enterprise SSO groups."
                )
            if provider == "copilot_cli":
                raise RuntimeError(
                    "LLM_PROVIDER='copilot_cli' is forbidden when ENVIRONMENT='production'. "
                    "Use 'copilot_http' (after IAPM sign-off) or 'offline_stub'."
                )
            if len((self.JWT_SECRET or "").encode("utf-8")) < 32:
                raise RuntimeError(
                    "JWT_SECRET must be at least 32 bytes (256 bits) when ENVIRONMENT='production'."
                )
            if (self.KNOWLEDGE_INTEGRITY_KEY or "").strip() and len(self.KNOWLEDGE_INTEGRITY_KEY.encode("utf-8")) < 32:
                raise RuntimeError(
                    "KNOWLEDGE_INTEGRITY_KEY must be at least 32 bytes (256 bits) when ENVIRONMENT='production'."
                )
            if not self.COOKIE_SECURE:
                raise RuntimeError(
                    "COOKIE_SECURE must be enabled (1/true) when ENVIRONMENT='production'."
                )
            if auth_mode == "iis_headers":
                if len(self.IIS_PROXY_SHARED_SECRET.encode("utf-8")) < 16:
                    raise RuntimeError(
                        "IIS_PROXY_SHARED_SECRET must be at least 16 bytes when AUTH_MODE='iis_headers' in production."
                    )
                if not self.IIS_TRUSTED_PROXY_IPS:
                    raise RuntimeError(
                        "IIS_TRUSTED_PROXY_IPS must list trusted loopback proxy IPs when AUTH_MODE='iis_headers'."
                    )
            if auth_mode == "entra_oidc":
                if not self.ENTRA_CLIENT_ID or not self.ENTRA_REDIRECT_URI:
                    raise RuntimeError(
                        "ENTRA_CLIENT_ID and ENTRA_REDIRECT_URI are required when AUTH_MODE='entra_oidc' in production."
                    )
                if not self.ENTRA_REDIRECT_URI.lower().startswith("https://"):
                    raise RuntimeError(
                        "ENTRA_REDIRECT_URI must use https:// when ENVIRONMENT='production'."
                    )
                has_explicit_endpoints = all((
                    self.ENTRA_ISSUER,
                    self.ENTRA_AUTHORIZE_URL,
                    self.ENTRA_TOKEN_URL,
                    self.ENTRA_JWKS_URL,
                ))
                if not self.ENTRA_TENANT_ID and not has_explicit_endpoints:
                    raise RuntimeError(
                        "ENTRA_TENANT_ID (or explicit ENTRA_ISSUER/AUTHORIZE/TOKEN/JWKS URLs) "
                        "is required when AUTH_MODE='entra_oidc' in production."
                    )

    def validate_enterprise_only(self) -> None:
        """Fail fast unless the AI backend and security posture are permitted.

        The public GitHub Models provider has been removed and public github.com
        Copilot sessions are not permitted.
        """
        self.validate_security_posture()
        requested = (self.LLM_PROVIDER or "").strip().lower()
        env_requested = (os.getenv("LLM_PROVIDER") or "").strip().lower()
        if requested in _DEPRECATED_PROVIDER_ALIASES or env_requested in _DEPRECATED_PROVIDER_ALIASES:
            log.warning("LLM_PROVIDER=copilot_sdk is deprecated; using canonical 'copilot_http'.")
        provider = normalize_llm_provider(requested)
        if provider not in ("copilot_http", "copilot_cli", "offline_stub"):
            raise RuntimeError(
                f"LLM_PROVIDER={self.LLM_PROVIDER!r} is not permitted. Only "
                "'copilot_http' (enterprise Copilot), 'copilot_cli' (local Copilot CLI), "
                "or 'offline_stub' are allowed."
            )
        self.LLM_PROVIDER = provider
        if provider == "copilot_http":
            self.validate_copilot_transport()
        elif provider == "copilot_cli":
            self.validate_copilot_cli()

    def validate_copilot_cli(self) -> None:
        """Raise ``RuntimeError`` unless the local Copilot CLI gateway settings are valid."""
        if (self.COPILOT_GH_HOST or "").strip().lower() in _PUBLIC_COPILOT_HOSTS:
            raise RuntimeError(
                f"COPILOT_GH_HOST={self.COPILOT_GH_HOST!r} targets a public GitHub host. "
                f"Enterprise Copilot host is required (e.g. {COPILOT_ENTERPRISE_HOST})."
            )
        try:
            resolve_copilot_cli_executable(self.COPILOT_CLI_PATH)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        if self.COPILOT_CLI_TIMEOUT_S <= 0:
            raise RuntimeError("COPILOT_CLI_TIMEOUT_S must be greater than 0.")
        if self.COPILOT_CLI_MAX_CONCURRENCY < 1:
            raise RuntimeError("COPILOT_CLI_MAX_CONCURRENCY must be at least 1.")
        if self.COPILOT_MAX_RESPONSE_BYTES <= 0:
            raise RuntimeError("COPILOT_MAX_RESPONSE_BYTES must be greater than 0.")
        if not (self.COPILOT_CLI_MINI_MODEL or "").strip() or self.COPILOT_CLI_MINI_MODEL.strip().startswith("-"):
            raise RuntimeError("COPILOT_CLI_MINI_MODEL must be a valid model name.")
        if not (self.COPILOT_CLI_REASONING_MODEL or "").strip() or self.COPILOT_CLI_REASONING_MODEL.strip().startswith("-"):
            raise RuntimeError("COPILOT_CLI_REASONING_MODEL must be a valid model name.")
        normalized_tier = normalize_cli_auto_tier(self.COPILOT_CLI_AUTO_TIER)
        if normalized_tier not in _COPILOT_CLI_AUTO_TIERS:
            raise RuntimeError(
                "COPILOT_CLI_AUTO_TIER must be empty or one of 'balance' (standard) or 'intelligence'."
            )
        self.COPILOT_CLI_AUTO_TIER = normalized_tier
        if (self.COPILOT_CLI_REASONING_EFFORT or "").strip().lower() not in _COPILOT_CLI_REASONING_EFFORTS:
            raise RuntimeError(
                "COPILOT_CLI_REASONING_EFFORT must be empty or one of "
                "'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'."
            )
        if self.COPILOT_PROXY:
            proxy = urlsplit(self.COPILOT_PROXY)
            if proxy.scheme not in ("http", "https") or not proxy.hostname:
                raise RuntimeError("COPILOT_PROXY must be an http:// or https:// proxy URL.")
        bundle = self.COPILOT_CA_BUNDLE
        if bundle and not (os.path.isfile(bundle) and os.access(bundle, os.R_OK)):
            raise RuntimeError("COPILOT_CA_BUNDLE does not point to a readable file.")

    def validate_copilot_transport(self) -> None:
        """Raise ``RuntimeError`` unless the Copilot HTTPS settings are complete and safe."""
        if (self.COPILOT_GH_HOST or "").strip().lower() in _PUBLIC_COPILOT_HOSTS:
            raise RuntimeError(
                f"COPILOT_GH_HOST={self.COPILOT_GH_HOST!r} targets a public GitHub host. "
                f"Enterprise Copilot host is required (e.g. {COPILOT_ENTERPRISE_HOST})."
            )
        if not self.COPILOT_GITHUB_TOKEN.strip():
            raise RuntimeError("COPILOT_GITHUB_TOKEN is required for LLM_PROVIDER=copilot_http.")
        if self.COPILOT_AUTH_MODE not in COPILOT_AUTH_MODES:
            raise RuntimeError("COPILOT_AUTH_MODE must be 'pat_bearer' or 'exchange'.")
        if not self.COPILOT_ALLOWED_HOSTS:
            raise RuntimeError("COPILOT_ALLOWED_HOSTS must list the approved Copilot hostnames.")
        if self.COPILOT_AUTH_MODE == "exchange" and not self.COPILOT_TOKEN_URL:
            raise RuntimeError("COPILOT_TOKEN_URL is required when COPILOT_AUTH_MODE=exchange.")
        if self.COPILOT_AUTH_MODE == "pat_bearer" and not self.COPILOT_API_BASE_URL:
            raise RuntimeError("COPILOT_API_BASE_URL is required when COPILOT_AUTH_MODE=pat_bearer.")
        api_host = (urlsplit(self.COPILOT_API_BASE_URL).hostname or "").lower().rstrip(".")
        if api_host == COPILOT_ENTERPRISE_HOST:
            raise RuntimeError(
                f"COPILOT_API_BASE_URL points at the GitHub web host {COPILOT_ENTERPRISE_HOST!r}; "
                f"use https://{COPILOT_ENTERPRISE_API_HOST}."
            )
        try:
            for label, url in (
                ("COPILOT_TOKEN_URL", self.COPILOT_TOKEN_URL),
                ("COPILOT_API_BASE_URL", self.COPILOT_API_BASE_URL),
            ):
                if url:
                    validate_copilot_url(url, self.COPILOT_ALLOWED_HOSTS, label)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        if self.COPILOT_PROXY:
            proxy = urlsplit(self.COPILOT_PROXY)
            if proxy.scheme not in ("http", "https") or not proxy.hostname:
                raise RuntimeError("COPILOT_PROXY must be an http:// or https:// proxy URL.")
        if self.COPILOT_TIMEOUT_S <= 0:
            raise RuntimeError("COPILOT_TIMEOUT_S must be greater than 0.")
        if self.COPILOT_TOKEN_REFRESH_SKEW < 0:
            raise RuntimeError("COPILOT_TOKEN_REFRESH_SKEW must not be negative.")
        if self.COPILOT_MAX_RESPONSE_BYTES <= 0:
            raise RuntimeError("COPILOT_MAX_RESPONSE_BYTES must be greater than 0.")
        if self.COPILOT_MAX_TOKENS < 0:
            raise RuntimeError("COPILOT_MAX_TOKENS must not be negative.")
        if self.COPILOT_TLS_TRUST not in _COPILOT_TLS_TRUST_OPTIONS:
            raise RuntimeError("COPILOT_TLS_TRUST must be 'system' or 'certifi'.")
        bundle = self.COPILOT_CA_BUNDLE
        if bundle and not (os.path.isfile(bundle) and os.access(bundle, os.R_OK)):
            raise RuntimeError("COPILOT_CA_BUNDLE does not point to a readable file.")


settings = Settings()
