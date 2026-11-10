# Selector `/command`

The selector is local code, not a menu invented by a model. It does not query a provider, refresh quotas, change authentication, grant permissions or reset a conversation.

## Use

| Input | Result |
|---|---|
| `/command` | Opens the local interactive window. Master remote input returns the text list. |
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

The installed AGY documentation exposes slash-skill expansion, rules, hooks and tools; it does not document a custom native TUI menu registration API. A project-scoped `command` skill invokes the real executable window through the normal tool permission path. The native hook also recognizes an exact human `command`, `/command`, or supported explicit option and injects the fixed controller invocation once. It never treats a quoted command or tool output as a user choice.

Already-running sessions may not rediscover a newly installed slash skill. The literal `command list` uses the updated native hook without restarting the conversation. No stdin interception, second terminal input reader, forced permission or injected keystrokes are used. Master handles `/command` directly in its existing input loop.

## Enforcement and evidence

The menu reads cached routing/usage and the available advisor catalog. Applying a choice checks the catalog again. On execution, Jev's catalog is narrowed **after** the existing action, identity, availability and quota gates. If the selected choice is unavailable for the actual task, execution stops with the precise override blocker. No alternate resource is silently substituted. Jev retains its proceed/hold decision; its programmatic observer remains shadow.

An explicitly selected advisor also constrains the structured Jev answer schema; a missing or invalid answer cannot silently become `none`. An explicit `/pro` or `/deep-research` additionally constrains the mode question and is refused if this project's adapter does not expose that mode. DeepSeek supports chat only, optionally with its separately verified DeepThink setting. A paid subscription is not proof of an observed mode. Advisories remain bounded advice, do not replace the local executor and retain the existing broker's privacy, account, send and uncertainty checks.

State lives under the owning controller's `runtime/resource-overrides/<project>.json`. A context-free journal in its `events/` directory records selection intent before atomic state publication. The current revision proves which intent was applied. Jev records the exact override and actual selected profile in its decision and worker route. Forced choices are not counted as independent teacher labels for the project's unconstrained shadow learner.

Local tests cover six-project isolation, menu/list/reset behavior, stale-choice rejection, retired resources, delegated-worker denial, exact human command parsing, native hook deduplication, journal correlation and pin enforcement before any Jev request. No paid models or active sessions are used for these tests. Deployment and a live session check remain separate release steps.
