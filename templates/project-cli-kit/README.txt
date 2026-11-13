Reusable project CLI factory and updater, version 3.6.0

This kit creates a new, private CLI from a sealed controller with the shared
owner resource pools, a project-local Jev AI director and bounded
Work-Memory. The factory path does not change TRR, existing projects or the
global release; the separate updater targets only an explicitly named CLI.

Version 3.4 starts new projects in the sealed guarded conversation console.
The main executor and delegated workers share persistent provider/workflow
holds. The launcher never falls back to an unguarded native AGY gateway.
Conversation, memory and provider credentials are not bundled in the kit.
Legacy native session files remain solely for existing identity/history
compatibility, not as the default entry point for a new project.

Version 3 uses one modular runtime for RPMINC, Personal, Station and new CLIs:
the shared resource pool, optional authenticated Bridge, Jev as resource
director, deterministic selection as SHADOW evidence, per-layer metadata logs,
and project-scoped Obsidian continuity. `/logs` reads the private CLI timeline.
No prompt, answer, path, account email, credential or vault content is logged.

Version 3.2 adds the executable /command selector and exact project-local
worker/Bridge-mode overrides. Jev still enforces identity, availability and
quota gates. The native Bridge adapter can offer ChatGPT chat, Pro and durable
research after actual mode verification; DeepSeek remains bounded chat advice.
Native profile continuity requires the original verified enrollment plus the
application's own marker and real new-session evidence. New projects start
unbound; this package contains neither existing profile bindings nor history.

Existing RPMINC, Personal or Station dry-run upgrade (no writes):
  python upgrade_existing.py --project personal --control-root C:\AI-Control --save-plan personal-v3-plan.json

Explicitly apply after reviewing the plan and stopping that exact CLI session:
  python upgrade_existing.py --apply-plan personal-v3-plan.json --session-stopped

The existing upgrade creates a new sealed release and changes only the runtime
binding plus `config/jev-director.json`. It preserves every context, memory,
Obsidian, Bridge, browser, credential, queue and usage file byte-for-byte.
Rollback is hash-gated and refuses to overwrite later edits.

Installed location: C:\AI-Control\project-cli-template

Plan first, without writes or provider/MCP calls:
  python C:\AI-Control\project-cli-template\provision_project.py --project-id my-project --name "My Project AI" --root D:\Projects\MY-PROJECT --save-plan "C:\Users\Owner\Downloads\my-project-plan.json"

Explicitly apply a reviewed plan:
  python C:\AI-Control\project-cli-template\provision_project.py --apply-plan <full-plan-path>

Rollback this transaction's unchanged files, preserving later user edits:
  python C:\AI-Control\project-cli-template\provision_project.py --rollback-plan <full-plan-path> --receipt <receipt-path>

Python API:
  make_plan(id, name, absolute_root, control_root=..., kit_dir=...)
  apply_plan(plan)
  rollback_plan(plan, receipt)

Each plan generates and retains one unique memory namespace, cli-ID-nonce.
Its length is bounded below the MCP 64-character slug limit. Apply proves the
namespace absent through the local MCP and seeds only neutral bookkeeping:
no business objective, facts, CV, transcript or other project context. If the
server initializes its public empty STATE before CAS, only the exact audited
blank STATE hash permits one CAS retry. Any maintained state/collision aborts.
No vault paths are opened or written directly. Rollback retains the new empty
namespace because MCP has no delete-project operation.

Apply is protected by one owner-level OS lock, a sealed plan and a journal.
Every destination is new; any existing hooks/rule/config file blocks rather
than overwriting it. Shared prerequisites changing requires a new plan.
The private wrapper checks every sealed source before dispatch. Root and local
memory paths must agree with the sealed descriptor, even if config is edited.

Generated locations:
  C_AI/projects/ID/project-descriptor.json
  C_AI/projects/ID/controller-binding.json
  C_AI/projects/ID/config/ (own project, permissions, verifier, browser, memory)
  C_AI/projects/ID/releases/RELEASE/ (sealed own source, hook, footer, launcher)
  C_AI/projects/ID/work-ID.ps1
  C_AI/projects/ID/Start-ID-AI.ps1
  PROJECT/.agents/hooks.json and PROJECT/.agents/rules/project-cli.md
  C_AI/memory/UNIQUE_NAMESPACE/ (blank local selective continuity)
  C_AI/project-cli-template/project-registry.json (only factory projects)

Shared account registry, policy, resource selection, quota balances and Jev
admission budgets remain references. A new project does not replenish any
owner credits/budget. Private Jev state/cache and its remote registration start
absent. All existing credentials/auth files, transcripts, URL, profile, local
facts, provider counters and runtime state are excluded from the kit.

The generated private statusline handles only its sealed project instance and
uses the existing shared formatter. Legacy multi-project dispatchers and their
installation paths are excluded from this context-free package. Private memory
meters validate the unique namespace receipt;
private Jev local counts query only the exact logical project in the shared
read-only ledger. Provider balance remains global and dated, never per-project.

Browser is UNBOUND and all browser commands are blocked initially. Web bridges
are UNASSIGNED and do not inherit any account/profile route. Assignment and
verification are a separate authorized operation; optional profile names are
not treated as proof of identity. This factory does not start any CLI. Invoke
Start-ID-AI.ps1 when ready; its first session is fresh and later resumes only
its own private verified conversation. Existing CLI sessions are untouched.

Known limitation preserved: Windows native sandbox availability must pass
before a build/critical worker or command verifier may consume model resources.
The exact bound npm runtime passed scoped startup and outside-write denial
on 2026-10-07 UTC. Every launch still runs its fresh bounded preflight. A rendered sandbox permission is not an execution proof.
Read-only text paths retain their ordinary account/quota/quality gates.
New activation, router advice, hook callbacks or exit zero are not independent
task completion. Define acceptance checks and verify the actual postcondition.

Validation uses isolated disposable fixtures and fake MCP transport. It spends
zero provider tokens and creates no real vault entries or browser sessions.
Root separately validates actual MCP initialization and installed integrations.

Director integration r3

New explicit human turns in the exact registered AGY session are handed to the
sealed private director through native tool injection, preserving AGY permissions.
A stable request ID, OS lease and unknown-effect handling prevent duplicate runs.
Meeting, short replies and the separately bound browser route stay fast. Activation
skips old/in-progress human turns; a prepared callback is not an executed task.

Managed substantive delegation may select an authorized ChatGPT/DeepSeek advisor
using task fit, dated identity, actual latency and a shared bounded attempt ledger.
The web service never receives an implicit repo scan or another project context.
An attached section-shaped plan can replace the extra local planner; the local
executor and independent acceptance checks still run. Web quota/model identity
are unknown unless the actual provider exposes them. The Codex courier consumes
its own usage; no saving is claimed from simply adding an advisor.

Fresh projects have Bridge disabled/UNASSIGNED and a neutral exact-ID client
template. Assign their own verified browser/member identity and register that
exclusive client in the sealed Bridge before enabling the private policy. No
authentication, personal email, profile, conversation, CV or business context is
imported. The owner scheduling budget is shared, never replenished by creation.

Acceptance is captured before execution. Declare configured functional verifier
IDs or an own .ai-control/acceptance JSON file with semantic criteria. Commands
cannot be inserted via a task/acceptance file. Changed verifier/policy/oracle or
wrong output fails; syntax/existence alone never becomes VERIFIED. Missing a
semantic criterion remains RESPONSE_READY or NEEDS_REVIEW.

Each managed result retains result.json and task-metrics.json: human request,
packet, selected account/model/pool, real worker/courier tokens when reported,
phase timings, actual managed request wall time, evidence hashes and check results.
No web-token counter, dollar price or quality benchmark is invented.

Local /command (3.3.2)

The PreInvocation host opens the scrollable local resource tree directly and
terminates before inference. Slash discovery remains a skill registration,
but no model, Jev decision, injected tool call or agent permission is needed.
The typed input can remain a local transcript event in Antigravity. It is not
submitted for inference. The first native human request must match exactly;
own-session checks and an at-most-once journal prevent cross-project handling
or replay. Ordinary turns forward to the sealed original continuity hook.
Auto/Apply change only this project's override; Cancel changes nothing.
Existing projects can install only this companion using install_local_commands,
without swapping runtime releases, restarting sessions or interrupting jobs.

Version 3.6 retains the isolated AGY conversation transport and adds hash-bound admission for accepted Claude/GPT models, including per-model retirement deadlines. Installing code does not enable a provider: each AGY route requires locally verified adapter/runtime acceptance and a fresh actual-model catalog. GPT-OSS candidates must expire no later than the local 2026-11-18T00:00:00Z cutoff. Third-party canary acceptance and deployment remain separate stages; this package alone proves neither. No native AGY gateway fallback is allowed.
