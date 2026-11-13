# Prevention release and continuity preservation

This procedure upgrades console code and its sealed controller without restoring an old conversation over new messages. It does not start sessions, contact model providers, replay queued work, or consult Azure. Stage releases while work continues; activate only after the exact console and legacy launcher have released their locks.

## Scope and snapshot

`scripts/snapshot_prevention_state.py` selects each project's descriptor, binding, launcher, non-secret configuration, recovery transcript and input history, thread identity, request evidence, local memory and its own Obsidian namespace. A preserved AGY conversation database is included when its recorded conversation ID identifies an existing local database. For Codex it selects only the exact thread rollout from sessions/archived_sessions, validating the recorded project/root, account binding and rollout session metadata. Global Codex state, browser profiles, account stores, credential files and lock files are excluded. Optional `--extra-context LABEL=PATH` inputs cover explicit Master continuity directories; they are not executable instructions.

```powershell
python -B scripts/snapshot_prevention_state.py --control C:/AI-Control --project rpminc --project tcna --project personal --project station --project smurfit --destination C:/LupItA-Backups/UNIQUE-prevention-snapshot
```

The destination must be new and outside the live control/source tree. The manifest records source paths, source physical hashes, copied-file hashes, sizes and the copy method. SQLite uses a read-only source connection and the online backup API, including committed WAL data, followed by `quick_check`. Sidecar files are not copied as independent databases. Each database is consistent; the procedure does not claim an atomic transaction across unrelated databases. A file that changes during copying causes an incomplete snapshot rather than a false success.

There is deliberately no general context-restore command. Recovery of context requires a separate, reviewed reconciliation; routine rollback never restores old histories or memory.

## Controller and blank template

The controller is deployed separately through `templates/project-cli-kit/upgrade_existing.py`, which creates a sealed private release and swaps its binding. Do not overwrite a running release in place. Synchronize changed shared modules and their dependencies into `templates/project-cli-kit/src/work_control`, then mirror that template into `profiles/personal/work_control` and `profiles/station/work_control`. Keep the template's project-scoped `config.py`; it is intentionally different from the engineering root's configuration module.

After all console edits are complete, run `scripts/sync_console_template.py`, then `templates/project-cli-kit/build_kit_manifest.py` and `scripts/build_project_cli_release.py`. Version 3.6.0 aligns the wheel, kit, builder, verifier and CI artifact paths and retains the isolated AGY conversation adapter in the required host payload. The transport is unchanged from 3.5; controller admission now also supports separately accepted Claude/GPT models and hash-bound per-model retirement deadlines. `scripts/verify_project_cli_target.py` verifies targets and profile-byte agreement. The project kit contains code only, no context, credentials or runtime databases. Its launcher enters the guarded conversation frontend; it does not launch a native AGY gateway. Use the sealed controller upgrade plan and stopped-session checks before activating a new console host. Any controller change invalidates a previously prepared console activation plan.

## Tested console host

`scripts/deploy_prevention_release.py` exposes these operations:

| Operation | Effect |
|---|---|
| `build_host(repo, control, test_receipt)` | Requires a passed `module_ci.py` receipt, matching current source digest and test-log hash. Writes an immutable host under `control/project-console/<digest>`. |
| `prepare_activation(control, project, host, snapshot, evidence)` | Verifies host, sealed controller and complete snapshot; returns a sealed, non-executed plan. |
| `apply_activation(plan)` | Acquires console and legacy launcher locks, rechecks plan inputs, preserves existing console settings, and changes the stable launcher as the final commit point. |
| `rollback_activation(plan, receipt)` | Restores only that activation's launcher and console settings, provided no newer changes exist. Preserves history, memory, request records and installed hosts. |
| `activate_release(upgrade_plan, host, snapshot, evidence)` | Holds one idle lock continuously across the sealed controller upgrade and console activation; rolls back both code/config pointers on failure. |
| `rollback_release(evidence)` | Reverts the combined deployment under one lock; does not restore snapshots or overwrite newer conversation content. |
| `verify_agy_reentry(repo, control, host)` | Read-only check of accepted binary/adapter hashes, required acceptance evidence, exact staged adapter and fresh cached model catalog. Does not enable profiles, refresh providers or clear holds. |

Required host files include the guarded tool gateway, command process containment and bounded worker gateway. The local supervisor is included when present in the tested source. All included modules receive individual hash checks in the launcher. The host manifest contains no context payloads. Console settings select the conversation backend while retaining other existing fields.

```powershell
python -B scripts/module_ci.py
python -B scripts/deploy_prevention_release.py --control C:/AI-Control --test-receipt .artifacts/build-receipt.json
# Use the returned host path to prepare, inspect and then apply one project:
python -B scripts/deploy_prevention_release.py --control C:/AI-Control --project tcna --host C:/AI-Control/project-console/HOST_ID --snapshot C:/LupItA-Backups/UNIQUE-prevention-snapshot --evidence C:/LupItA-Backups/UNIQUE-tcna-activation --save-plan C:/LupItA-Backups/tcna-activation-plan.json
python -B scripts/deploy_prevention_release.py --apply-plan C:/LupItA-Backups/tcna-activation-plan.json
```

The evidence directory must not exist before applying. The result explicitly states that activation is not an execution receipt: an installed version is not proof that a model or provider worked. Deployment refuses active locks instead of terminating processes. A stale plan, edited host, modified controller or damaged snapshot fails before activation. Failure after writing console settings restores the previous launcher/configuration while leaving runtime evidence untouched.

For an existing project that needs both controller and host changes, use `--upgrade-plan <sealed-upgrade-plan.json> --host <host> --snapshot <snapshot> --evidence <new-external-directory>` instead of two independent activation commands. This prevents a new CLI from starting between the controller and host changes. Optional repeated `--supplemental-snapshot <directory>` verifies and records complementary native-thread snapshots alongside the deployment evidence. It does not change the first snapshot's manifest. `--rollback-release <that-evidence-directory>` rolls back this combined transaction. The internal locked helpers require an active matching idle lease; there is no public flag to bypass the lock.

## Rollback and acceptance

```powershell
python -B scripts/deploy_prevention_release.py --rollback-plan C:/LupItA-Backups/tcna-activation-plan.json --receipt C:/LupItA-Backups/UNIQUE-tcna-activation/activation.json
```

`tests/test_prevention_release.py` covers committed WAL preservation, project memory isolation, auth-store exclusions, snapshot integrity, active console/legacy locks, partial-activation failure, stale plans, executable-content reconstruction, changed host rejection, test-receipt freshness and preservation of messages added after activation during rollback. These tests use temporary local fixtures and no provider or business connections.

AGY was excluded in the 3.4 prevention deployment. In 3.5, installing the adapter is distinct from enabling its resource pool. Reentry requires `config/agy-controlled.json` to reference the verified runtime, adapter and acceptance receipt; all required checks must pass. The staged `agy_conversation.py` must match the accepted hash. `verify_agy_reentry` uses only the existing catalog cache and rejects a stale cache or a certified model missing from that catalog. It never substitutes models, starts a provider process or changes a suspension. The runtime independently checks the same gate for each AGY route.

Provider reentry is a separate acceptance stage and must not replay a request from a snapshot or infer permission from historical transcript content. Each provider keeps its own conversation identity, while project-local reference context and the existing Codex thread remain preserved. Programmatic ranking remains shadow; it does not receive authority merely because another provider becomes available.

The 3.6 third-party expansion does not turn historical Gemini evidence into Claude/GPT acceptance. The official 1.5.1 changelog supersedes the older ACP guide restriction, but each admitted model still needs the required local acceptance evidence and catalogue checks. GPT-OSS uses a conservative local cutoff of 2026-11-18T00:00:00Z, bound identically in the certificate and acceptance proof. Expired or unaccepted models are excluded without changing Jev authority, provider holds, context, or the unchanged ACP transport. See RELEASE-3.6-AGY-THIRD-PARTY.md for preparation status and acceptance limits.
