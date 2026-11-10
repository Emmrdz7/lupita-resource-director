# Native browser Bridges: deployment and maintenance

The Bridge can use an explicitly enrolled Chrome DevTools MCP session instead of a model-driven browser courier. Local execution stays with the selected CLI worker. Jev selects optional bounded advice; the programmatic director remains shadow-only.

## Modules

| Module | Responsibility |
| --- | --- |
| `src/bridges/web_chat/devtools_transport.py` | Official MCP subprocess, allowed tools, authorized pages, correlated protocol receipts. |
| `devtools_service.py` | Serialized local connection shared by independent CLI processes; current-user protected authorization. |
| `devtools_launcher.py` | Reuse the live connection; report a concrete enrollment blocker on unsafe restart. |
| `devtools_browser.py` | Visible account, composer, mode, sent message and completed-answer checks. |
| `devtools_worker.py` | Durable prepare/commit/collect state and per-advisor exclusion. |
| `devtools_receipts.py` | Independent validation of native evidence and transport health. |
| `templates/project-cli-kit/src/work_control/bridge_director.py` | Jev advisory catalog and task integration. |
| `templates/project-cli-kit/src/work_control/bridge_research.py` | Project-scoped dossiers, durable research jobs, delivery and archive. |
| `templates/project-cli-kit/statusline/usage_status.py` | Actual per-project counters and separate native transport status. |
| `scripts/configure_project_bridges.py` | Generate per-project configurations without importing another project's context. |
| `scripts/deploy_shared_bridge.py` | Backed-up, verified shared-code publication. |
| `scripts/repair_project_integrations.py` | New sealed private CLI release, preserved context and rollback records. |

## Routing and evidence

- ChatGPT Personal: nonurgent research, architecture, planning, comparison and synthesis. A Pro subscription is not evidence that Pro mode or Deep Research was selected.
- DeepSeek: independent technical reasoning, algorithms, mathematics and debugging hypotheses. DeepThink is verified from the observed control.
- Meetings, trivial requests and urgent browser operations keep the fast path. Advisors do not execute local commands or replace independent verification.
- Enterprise accounts and GitLab remain retired. Unknown usage remains unknown; there is no invented web allowance, token-saving figure or successful-delivery counter.
- Native text advice currently supports `chat`. In the observed ChatGPT interface it runs in **Work**, explicitly recorded as such. Do not describe it as the Chat experience, Pro mode or Deep Research.

The native route does not fake a CUA transcript, turn identity or extension permission. The historical CUA denial and uncertain jobs remain preserved. Each new request has its own UUID; commit records intent before the send, and collection observes the same request without sending it again.

## Browser isolation and restart

Chrome auto-connect can list pages from multiple profiles. Therefore account origin or an old numeric page ID is insufficient. Enrollment binds the dedicated advisor tabs to an independently observed personal profile. Only those tabs can be controlled; the client rejects arbitrary navigation, JavaScript, network inspection and credential access. The sole permitted JavaScript reads the visible DeepThink toggle state.

Smurfit's **work browser** is the separate Rivka profile. This binding is not permission to use Rivka as the personal advisor or to share another CLI's context.

Keep the two advisor tabs and the local service open. After a complete browser/service restart, fresh profile enrollment may be required because page IDs and the service session change. The launcher must report this rather than select a similarly named account or silently renew old evidence. Metadata heartbeats prove process availability only; every query still verifies the visible account.

## Publication and rollback

1. Complete focused transport, worker, receipt and project integration tests.
2. Rebuild `templates/project-cli-kit/kit-manifest.json` and the context-free CLI artifact.
3. Run the offline module CI gate; keep its test/build receipt.
4. Back up and publish the shared Bridge code before enabling native client configurations.
5. Apply the exact approved enrollment to each sealed project's client configuration; preserve its own root and memory namespace.
6. Stop only a verified idle target session, publish its sealed release, then resume the same saved conversation. Preserve historical releases and context.
7. Check installed hashes, actual health and local counters. A synthetic acceptance receipt is separate from production job counters.

Roll back using the deployment backup and the previous sealed controller binding. Do not remove runtime databases, uncertain requests, provider records, Obsidian namespaces or project files. Raw account snapshots and protocol evidence stay in the private local evidence directory, outside Git.

## Observed acceptance and installation

On 9 November 2026 local time, ChatGPT Personal returned the synthetic idempotency answer and DeepSeek returned the distinct checksum answer with DeepThink checked. Both deliveries passed the native receipt validator and were archived under the owning project's research directory. DeepSeek collection sent no additional message. Earlier blocked and uncertain tests remain preserved and excluded from replay; none was relabeled successful.

The full offline gate ran 640 tests successfully with one platform-dependent skip and built the Python wheel. The CLI kit archive was regenerated. Shared Bridge 1.5.0-native-devtools and new sealed releases were installed for RPMINC, PERSONAL, Station, TCNA and Smurfit. Each installed release passed all 63 file hashes, its own namespace/configuration checks, both-advisor Jev catalog verification and footer rendering with the real project input. Smurfit and TCNA resumed their original conversation IDs; the other three were already stopped and now launch the new release.

Acceptance records are separate from production job counts. The footer does not manufacture extra consultations to represent these tests. No live Jev decision or business task was generated solely to inflate utilization.

The existing authenticated service remains running; automatic review rejected replacing that live service. CLI clients use the installed modules against that verified connection. A current-user logon readiness task was installed and its metadata-only check passed. A complete service/browser restart still requires fresh profile enrollment; no unattended restart or Pro/Deep Research acceptance is claimed.

Private evidence directory on the deployment machine: `C:\LupItA-Backups\20261109-bridge-devtools`. Key evidence: `live-native-validation.json`, `installed-verification.json`, `shared-deployment.json`, `shared-final-seal.json`, `clients-applied.json`, `cli-deployment/`, and `conversation-backups/`. Repository-local offline evidence is `.artifacts/build-receipt.json` and `.artifacts/tests.log`. Private browser evidence must not be committed.
