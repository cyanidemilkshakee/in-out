# Release evidence — 30 November 2026

> Local workspace review only. The starting revision was `586a6a440deeabd0ed17e59fc73366d5c10c36a9` on branch `phase3`; the workspace includes uncommitted remediation edits. These results are not attached to an immutable commit or hosted CI run.

## Dependency installation and audit

| Check | Result | Evidence |
| --- | --- | --- |
| `npm ci` | Pass | Installed 55 packages; npm reported 0 vulnerabilities across 56 audited packages. |

## Type checking

| Check | Result | Evidence |
| --- | --- | --- |
| `npm run typecheck` | Pass | TypeScript completed with exit code 0. |

## Automated tests

| Check | Result | Evidence |
| --- | --- | --- |
| `npm test` | Pass | The first sandboxed run could not start Git Bash for two runtime-healthcheck cases (`NtCreateDirectoryObject(...): 0xC0000022`). Rerunning the same command outside the sandbox completed with exit code 0; all frontend and auth test files passed with no skips. |

## Production build

| Check | Result | Evidence |
| --- | --- | --- |
| `npm run build` | Pass with warning | Next.js 15.5.29 compiled and generated all pages. The build reports `jose` uses `CompressionStream`/`DecompressionStream` in a module reached by the Edge Runtime. The warning did not fail the build; retain it for review against the deployed runtime. |

## Container, integration, and deployment checks

Docker Engine became available for isolated local fixture runs. The following checks passed against the updated Python 3.13 Alpine runtime and synthetic data:

- Backend container suite: **705 passed; 3 skipped** because those cases require the separate Temporal fixture. Runtime: 1066.933 seconds.
- Infrastructure authorization and Redis ACL suite: **15/15 passed**, including the auth-revocation key scope.
- Live network boundary: positive controls reached all six protected interfaces; the web-only probe could neither resolve nor connect to any of them; the second positive control passed.
- Keycloak identity suite: **21/21 passed**.
- Kong gateway suite: **27/27 passed**.
- Temporal fixture: workflow reached a durable signal wait, survived a server restart, replayed, accepted the signal, and completed two persisted activities. Schema guards, fresh schema setup, interrupted-migration recovery, verify-only, and UI 2.56.1/server 1.32.2 compatibility passed. The maintenance image rebuilds `temporal-sql-tool` from pinned Temporal source commit `6d085822273f4336796e6959c73ab1d14a23eb77` with `golang.org/x/net` 0.62.0.
- The backend and Temporal maintenance images each had **0 High/Critical Trivy findings** under Trivy 0.69.3. Earlier same-day scans of the PostgreSQL, Redis, Kong, and standalone frontend images also had 0 High/Critical findings.

The custom Keycloak runtime scan completed with **five High findings** in the pinned `quay.io/keycloak/keycloak:26.8.2-3` runtime (digest `sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3`):

| Component | Finding | Current evidence and disposition |
| --- | --- | --- |
| `java-21-openjdk-headless` 21.0.13.1.2-1.2.el9 | CVE-2026-91403 | Red Hat says the RHEL OpenJDK packages use the system `ca-certificates` bundle, and an updated bundle addresses the eMudhra trust issue. This image has not been rebuilt with and verified against that updated trust bundle. See [Red Hat's CVE statement](https://access.redhat.com/security/cve/cve-2026-91403) and [security bulletin](https://access.redhat.com/security/vulnerabilities/RHSB-2026-012). |
| `sqlite-libs` 3.34.1-11.el9_8 | CVE-2026-119373, CVE-2026-119379, CVE-2026-119586 | The package is present in the image; Trivy reported no fixed RHEL 9 package version. Red Hat describes the FTS5 and session-extension preconditions for the first two issues ([CVE-2026-119373](https://access.redhat.com/security/cve/cve-2026-119373), [CVE-2026-119379](https://access.redhat.com/security/cve/cve-2026-119379)). The image has no `sqlite3` command, so the `.recover` CLI path for CVE-2026-119586 is not present, but the package finding remains unresolved. |
| `com.google.guava:guava` 33.6.0-jre | CVE-2026-102554 | Trivy reports 33.7.2 as the fixed version. Keycloak's pinned distribution still supplies 33.6.0-jre; replacing a vendor library without a Keycloak-supported image and full compatibility validation is not considered a completed fix. |

These findings are **not suppressed or accepted**. The local release gate remains closed until a supported image/package update clears them, or the release owner records a specific, time-bounded exception and compensating controls. The historical 12 November scan in [the earlier release evidence](release-evidence-2026-11-12.md) covered older images and is not current evidence. The official Keycloak releases page showed 26.8.2 as the latest listed release when checked on 30 November 2026: [Keycloak releases](https://github.com/keycloak/keycloak/releases).

The actual public DNS/TLS host, signed-in browser acceptance, second-engineer fresh-clone onboarding, and full off-host restore rehearsal were not available in this local review.

## Release decision

**Hold for shared production.** Local code, integration, network-boundary, and most runtime scan checks pass, but five High Keycloak image findings remain and there is no hosted CI result for an immutable post-fix commit. The real HTTPS host, signed-in browser acceptance, second-engineer onboarding, and full off-host restore verification remain release gates. Offline terminal records are still plaintext in the browser profile; account profile/MFA/passkey and related controls remain previews. See the [current handoff guide](handoff.md) for the release gate.
