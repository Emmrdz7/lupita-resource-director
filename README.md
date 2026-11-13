# Resource Director

Migration snapshot of the shared director and its Personal/Station CLI profiles. Source copies are preserved separately where they diverged.

In the LupItA Visual Studio solution, **Resource Director** starts `master_cli.py` with F5. The Master console binds tasks to the LupItA workspace and delegates them through Jev with `delegate --strategy single`; the programmatic director observes in SHADOW. Startup builds the local project index once without model calls; `/usage` reads cached data, while actual tasks refresh eligible quota data before selection. GitLab Duo is excluded. With the private Bridge configuration's `automatic_routing` enabled, Jev can select one bounded web consultation before local execution. The exact enrolled advisor and identity are checked before sending; uncertain deliveries are never resent automatically.

Master prints a scoped pool panel at startup, on `/usage`, and after tasks. The display is cache-only and marks missing/stale evidence; it does not trigger a provider refresh. Persistent bootstrap queues use `python master_cli.py --queue <json>`; `/queue` reports state and `/continue` consumes remaining `pending` work. Queue jobs run one time through fresh `delegate --strategy single` processes, stop on failure or uncertainty, and a zero exit is stored as `returned/not_verified` rather than proof of tests.

`/health` reports configuration and saved evidence without paid model calls. `/health live` additionally reads Obsidian and checks the installed browser transport without sending a web message. Historical Bridge receipts and current availability are separate. Master preserves partial attempt receipts, original request identities, Jev decisions, courier outcomes and provider-reported usage; this journal is not a trained replacement for Jev.

For Codex workers, private `launch.json` may explicitly enable `master_codex_network_access`. FULL approval alone does not enable network access. The worker keeps its workspace sandbox and inherited controls, and gets a task-specific temporary directory. Configuration is not proof of successful HTTPS access; check real worker evidence before rollout. Restart an idle Master to load source changes; startup does not execute the pending queue automatically.

No live config, provider state, browser profile, session, Obsidian vault, memory, or project-specific data is included. Current provider readiness is established by each private installation's account, mode and transport receipts. Retired Enterprise accounts remain excluded.

## Project CLI capability release 3.2.0

`templates/project-cli-kit` is now the canonical modular runtime for Personal,
Station, RPMINC function packaging and future empty-context CLIs. It includes
shared-pool routing, Bridge integration, Jev director with a programmatic
shadow, metadata-only layer telemetry (`logs`), sealed Obsidian attachment,
plan-first upgrades and rollback. Personal and Station replicas match this
runtime byte-for-byte; RPMINC links the canonical code without importing its
business source or context.

The downloadable local artifact is under
`releases/project-cli-capabilities-3.2.0`. Installing it into live external
controllers still requires reviewed exact roots, a stopped target session and
target-specific acceptance. No commit, remote push or merge request has been
performed by building this artifact.

Version 3.2 includes the real `/command` resource selector, explicit project-local worker and advisor-mode preferences, and native Bridge continuity. See [release notes](docs/RELEASE-3.2-NATIVE-CONTINUITY.md) and [selector commands](docs/RESOURCE-COMMAND-MENU.md). Changes to a running session take effect only through the installed controller's supported update path; publishing source is not a live acceptance result.
