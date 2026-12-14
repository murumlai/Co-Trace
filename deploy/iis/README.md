# Deploying Co-Trace Behind Intel IIS (Windows Integrated Authentication)

This guide configures Co-Trace on a domain-joined Windows IIS server using **`AUTH_MODE=iis_headers`**. Employees **only need browser access** to the hosted HTTPS page—no RDP or server OS login is required, and no Microsoft Entra App Registration is needed.

---

## 1. IIS Prerequisites (Remote Server)

1. Install IIS role features:
   - **Web Server → Security → Windows Authentication**
   - **URL Rewrite 2.1**
   - **Application Request Routing (ARR) 3.0** → in IIS Manager (server root) → **Application Request Routing Cache → Server Proxy Settings** → check **Enable proxy** → Apply.
2. Bind an **HTTPS** certificate to the Co-Trace IIS site (terminate TLS at IIS).
3. In IIS Manager (Co-Trace site) → **URL Rewrite → View Server Variables → Add** each of these 7 variables:
   - `HTTP_X_COTRACE_PROXY_SECRET`
   - `HTTP_X_AUTHENTICATED_USER`
   - `HTTP_X_AUTHENTICATED_GROUPS`
   - `HTTP_X_AUTHENTICATED_EMAIL`
   - `HTTP_X_AUTHENTICATED_NAME`
   - `HTTP_X_AUTHENTICATED_PRODUCTS`
   - `HTTP_X_FORWARDED_PROTO`

---

## 2. Configure `web.config`

1. Generate two strong random secrets (store in your enterprise secret manager / encrypted IIS config; **never commit to git**):
   ```powershell
   $proxySecret = [Convert]::ToBase64String((1..32 | ForEach-Object { Get-Random -Maximum 256 }))
   $jwtSecret   = [Convert]::ToBase64String((1..48 | ForEach-Object { Get-Random -Maximum 256 }))
   ```
2. Copy [`web.config.example`](./web.config.example) to your IIS site root as `web.config` (`deploy/iis/web.config` is gitignored).
3. Replace `__REPLACE_WITH_IIS_PROXY_SHARED_SECRET__` with `$proxySecret`.
4. Confirm **Anonymous Authentication** is **Disabled** and **Windows Authentication** is **Enabled** (Negotiate / Kerberos) on the IIS site.

---

## 3. Start Co-Trace FastAPI Bound to Loopback (`127.0.0.1:8000`)

Run Co-Trace under a dedicated least-privilege Windows service / app-pool identity (with NTFS ACLs restricted on `WORK_DIR`, `Product_Docs`, and knowledge JSON files):

```powershell
$env:ENVIRONMENT = "production"
$env:AUTH_MODE = "iis_headers"
$env:COOKIE_SECURE = "1"
$env:JWT_SECRET = $jwtSecret

# Pre-IAPM production posture: keep offline_stub until IAPM clears copilot_http
$env:LLM_PROVIDER = "offline_stub"

# Trusted IIS reverse-proxy settings
$env:IIS_PROXY_SHARED_SECRET = $proxySecret
$env:IIS_TRUSTED_PROXY_IPS = "127.0.0.1,::1"

# Automatically resolve Intel AD/AGS groups from {LOGON_USER} across AMR/GAR/GER/CCR
$env:IIS_RESOLVE_AD_GROUPS = "1"
$env:IIS_AD_GROUP_CACHE_TTL_S = "300"

# Map Intel AGS/AD groups to Co-Trace RBAC roles:
$env:RBAC_GROUP_VIEWER      = "<AGS-Viewer-Group>"
$env:RBAC_GROUP_ENGINEER    = "<AGS-Engineer-Group>"
$env:RBAC_GROUP_STAKEHOLDER = "<AGS-Stakeholder-Group>"
$env:RBAC_GROUP_CURATOR     = "<AGS-Curator-Group>"
$env:RBAC_GROUP_ADMIN       = "<AGS-Admin-Group>"

# Optional: explicit user-to-role allowlist for initial 2-user pilot testing before AGS groups exist
# $env:RBAC_USER_ENGINEER = "AMR\alice,GAR\bob"
# $env:RBAC_USER_ADMIN    = "AMR\your_idsid"

# Optional: scope Stakeholder cross-user reads to authorized products
# $env:RBAC_STAKEHOLDER_PRODUCT_SCOPES = "<AGS-Stakeholder-Group>=PROD1,PROD2"

$env:FRONTEND_URL = "https://<your-iis-hostname>"
$env:CORS_ORIGINS = "https://<your-iis-hostname>"

# Ensure frontend/dist is built first (cd frontend && npm run build)
.\backend\.venv\Scripts\python.exe backend\run_backend.py --host 127.0.0.1 --port 8000
```

---

## 4. End-to-End Verification Checklist (2 Intel Employees)

1. **Employee A** opens `https://<your-iis-hostname>/` in Edge:
   - Signed in automatically (no login prompt on corporate Intranet).
   - Header displays **`<EmployeeA_IDSID>`** and their role badge (e.g., **`engineer`**).
   - Uploads a test batch and copies the batch URL (`/?job=<job_id>`).
2. **Employee B** opens `https://<your-iis-hostname>/` from their laptop:
   - Header displays **`<EmployeeB_IDSID>`** + role badge.
   - **Recent batches** does **not** show Employee A's batch.
   - Navigating directly to Employee A's `/?job=<job_id>` returns **Saved batch unavailable (`404`)**.
3. **Spoofed-header test:** From a client laptop, send forged `X-Authenticated-User: AMR\admin` and `X-Authenticated-Groups: <AGS-Admin-Group>` headers to `https://<your-iis-hostname>/api/me` — IIS strips and overwrites them with the caller's real `{LOGON_USER}`.
4. **Audit trail:** Check `.cotrace_work\audit.jsonl` on the IIS server for distinct `actor_id` (`iis:amr\<idsid>`) entries and verify chain integrity:
   ```powershell
   .\backend\.venv\Scripts\python.exe -c "from app.audit_log import verify_audit_chain; print(verify_audit_chain('.cotrace_work/audit.jsonl'))"
   ```
