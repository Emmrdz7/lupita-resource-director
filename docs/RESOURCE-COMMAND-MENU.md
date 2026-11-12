# Selector `/command`

The selector is local code, not a menu invented by a model. It does not query a provider, refresh quotas, change authentication, grant permissions or reset a conversation.

## Use

| Input | Result |
|---|---|
| `/command` | Opens the scrollable local tree directly before inference. Master remote input returns the text list. |
| `/command manual` | Opens a scrollable pool/model/effort tree with advisor/mode leaves and usage columns; choices require clicks, no profile typing. |
| `/command tree` | Reports the same observed granular catalog, shared quotas and scoped measured usage as structured data. |
| `/command list` | Lists actual cached eligible pools, exact model/effort profiles and advisors. Works remotely. |
| `/command status` | Shows this project's current saved selection. |
| `/command pool:openai_personal` | Restricts Jev to the available Personal Codex pool; Jev chooses its model/effort. |
| `/command model:<exact-profile>` | Restricts Jev to that exact cached profile, including model/effort/account. Use the complete identifier from the list. |
| `/command bridge:deepseek` | Selects DeepSeek advice when admissible; local work still needs a local executor. |
| `/command bridge:chatgpt-personal/pro` | Requests this exact advisor/mode when listed by the configured adapter. |
| `/command bridge:chatgpt-personal/deep-research` | Requests durable research when listed; actual UI mode is checked before sending. |
| `/command bridge:none` | Disables optional Bridge advice for this project. |
| `/command worker:auto` or `/command bridge:auto` | Restores automatic choice for that part. |
| `/command auto` | Restores full Jev selection. |

The installed controller also supports `command --project <id> --list` and the same exact option as a positional argument. Project identities are enforced by their private controller. Retired Enterprise accounts and GitLab are never menu options. Identifiers are stable; no mutable numeric list can select a different model after a refresh.

The setting is project-local and persists until changed or reset to Auto. It affects subsequent routing decisions. It does not change the AGY model handling the current conversational gateway, cancel/restart an already running worker, or alter pending Bridge requests.

## AGY and Master integration

Version 3.3.2 replaces the previous skill/tool indirection. The project-local PreInvocation host handles the exact current human command, opens the actual scrollable window directly and terminates before inference. The skill only supplies slash discovery. No model response, injected tool call, Jev request or agent execution permission is needed. A local SDK completion marker returns the interactive TUI to idle. A journal suppresses duplicate launches. Quoted commands and tool output cannot choose a resource.

Antigravity may retain the typed command as a local history event; it is not submitted for inference. This is local host interception, not a binary-native custom slash extension. Native interactive acceptance verified hot replacement of the hook path in the same running probe session. No stdin interception, second terminal input reader, forced permission or injected keystrokes are used. Master handles `/command` directly in its existing input loop. See [local command implementation and verification](LOCAL-COMMAND.md).

The table's structured `list`, `tree` and `status` outputs remain available through the controller and Master. In AGY, these inputs open the same local tree to show the cached options and current selection. Explicit option/Auto inputs apply only their exact user choice and then open that tree. Plain `/command` never changes a saved selection until Apply or Auto is clicked.

## Enforcement and evidence

The menu reads cached routing/usage and the available advisor catalog. Applying a choice checks the catalog again. On execution, Jev's catalog is narrowed **after** the existing action, identity, availability and quota gates. If the selected choice is unavailable for the actual task, execution stops with the precise override blocker. No alternate resource is silently substituted. Jev retains its proceed/hold decision; its programmatic observer remains shadow.

An explicitly selected advisor also constrains the structured Jev answer schema; a missing or invalid answer cannot silently become `none`. An explicit `/pro` or `/deep-research` additionally constrains the mode question and is refused if this project's adapter does not expose that mode. DeepSeek supports chat only, optionally with its separately verified DeepThink setting. A paid subscription is not proof of an observed mode. Advisories remain bounded advice, do not replace the local executor and retain the existing broker's privacy, account, send and uncertainty checks.

State lives under the owning controller's `runtime/resource-overrides/<project>.json`. A context-free journal in its `events/` directory records selection intent before atomic state publication. The current revision proves which intent was applied. Jev records the exact override and actual selected profile in its decision and worker route. Forced choices are not counted as independent teacher labels for the project's unconstrained shadow learner.

Local tests cover six-project isolation, menu/list/reset behavior, stale-choice rejection, retired resources, delegated-worker denial, exact human command parsing, native hook deduplication, journal correlation and pin enforcement before any Jev request. No paid models or active sessions are used for these tests. Deployment and a live session check remain separate release steps.


## Visibility and coverage (3.3.1)

The granular catalog extends executable profiles from authenticated provider model/effort metadata. It does not manufacture an Ultra option for a model that does not offer it. Quotas are labelled as shared pool quotas. Local assignment and returned-outcome counts are measured per exact profile; missing token telemetry remains unknown.

Jev emits three auditable stages to stderr: eligible catalog and shared quota inputs; declared task mode, constraints and Shadow evidence; accepted worker/advisor/mode, structured criterion and provider-reported confidence. These are recorded inputs and structured outputs, not a transcript of private model reasoning. The fixed AGY frontdoor forwards this diagnostic stream live while retaining machine-readable stdout for the final result. Opening a menu does not consume a Jev/model call.

Ordinary short work requests and questions now enter Jev's managed route. Greetings, explicit live meetings, cancellation, sensitive input, existing research continuation and separately scoped browser/communication paths retain their own handling. Gateway turns are distinct from Jev teacher decisions. Shadow's compatible examples are filtered by project, task class, eligible profile and execution feedback; they are not a count of every message or proof of autonomous model training. The footer labels its project-local decisions and recorded outcomes explicitly.

Actual Obsidian retrieval reports its result category, cache status, vault-context character count and local source count without printing the context text in the diagnostic trace. Failure or missing context is not reported as a successful memory read.

The 3.3.1 transport contract accepts the required dispatch/resource/reason questions and optional advisor/advisor_mode questions; other question names remain rejected before network access. Acceptance covers the actual worker transport, not only a mocked selector. The frontdoor forces UTF-8 on the diagnostic child to preserve the final JSON and live output on Windows.
