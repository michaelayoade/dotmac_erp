# Changelog

All notable changes to DotMac ERP are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added
- Product-owned Expense permission and role-grant declarations, with an
  additive deployment migration that materializes all 35 module keys, the
  three separately tiered payout dependencies, and their baseline grants
  without erasing operator state.
- Versioned, tenant-bound read projection for Backoffice People backfill and
  reconciliation, protected by an explicit service-principal scope.
- Exact two-directional retirement ledger for ERP writers of projected People
  fields across runtime services, workers, scripts, and tools.

### Removed
- Retired the legacy CRM material-request sync transport
  (`GET/POST /sync/crm/material-requests` and canonical `/api/v1` variants);
  Sub material support remains available through `/sync/sub/material-requests`.

### Fixed
- Dotmac Sub payments in a channel with no bank rule (for example bank transfer
  or cash) are now routed to the v1 bank account Finance chooses per Sub
  receiving account, and one for cash, on a new Sub Receiving Accounts settings
  page; payments still held for lack of an account are counted by channel and
  receiving account on that page and on the Sub sync dashboard.
- Expense routes no longer depend on an optional seed script having run; normal
  Alembic deployment now provisions the declared catalogue and baseline roles.
- Authored Expense role bundles are now validated at application startup, so an
  undeclared or malformed permission reference fails before requests are served.

## [1.33.0] - 2026-08-18

### Added
- Employee search by name, employee code, or email on Leave Allocations and the Leave Balance Report.
- Executable PostgreSQL reachability evidence for the cross-organization retirement ledger.

### Changed
- Cross-organization callers are classified by explicit retirement disposition and protected-relation reach.
- Engineering standards are pinned to the accepted connector runtime authority revision.

### Fixed
- Removed four cross-organization bypass regions that did not guard protected relations.

## [1.32.0] - 2026-08-15

### Added
- Repeatable employee self-service submission for qualifications, certifications, skills, dependants, and documents using approval-backed batch envelopes and itemized HR review.
- Kernel-compatible `tenants`/`tenant_domains` catalogue projected from authoritative ERP Organizations, with one same-transaction reconciler and shared-module RLS scope bridge.
- Executable fresh and predecessor-upgrade PostgreSQL rehearsal that pins the installed Kernel lineage's exact revision-0001 collision without stamping it or leaking database-role changes.

### Changed
- HR info change review now supports tenant-scoped batch detail pages plus approve-all and reject-all actions that operate through the owning service layer.
- ERP Organization sessions now prime both `app.current_organization_id` and `app.current_tenant`; the independent kernel migration lineage and stateful modules remain gated on explicit revision-0001 dispositions.

### Fixed
- Self-service pending evidence cleanup now rolls back all uploaded files for failed batch submissions and preserves duplicate checks across pending and approved employee-profile items.
- Production deploys now enforce the stable `dotmac` Docker Compose project name so revision-named release worktrees update the existing stack instead of colliding with fixed container names.

## [1.1.9] - 2026-05-22

### Fixed
- Fixed AP invoice edit responses so invoice IDs are captured before commit and edit-page comment forms are no longer nested inside the invoice form.

## [1.1.4] - 2026-05-20

### Fixed
- Fixed hardened Nuitka package layout so compiled `app.services` and `app.models` imports resolve at runtime.

## [1.1.3] - 2026-05-20

### Fixed
- Allowed Alembic migrations to run in hardened images after model source removal.

## [1.1.2] - 2026-05-20

### Fixed
- Fixed Alembic model imports so the hardened release image health check can run migrations.

## [1.1.1] - 2026-05-20

### Fixed
- Suppressed FA1 application confirmation emails.
- Fixed employee edit save toast feedback.
- Fixed the version badge test fallback for release metadata.

## [1.1.0] - 2026-05-19

### Added
- HR birthday email automation with scheduler wiring and task coverage.
- Employee person-edit web/API test coverage for HR profile updates.

### Changed
- Release metadata now treats the live app as the `1.x` production line.
- Storage configuration supports explicit S3 connection/read timeouts.
- Email and password-reset flows include small reliability and presentation updates.

## [2026-02-28]

### Added
- **Seabone agent orchestration scripts** — `scripts/` directory now contains the full Seabone multi-agent automation suite: `orchestrator.sh` (task queue driver), `coordinator.sh` (deterministic cycle scheduler), `fleet-manager.sh` (agent lifecycle), `spawn-agent.sh` (worktree-isolated agent launcher), `sentinel.sh` (health monitor), `pm-agent.sh` (project manager), `analyst.sh` (codebase analysis), `docs-agent.sh` (documentation agent), `deps-agent.sh` (dependency auditor), `metrics-agent.sh` (KPI tracker), `rollback-agent.sh` (revert handler), `conflict-detector.sh` (merge conflict guard), `shared-context.sh` (cross-agent context sharing), `json-lock.sh` (atomic JSON state updates), `batch-tasks.sh` (bulk task injection), `list-tasks.sh` (task queue inspector), `check-agents.sh` (agent health checks), `review-pr.sh` (automated PR review), `ci-monitor.sh` (CI status poller), `cleanup-worktrees.sh` (stale worktree cleanup), `notify-telegram.sh` (Telegram alerting)

## [2026-02-27]

### Added
- **Employee rehire endpoint** — new `POST /people/employees/{id}/rehire` API endpoint with schema validation and service layer support; reinstates terminated employees without creating a new record
- **Scheduling self-service views** — employees can now view their own schedules and shift swaps via the self-service portal (`/people/self/scheduling`)
- **Shift pattern rotation lines** — shift patterns now support configurable rotation lines (days per rotation cycle), with migration and updated pattern form UI
- **Employee loan type nullable** — `loan_type_id` on `EmployeeLoan` made optional via migration; supports ad-hoc loan entries without a predefined type
- **Coach task queue** — new `app/tasks/coach.py` Celery task for automated coach insight generation, wired into the beat schedule
- **Payslip PDF branding tests** — new test suite `tests/services/test_payslip_pdf_branding.py` covering logo and branding embedding in PDF payslips
- **Scheduling rotation line tests** — new test suite `tests/services/test_scheduling_rotation_lines.py` covering shift pattern rotation logic

### Fixed
- **Payroll: triple payslip email eliminated** — `notify_payslip_posted()` was being called from approval paths (approval ≠ posting) and from individual GL posting paths causing emails sent 2–3× per slip; removed from approval/posting paths and consolidated to the explicit "Send Payslip Emails" action; notification channel changed from `BOTH` to `IN_APP` (dedicated Celery task handles email)
- **Payroll: PDF attachment failures** — Celery `send_payslip_email` task was triggering lazy-load failures when the DB connection dropped mid-task; all relationships now eagerly loaded (`employee`, `org`, `branding`, `department`, `designation`, `earnings`, `deductions`)
- **Payroll: payout status check corrected** — payout status check used `APPROVED` when posted payrolls have status `POSTED`; also replaced `func.now()` with `datetime.now(UTC)` for timezone-aware comparison
- **Payroll: salary slip assignment lookup** — update path used incorrect assignment lookup, causing proration and suspension deduction errors for mid-period changes
- **Payroll: net pay floor** — `net_pay` can no longer go negative; minimum clamped to 0 in both `create` and `update` paths
- **Payroll: employer pension detection** — employer pension was identified by string matching on component name (fragile); now uses component code lookup
- **Payroll: duplicate variable_amount assignment** — redundant double-assignment of `variable_amount` removed from salary slip service
- **Payroll: PAYE calculator SQLAlchemy 2.0 migration** — all `db.query()` calls in `paye_calculator.py` migrated to `select()` + `db.scalars()`
- **Payroll: loan multi-tenancy** — `organization_id` filter added to all loan queries in payroll service (previously queried across all orgs)
- **Payroll: service layer commit discipline** — `db.commit()` replaced with `db.flush()` in 12 locations across 4 service files (`payroll_service.py`, `salary_slip_service.py`, `paye_calculator.py`, payroll tasks); caller now controls transaction boundary
- **`payment_days` calculation** — proration now correctly computes `payment_days` from the salary period dates rather than defaulting to calendar days

### Changed
- **Payslip PDF** — branding and logo embedding improved; org logo now consistently renders in generated PDF payslips
- **Coach insights** — insight generation updated with new signal types and settings page improvements (`admin/settings/coach.html`)
- **Finance settings web service** — extended with additional form context methods for settings management pages
- **Docker Compose switched to pre-built GHCR image** — `docker-compose.yml` app service now pulls `ghcr.io/michaelayoade/dotmac_erp:latest` instead of building from source (`build: .`); deployment no longer requires Docker build toolchain or source access
- **Frontend accessibility and responsive fixes** — template audit across 11 templates: dark-mode pairing corrected on `macros.html`, fleet detail pages (`document_detail.html`, `incident_detail.html`, `maintenance_detail.html`), `people/hr/employees.html`, `procurement/contracts/detail.html`, and `projects/templates/form.html`; responsive layout and form structure fixes in `expense/claim_item_detail.html`, `finance/banking/rule_form.html`, `finance/reports/analysis.html`, and `admin/settings/branding.html` (PR #20)
- **Web route handlers converted from `async def` to `def`** — ~394 `async def` handlers across ~44 files in `app/web/` converted to synchronous `def` to comply with CLAUDE.md architecture rules; SQLAlchemy sessions are sync and `async def` route handlers were unnecessary overhead that could mask session lifecycle issues (PR #21)

### Security
- **Jinja2 upgraded to >=3.1.6** — fixes CVE-2024-56201 and CVE-2024-56326 (CVSS 8.1 HIGH sandbox bypass allowing arbitrary code execution via crafted templates) (PR #4)
- **cryptography upgraded to >=44.0.1** — fixes CVE-2024-12797 (CVSS 8.1 HIGH OpenSSL RSA-PSS authentication bypass when using mTLS or certificate verification) (PR #3)
- **python-jose replaced with PyJWT 2.x** — CVE-2024-33663 (algorithm confusion attack: ECDSA key could forge EdDSA tokens); python-jose is abandoned; PyJWT is actively maintained (PR #6)
- **passlib replaced with direct bcrypt>=4.0.0** — passlib 1.7.4 is abandoned and misreads bcrypt>=4.0.0 version strings, risking silent fallback to insecure hashing (PR #11)
- **CRM webhook now requires CRM_WEBHOOK_SECRET** — previously `verify_crm_signature()` returned `True` unconditionally when the secret was not configured, allowing unauthenticated injection of CRM events; now returns HTTP 503 if unconfigured (PR #5)
- **Host header injection in password reset fixed** — `_resolve_app_url()` previously read `X-Forwarded-Host` without trusted proxy validation; now uses `app.net.get_request_host()` which enforces `TRUSTED_PROXY_IPS` (PR #9)
- **Added X-Frame-Options, X-Content-Type-Options, HSTS, Referrer-Policy headers** — four standard security response headers were missing from all responses (PR #8)
- **Webhook allowlist default-deny when unconfigured** — `_host_matches_allowlist()` previously returned `True` (allow all) when `WEBHOOK_ALLOWED_HOSTS`/`WEBHOOK_ALLOWED_DOMAINS` were unset, enabling SSRF; now returns `False` (deny all) with a startup warning if active webhook rules exist (PR #10)
- **SSRF protection applied to service hook webhook handler** — `registry.py` WEBHOOK handler now calls `_validate_webhook_target()` before dispatching HTTP requests, blocking private IPs and loopback regardless of allowlist state (PR #13)
- **RLS `SET LOCAL` uses parameterized `set_config()`** — `app/rls.py` previously interpolated organization UUID via f-string into a `SET LOCAL` statement; replaced with `SELECT set_config(...)` to eliminate injection vector (defense-in-depth) (PR #16)
- **Materialized view refresh uses safe identifier** — `analysis_cube.py` f-string interpolation in `REFRESH MATERIALIZED VIEW` replaced with a safely-composed identifier (PR #12)
- **DATABASE_URL default credentials removed** — `app/config.py` no longer falls back to `postgres:postgres`; a missing `DATABASE_URL` now raises a Pydantic validation error at startup (PR #17)
- **DNS rebinding TOCTOU mitigated in webhook validation** — `_validate_webhook_target()` resolved the hostname at validation time but passed the original URL to httpx, allowing a malicious domain to switch its DNS from a public IP (validation pass) to an internal RFC-1918 address (actual request); fix performs a second socket resolution immediately before dispatch and re-validates the resolved IP (PR #19)
- **INTERNAL_SERVICE hook targets restricted to explicit allowlist** — `registry.py` INTERNAL_SERVICE handler used `importlib.import_module()` with only a `startswith('app.services.')` prefix check, letting any tenant with hook-creation permission invoke arbitrary callables with attacker-controlled kwargs; replaced with an explicit `ALLOWED_INTERNAL_HOOK_TARGETS` frozenset that rejects any unlisted target before import (PR #18)

### Fixed
- **Narrow exception handling in `secrets.py`** — bare `except Exception` replaced with `except SQLAlchemyError` so unexpected errors are not silently swallowed when reading the `openbao_allow_insecure` setting (PR #14)
- **Sanitized exception messages in import/export API** — internal file paths and schema details no longer leaked in HTTP 500 responses; `ValueError` remains user-visible via 400, unexpected errors return a generic message and log via `logger.exception()` (PR #15)

## [2026-02-26]

### Added
- **Service hooks registry** — web management UI for registering and managing service hooks; enables event-driven integrations across modules
- **Structured error pages** — 400 (Bad Request) and 403 (Forbidden) pages with proper templates and user-friendly messaging
- **Expense approval workflow** — weekly budget limits per approver, team expense visibility for managers, approve/reject/query actions
- **Self-service portal** — manager team expense views aggregated from direct reports
- **Payroll dashboard** — run stats, recent runs, and quick-action cards (generate slips, submit all, bank upload)
- **Employment type filter** — payroll runs can now target permanent staff vs contractors separately
- **AR dedup script** — one-shot cleanup script for Splynx/ERPNext duplicate AR transactions (merged 27 customers, voided 15 185 duplicate payments and 17 958 duplicate invoices, removed ₦1.13B GL inflation)

### Fixed
- AP/AR invoice forms now prefill supplier/customer context from query params
- Payroll: February joiners no longer excluded — filter changed from `start_date` to `end_date` so mid-month hires are included
- Payroll: salary advance loan deductions now wired to slip creation with automatic loan balance updates on approval
- Payroll: permanent staff `gross_pay=0` bug — `include_employer_contributions=True` correctly passed in both create and calculate paths
- Automation recurring form enhancements and edge-case fixes

## [2026-02-25]

### Added
- Odoo adaptation phase: finance module inventory valuation improvements, advanced reporting hooks, and webhook dispatch patterns

### Changed
- AP/AR subledger reconciliation reports now include more granular breakdown columns

## [2026-02-24]

### Added
- **Expense approver budget adjustments** — model, service, migration, and detail page for tracking per-approver budget caps
- **Employee filter engine** — contract-based filtering with composable filter criteria for HR list pages
- **FIFO allocation service** — AR payment-to-invoice matching using First-In-First-Out allocation
- **DotMac CRM sync** — extended sync service with new schemas, org-level endpoints, and contact/deal mapping
- **Banking reconciliation scripts** — Jan 2026 NGN bank reconciliation and Splynx transaction matching utilities

### Fixed
- Integration test suite: all 70/70 integration tests now passing
- CI: migration FK guard on empty DB; semgrep excluded from pre-commit job (moved to CI)
- CI: mypy type errors, bandit security findings, migration chain ordering, SQLite compatibility

### Changed
- Notification service now supports digest aggregation — batches related notifications before dispatch

## [2026-02-23]

### Fixed
- **Notification email spam** — tax overdue and bank reconciliation reminders now send one digest per org/recipient/day instead of one per entity (reduced from 97 + 10 individual emails to 2 digests daily)
- Added 90-day age cap to split actionable vs stale overdue periods in reminder logic

## [2026-02-21]

### Added
- **Public Sector module (IPSAS)** — standalone `/public-sector/` module with cyan-accented sidebar, dedicated base template (`base_public_sector.html`), and `require_public_sector_access` permission gate. Routes: dashboard, funds, appropriations, commitments, virements, reports. Services remain under `app/services/finance/ipsas/`; API at `/api/v1/ipsas`
- **Approve-with-corrections for expense claims** — approvers can now fix line-item amounts, categories, and descriptions inline without full rejection. Original values are snapshotted and displayed on the detail page for audit trail

### Changed
- Finance sidebar no longer includes IPSAS section (`is_ipsas` conditionals removed from `base_finance.html`)

## [2026-02-20]

### Fixed
- **WCAG 2.2 AA modal compliance** — Alpine.js `x-trap` focus-trap directive added to all 18 modals across 13 templates; 5 modals were missing `role="dialog"`, `aria-modal`, `aria-labelledby`, or escape-key handler — all corrected

## [2026-02-18]

### Added
- **Outbox relay** — handler registry + `relay_outbox_events` Celery task dispatching `ledger.posting.completed` events to `AccountBalanceService` for near-real-time GL balance updates (30-second polling interval)
- **PG observability** — `pg_stat_statements` extension setup, `pg_monitor` grants, and `/pg-observe` Claude skill for slow query / bloat / lock diagnostics
- **Semgrep rules** — custom anti-pattern rulesets for security (XSS, SQL injection), architecture (route/service layer violations), and SQLAlchemy 2.0 patterns
- **Claude skills** — `/pg-observe`, `/celery-status`, `/db-health`, `/deploy-check` for operational diagnostics
- **AP supplier invoice comments** — model, migration, and UI for internal notes on supplier invoices
- **GL balance check trigger** — database-level migration ensuring double-entry balance integrity
- **Audit indexes migration** — performance indexes on audit log tables for faster compliance queries
- **Rotating work pattern** — employee scheduling model, schema, generator, and migration for rotating shift patterns

### Fixed
- **P0 multi-tenancy** — missing `organization_id` filters on several queries; CSRF token missing from `fetch()` API calls in templates
- **psycopg3 compatibility** — fixed 3× `AmbiguousParameter` bug in raw SQL queries in audit integrity health checks
- Test suite realigned with domain exception hierarchy and SQLAlchemy 2.0 `select()` patterns

### Changed
- Type hints and return types added across 80+ service files for full mypy compliance
- Tax calculation and transaction service error handling hardened
- AR/AP web service improvements with proper `NotFoundError` propagation

## [2026-02-17 and earlier]

See git log for prior history: `git log --oneline`.
