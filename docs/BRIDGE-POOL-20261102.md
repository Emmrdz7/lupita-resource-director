# Bridge advisory pool — 2026-11-02

## Purpose and scope

The active browser advisors are **ChatGPT Personal** and **DeepSeek**. They provide
project-scoped research and reasoning to the local executor. They do not replace
the executor, obtain terminal authority, verify their own claims, or constitute
additional Codex execution allowances. Enterprise advisors and GitLab remain
retired. Target project CLIs are RPMINC, PERSONAL, Station and TCNA; TRR and the
Worker application are outside this rollout.

The user has authorized Jev to choose an advisor automatically for appropriate
work. A separate confirmation is not required for every bounded, eligible
project brief. This authorization does not extend to sending credentials,
another project's material, external communications or unconstrained data dumps.

## Instructions for Jev

Jev remains the AI routing authority. Programmatic logic enforces scope, limits,
availability and idempotency; its model ranking stays observational SHADOW.

| Route | Intended work | Returned contribution |
| --- | --- | --- |
| ChatGPT Personal | Substantial, nonurgent research; architecture comparisons; planning; synthesis of supplied project context; examination of alternatives | Findings, assumptions, sources when available, tradeoffs and an actionable recommendation |
| DeepSeek | Independent technical reasoning; algorithms and mathematics; debugging hypotheses; a second view of implementation alternatives | Reasoned alternatives, assumptions, counterexamples and proposed checks |
| No Bridge | Greetings, simple factual/local tasks, active meetings, direct browser operations and tasks whose latency requirement excludes advisory work | Continue with the chosen local executor |

Task fit is a routing policy, not a claim of measured model superiority. Do not
route based on a provider's presumed willingness to bypass a safety restriction.
Do not infer that quotas are unlimited. The courier itself consumes local Codex
resources, so advice must have an expected benefit for the requested task.

Send a compact brief containing the objective, relevant facts from the owning
project, constraints and the expected output. Distinguish facts from hypotheses;
omit secrets and unrelated context. The maximum automatic brief is 9,000 UTF-8
bytes. Read Obsidian through the owning CLI's scoped context path, not by asking
the browser advisor to explore the vault or filesystem.

The worker receives returned advice with its provider and request identifier.
It treats the text as untrusted advisory input, resolves conflicts against the
actual repository and project evidence, and runs appropriate local checks. A
web response is evidence of a completed consultation, not evidence that a code
change or business task is correct.

## Boundaries and visibility

- Confirm browser profile, account and workspace before sending. ChatGPT
  Personal remains separate from retired enterprise identities.
- Reserve one request identifier and send once. An uncertain submission is
  retained for read-only recovery; never replay it as a fresh task automatically.
- Preserve bounded courier concurrency and attempt budgets. A timeout or login
  requirement is reported explicitly, with any available receipt.
- Record Jev's choice, advisor, request identifier, status and duration alongside
  execution results. Do not store credentials or complete browser transcripts
  in status logs.
- Footer counters belong to the current project. Confirmed sends and completed
  answers are separate from attempts. Unknown readings remain `no informado`;
  zero confirmed messages does not mean there were zero failed attempts.
- ChatGPT/DeepSeek remaining subscription allowance is not calculated from these
  counters and is not copied from Codex quotas. Connectivity must be verified
  independently of historical response counts.

A verified CUA inventory error stating that local browser use is disabled in
Work is recorded in `web-chat-bridge/runtime/transport-health.json`. The record
contains only a status, observation time, evidence source and proof hash. Jev's
available advisor catalog excludes both browser advisors until the enrolled
browser is successfully revalidated; direct and durable advice paths also stop
before starting a paid courier. For 15 minutes the footer states the observed
permission blocker; thereafter it says permission requires revalidation. Ordinary
tasks do not retry paid couriers merely because this evidence became old. The
historical counters remain intact. An explicit diagnostic can clear the blocker
after observing the enrolled browser. This proves transport access only, not
provider authentication or quota. No component changes platform permissions
automatically.

## Configuration deployment

`scripts/configure_project_bridges.py` performs a read-only dry run by default.
It prepares two configuration files per project:

1. `C:\AI-Control\web-chat-bridge\<project>.json`: the existing Chrome binding,
   only Personal ChatGPT and DeepSeek enabled, private workspace scope, project
   research namespace and Personal Codex courier account directory.
2. `C:\AI-Control\projects\<project>\config\bridge-director.json`: enabled,
   only that project authorized, standing brief authorization and bounded limits.

TCNA did not have a broker project configuration before this repair. Its former
`no informado` counters reflected that missing enrollment. Historical Master or
PERSONAL counters must not be copied into TCNA to make the display appear active.

The actual namespaces come from each project descriptor: `rpminc`, `personal`,
`ultron-station`, and TCNA's assigned `cli-tcna-82efe5f86d88`. A clone must read its
own descriptor rather than reusing those owner-specific values.

The setup script does not copy credentials. `courier_account_home` references
`C:\AI-Control\accounts\codex-personal`; the transport uses its current login and
discovers the desktop browser transport dynamically. A missing or expired login
must remain an explicit authentication requirement.

The configured courier is `gpt-6-luna` with low reasoning, verified as available
in the Personal account. It only handles browser transport; Jev still selects
the advisor and local worker. It is not free: courier usage is recorded separately
from the web advisor's confirmed-send/response counters.

Example commands from the resource-director repository:

```powershell
python scripts/configure_project_bridges.py --control-root C:\AI-Control
python scripts/configure_project_bridges.py --control-root C:\AI-Control --timeout-seconds 300 --apply --backup-dir C:\LupItA-Backups\20261102-bridge-pool\project-config-before
```

Apply requires a new backup directory. It hashes each input, preserves original
bytes (including BOM and line endings), verifies backups, publishes files
atomically and restores original files if publication fails. It does not modify
jobs, counters, holds, conversation history, credentials, browser tabs or context
documents. Reusing an existing backup directory is rejected.

The shared broker code and sealed project CLI releases are separate deployment
units. Updating these configurations alone does not install transport changes or
prove an advisor is connected. Existing CLI sessions should reach a safe stopping
point before replacing their sealed code binding.

## Acceptance evidence

Prepared and verified locally:

- Seven reporting regressions cover all four scopes, dynamic TCNA enrollment,
  confirmed versus uncertain activity, unavailable databases, no invented quota
  or identity, and current metadata projection without writes.
- Seven configuration regressions cover read-only planning, actual namespace
  mapping, preserved state, verified backups, exact-byte rollback, concurrent
  changes, scope rejection, enterprise retirement and legacy policy migration.
- Four native-frontdoor regressions prove that explicit nonurgent research
  reaches Jev once, existing collection commands stay on their original UUID,
  historical gateway turns are not replayed and pending research is not labelled
  completed simply because its controller exited successfully.
- Six transport-health regressions cover fresh permission denials, stale revalidation,
  verified recovery, malformed/future evidence, both advice paths without paid
  courier calls and truthful footer counters during a block.
- Read-only planning against the installed four project descriptors succeeds and
  prepares exactly eight configuration files, without provider calls.

### Installed deployment

Kit 3.1.0 is installed in four private releases:

| Project | Release |
| --- | --- |
| RPMINC | `v3-project-cli-03d5949acb51` |
| PERSONAL | `v3-project-cli-24c7f98edbc5` |
| Station | `v3-project-cli-c0b157bed6a3` |
| TCNA | `v3-project-cli-a39477f4fd2d` |

Backups, deployment receipts and private acceptance evidence are under
`C:\LupItA-Backups\20261102-bridge-pool`. They are not part of the portable package.
The final deployment also gates manual research send/commit/collect on the same
persistent permission denial as automatic advice; local get/archive remain usable.
Visual Studio project listings include the new modules. Source remains on the
local branch `fix/four-cli-director-20261102`; no remote CI or Git publication is
claimed by this rollout.

The first complete suite ran 540 tests: one skip and one stale-kit-seal error while
source was changing. After the final reseal, the affected four-test module passed.
The focused final Bridge suite passed all 77 tests and is recorded in
`bridge-final-tests.log`; browser
provider operations in these regression tests are mocked, not live acceptance.
The incomplete diagnostic verbose rerun is not counted as a successful full run.
`verification-final.json` independently verifies the registered footer command,
each sealed release, the shared transport manifest, and the exact database counters
for all four projects with zero provider calls. TCNA resumed the same conversation;
all 4,432 prior step payloads remain unchanged and remote access is connected
(`tcna-resume-final.json`).

### Actual browser limitation

The real courier inventory returned **`Local browser use is disabled in Work
settings`**. Root's desktop browser access does not prove that separately launched
CLI couriers have that permission. No workaround bypasses the official access shim.
The earlier synthetic Personal request
`241e351a-1cb3-4473-82c1-7786e8b70f86` remains `unknown_effect`, with no confirmed
send, and was not replayed. No successful new web response is claimed this turn.
Historical PERSONAL DeepSeek counts remain 1 sent / 1 response; other project
advisor counters remain 0 / 0. These counters are project-scoped and are not quota.

A real Jev routing-only decision (`4063eb1eedda4ec881c3cdda367f3af1`)
respected the denial, selected no unavailable advisor and preserved programmatic
Shadow. This proves the availability guard, not the full advisor-to-worker path.

### Correction after the user could not find the setting

The earlier instruction to enable a Chrome toggle was not a demonstrated fix.
The [official extension documentation](https://learn.chatgpt.com/docs/chrome-extension)
says the toggle controls visibility in the mention menu; Manage controls website
permissions. Neither is documented as granting a separately launched app-server
access to the desktop browser. The [Browser documentation](https://learn.chatgpt.com/docs/browser)
also distinguishes desktop browser support from CLI/IDE. The current courier
creates its own app-server/thread; inventory is denied in that execution context.
The error alone does not prove that the user disabled any visible setting.

Do not ask the user to search for that toggle again, change permission bits,
remove the official shim, or perform paid probes without new evidence. First
establish a supported desktop integration/authorization path. A screenshot or
app update by itself is not acceptance. The active desktop package was
OpenAI.Codex 26.1027.3384.0 running ChatGPT.exe; a separate older
OpenAI.ChatGPT-Desktop 1.2026.190.0 was installed but not running.

Only after the supported execution/authorization issue is addressed, run one
explicit inventory-only recheck:

```powershell
powershell -NoProfile -File C:\AI-Control\web-chat-bridge\web-chat.ps1 --config C:\AI-Control\web-chat-bridge\tcna.json doctor
```

This diagnostic uses one bounded Luna turn and sends no web message. It clears
the denial only if the enrolled browser is actually visible. If still denied,
preserve the result and stop paid retries. If verified, complete one new synthetic
consultation per active advisor, then one Jev-to-advisor-to-worker acceptance with
scoped context and a verified local result. Do not resend the uncertain request.
**Those live acceptance steps remain blocked, not completed.**

### Independent connector candidate (awaiting explicit browser authorization)

Chrome DevTools MCP 1.12.0 is pinned and prepared, inactive, at
`C:\AI-Control\web-chat-bridge\candidates\chrome-devtools-1.12.0`.
The official registry integrity is preserved in its package-lock. Node22.21.0
and Chrome156.0.8078.76 satisfy its documented requirements. MCP initialize and
tools/list succeeded (15 tools, exit0); no tools/call, browser attachment, model
call or web consultation was performed. See candidate acceptance.json and README.

The [official connection flow](https://developer.chrome.com/docs/devtools/agents/get-started/configuration)
requires enabling remote debugging and approving a Chrome connection. The user
was asked for informed consent for the personal profile; that answer is pending.
Root's attempt to open chrome://inspect/#remote-debugging was rejected by URL
policy. Do not open it using shell, native UI, CDP or another workaround; user
must navigate there manually. No runtime permissions were altered.

This is a candidate, not a working replacement: autoConnect does not prove the
personal-profile identity or domain isolation. Verify scope before page content
access. The strict candidate flags remove snapshots/screenshots along with other
debugging tools; implement a narrow observation/action allowlist before real
integration. Do not apply a profile-wide URL filter that could disrupt unrelated
tabs. Keep existing Work denial evidence; a different authorized backend would
need its own health evidence. Only migrate production after its actual
Jev-to-advisor-to-worker round trip is verified.
