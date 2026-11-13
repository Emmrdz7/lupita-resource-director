# Controlled AGY re-entry (3.5)

AGY Gemini returns through an isolated ACP session. Jev selects the worker; the programmatic director remains shadow and cannot promote itself. Codex Personal remains available when the AGY certificate, binary or catalogue is unavailable. A manual AGY selection fails explicitly rather than silently choosing a different model.

## Execution boundary

- Honest LupItA ACP client identity, existing consumer OAuth login, no credential copying or account rotation.
- Isolated working directory and settings, default customizations disabled, custom agent with no native tools and `excludeDefaultComponents: true`.
- Explicit deny rules for native files, commands, URL execution/download and unsandboxed execution. The sole configured MCP exposes `lupita_guarded.run_command`.
- Every owned tool rechecks the shared workflow/provider gate before its single execution. The native Codex command service is used as a local executor; it performs no Codex model inference for an AGY turn.
- Windows Job Object contains the ACP process and descendants; the existing command Job Object contains executed commands. This cannot undo effects already accepted by an external service.
- Unknown permission requests are rejected. Tool failure, uncertain completion or an asynchronous pending operation holds dependent work. An opaque provider RPC rejection pauses AGY across projects for review rather than guessing a Terms-of-Service suspension.
- No automatic task resend, no uncertain task replay on restart. The provider may internally retry its own model HTTP requests; LupItA does not control or misrepresent that implementation detail.

## Continuity and resources

The same project history, authorized current task, context packet, Obsidian reference and follow-up resolver are used for both providers. `codex-thread.json` stays intact; AGY owns a separate `agy-thread.json`. Switching providers closes the inactive client before opening/loading the other provider session. Previous tasks are reference data, never implicit permission to execute again.

AGY usage is recorded only when the provider supplies measured integers. Missing usage remains unknown. Pool quota is shared between its models, not invented per-model quota. `/command` stays local and lists only eligible models; it never sends the slash command as a model message.

The adapter is admitted only with a hash-bound local acceptance receipt, installed executable, exact adapter revision and eligible model list. Catalogue and per-session advertised model checks remain mandatory. Updating the executable invalidates acceptance until reviewed; this excludes AGY without preventing Codex from opening.

## Scope and evidence

This rollout covers Master, TCNA, RPMINC, PERSONAL, Station, Smurfit and the empty project factory. TRR is not deployed. No Azure actions, customer task replay or business queries are part of acceptance.

A synthetic test observed Jev choose Gemini 3.8 Flash Low over Codex Sol 6.1 Low for economy. Separately, the actual AGY adapter read a synthetic file through the real owned executor, returned a matching independently checked hash and reloaded the same session with zero new prompts. An actual native nonzero-exit test blocked the next command. Permission rejection, account binding, cross-project holds, tampering, provider-switch continuity and uncertain-send behavior are covered by offline tests. These are scoped acceptance checks, not a benchmark or a guarantee of every future task.

Private evidence is retained under `C:\LupItA-Backups\20261113-agy-reentry`; it is not included in the portable template or Git artifact. Deployments preserve and compare context/history/thread hashes and keep rollback code/configuration separate from user history.

## Provider limitation

Google documents Gemini as available to every ACP client. Third-party models are offered only to named editor clients; LupItA does not impersonate an editor. AGY Claude/GPT profiles therefore remain excluded from this adapter.

- https://antigravity.google/docs/ide/extensions/acp
- https://antigravity.google/docs/build-plugins/
- https://antigravity.google/docs/changelog

Further rollouts must use the sealed 3.5 kit and pass local acceptance on the target machine. A copied configuration is not a certificate for another account or executable.
