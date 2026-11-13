# Controlled AGY re-entry (3.6)

AGY uses an isolated ACP session. Version 3.6 extends controller admission from accepted Gemini models to separately accepted Claude/GPT models; packaging alone does not enable those models. Jev selects the worker; the programmatic director remains shadow and cannot promote itself. Codex Personal remains available when the AGY certificate, binary or catalogue is unavailable. A manual AGY selection fails explicitly rather than silently choosing a different model.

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

Historical 3.5 acceptance: a synthetic test observed Jev choose Gemini 3.8 Flash Low over Codex Sol 6.1 Low for economy. Separately, the actual AGY adapter read a synthetic file through the real owned executor, returned a matching independently checked hash and reloaded the same session with zero new prompts. An actual native nonzero-exit test blocked the next command. Permission rejection, account binding, cross-project holds, tampering, provider-switch continuity and uncertain-send behavior are covered by offline tests. These are scoped acceptance checks, not a benchmark or a guarantee of every future task. They do not establish Claude/GPT acceptance. During 3.6 preparation, separate Sonnet, Opus and GPT-OSS canaries each returned the expected owned-tool result and resumed the same session without replay. Each sent one synthetic prompt; each resume sent zero additional prompts. That evidence covers the tested variants, not every reasoning level. Final certificate review and the 3.6 deployment remain pending at this checkpoint.

Private evidence is retained under `C:\LupItA-Backups\20261113-agy-reentry`; it is not included in the portable template or Git artifact. Deployments preserve and compare context/history/thread hashes and keep rollback code/configuration separate from user history.

## Official ACP access change and local admission

The dated [official CLI changelog](https://antigravity.google/docs/changelog), version 1.5.1 of November 5, 2026, expands ACP access to the account's available models for every ACP client. Its previous fixed-editor restriction no longer describes that release. The [ACP guide](https://antigravity.google/docs/ide/extensions/acp) still describes that older restriction. For pinned AGY 1.5.7, the dated release change is the basis for testing account eligibility with the honest LupItA identity; it is not evidence that a particular account or model has passed acceptance.

The candidate set is Claude Sonnet 5.5 at Low, Medium and High, Claude Opus 5.5 at Low, Medium and High (six variants), and GPT-OSS 120B Medium. The live catalogue and per-session advertisement must contain each exact model ID before use. These candidates use the same isolated transport and owned-tool boundary as Gemini. No IDE identity, unrestricted native CLI, account rotation or native-tool fallback is introduced. The unchanged transport continues to identify its own implementation revision as 3.5.0; this is independent of the 3.6.0 controller/package version and preserves its accepted byte hash.

Google's [model documentation](https://antigravity.google/docs/models/) states a November 18, 2026 retirement for GPT-OSS 120B and Claude 4.6. LupItA uses the conservative local cutoff `2026-11-18T00:00:00Z` for GPT-OSS; the provider's date does not assert that exact UTC hour. The certificate and acceptance proof must bind the same `model_not_after` value. Eligibility ends at the deadline, and missing, mismatched or expired retirement evidence cannot authorize GPT-OSS. Claude 4.6 is not part of this candidate set. The retirement date is not applied to Claude 5.5.

Further rollouts must use the sealed 3.6 kit and pass local acceptance on the target machine. A copied configuration is not a certificate for another account or executable. See [3.6 preparation and acceptance status](RELEASE-3.6-AGY-THIRD-PARTY.md); an artifact or successful offline test is not proof of a provider response or deployment.
