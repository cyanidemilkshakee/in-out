# Engineer handoff — 30 November 2026

## Snapshot and decision

The readiness review began on branch `phase3` at commit `586a6a440deeabd0ed17e59fc73366d5c10c36a9`, matching `origin/phase3`, with a clean working tree. This review has since made local remediation edits; they are not committed yet. The current local checks are recorded in [release evidence dated 30 November](release-evidence-2026-11-30.md); the 12 November report is historical.

**Deployment decision: hold for shared production.** A weak bootstrap password in the fresh-install template has been removed, shared deployment now rejects short bootstrap passwords, and local application, integration, network-boundary, and most runtime scan checks pass. The Keycloak image scan completed and found five High findings. Hosted CI on an immutable commit, the real DNS/TLS host, signed-in browser acceptance, another engineer's fresh-clone onboarding, and complete restore proof also remain outstanding. Do not present those items as passed.

The code may be handed over for review or a controlled demo with the limitations below disclosed. It is not approved for shared production use.

## Fresh local installation

Prerequisites: Docker Compose 2.24+, Node.js 22.12+ with npm, and sufficient disk/memory for the container images. From a fresh clone:

```text
npm run setup:prepare
docker compose up --build -d --wait
npm run keycloak:prepare
```

`setup:prepare` creates `.env` only when missing and fills blank generated secrets, including a random Keycloak bootstrap administrator password. Review `.env` before starting services. For an existing database or realm, preserve its matching `.env`; do not regenerate persisted credentials. The earlier template included a weak sample password. If any existing realm was initialized with it, treat it as exposed: rotate the password in Keycloak first, then update `.env`. Shared deployment refuses a bootstrap password shorter than 32 characters.

A human must create the first `inout` realm user and assign `master-admin`. To prepare scanning, assign an operator an active checkpoint in an authorized zone, sign in as that operator, and verify `/terminal` displays the assigned checkpoint. Zoho SSO requires the organization's provider credentials and matching redirect URI.

## Readiness evidence and remaining gates

| Area | Current repository evidence | Required before shared production |
| --- | --- | --- |
| Fresh-install credential | `.env.example` leaves the bootstrap password blank; setup generates it. Shared deployment enforces a 32-character minimum. | Run fresh-clone setup and confirm the generated credential is unique, stored securely, and accepted by Keycloak. |
| Code and CI | Current review started at clean commit `586a6a4`; remediation edits are currently uncommitted. [.github/workflows/verify.yml](../.github/workflows/verify.yml) runs on pull requests and pushes to `main`. | Commit the reviewed fixes and retain a successful hosted workflow result for that exact commit. |
| Frontend checks | On 30 November, `npm ci`, TypeScript checking, the Next.js production build, and `npm test` passed locally. The first sandboxed test run could not start Git Bash; the same suite passed when rerun outside the sandbox. See [current local evidence](release-evidence-2026-11-30.md). | Run the workflow on the committed candidate in hosted Linux CI and resolve any product failures it reports. |
| Security scan | Trivy 0.69.3 reported 0 High/Critical findings for the rebuilt backend and Temporal maintenance images; same-day scans of PostgreSQL, Redis, Kong, and the standalone frontend also reported 0. The custom Keycloak runtime scan completed with five High findings: three in Red Hat `sqlite-libs` 3.34.1-11.el9_8, one OpenJDK/eMudhra trust-store finding, and one Guava 33.6.0-jre finding. The Keycloak image is still pinned to 26.8.2-3. The Temporal SQL-tool dependency finding was fixed by rebuilding the version-matched tool with `golang.org/x/net` 0.62.0. See [current release evidence](release-evidence-2026-11-30.md). | Update to vendor-supported images/packages that address all findings, then scan every pinned vendor image in hosted CI on the committed candidate. If a vendor fix is unavailable, the release owner must document a specific, time-bounded exception with compensating controls before accepting the risk. |
| Container and integration checks | Backend: 705 passed, 3 Temporal-fixture-dependent skips. Infrastructure: 15/15; Keycloak: 21/21; Kong: 27/27; live network boundary passed. Temporal workflow restart/replay, schema guard, resume, verify-only, and UI compatibility checks passed locally. | Run the full workflow on the committed candidate in hosted Linux CI and retain the successful result. |
| Shared HTTPS host | [Shared deployment guide](shared-deployment.md) documents Caddy, DNS, certificate, callback, and network configuration. The actual Nivetti host has not been tested in this review. | Supply the agreed public DNS names, deploy to that host, and verify TLS login, refresh, logout, temporary-password setup, operator scan, administrator approval, and restart persistence. |
| Browser and onboarding acceptance | Historical API/database coverage is recorded in [12 November evidence](release-evidence-2026-11-12.md); there is no browser acceptance record for the post-fix candidate. | Have an operator and administrator complete the synthetic acceptance matrix in a browser, retain movement/request references, and record a separate fresh-clone onboarding by another engineer. |
| Backup and restore | [Recovery runbook](backup-restore.md) is documented. The previous rehearsal did not prove app login, named business-record continuity, or encrypted off-host retrieval. | Complete an isolated restore from the intended off-host backup and verify login plus named synthetic movement, permission, presence, and pending-workflow state. |
| User-management authority | API operations use a server-only Keycloak service account after application authorization; the repair script provisions its roles. | Verify the exact service account configuration, role scope, and gateway boundary on the release candidate. |
| Offline terminal data | Queued scans and cached terminal details remain plaintext in the browser profile; the [security remediation plan](security-remediation-plan.md) records the unresolved encryption design. | Complete the encryption acceptance criteria or record explicit owner-approved risk acceptance and compensating controls before using sensitive shared terminal profiles. |
| Product scope | Account profile, email verification, locale, MFA enrollment, passkeys, recovery codes, credential management, and identity-provider linking remain previews. Password changes are implemented. | Tell the receiver which preview controls are outside the delivered scope; do not demonstrate them as completed features. |

## Operations

Inspect services with `docker compose ps -a` and `docker compose logs --tail=200`. Start/update with `docker compose up --build -d --wait`; stop without deleting data with `docker compose stop`. Do not use `down -v` on an operational project. Use the [coordinated backup and restore runbook](backup-restore.md) for recovery work and retain the exact source/image/configuration revision with the evidence.

## Release gate

Release only after the post-fix commit has a successful hosted CI run and current image scan, the shared HTTPS and browser acceptance checks pass, another engineer completes fresh onboarding, and the isolated restore checks prove the required state continuity. The release owner must name receiving owners and record explicit acceptance for any remaining security findings or deferred design risks.
