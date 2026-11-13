# 3.6.0 release preparation: AGY Claude/GPT admission

Status at preparation: code and portable packaging prepared. Separate Sonnet, Opus and GPT-OSS canaries have returned the expected owned-tool result and resumed the same session without replay; their receipts remain local. Each canary sent one synthetic prompt, and each resume sent zero additional prompts. Final certification and deployment remain pending. Three successful family canaries do not certify every advertised model variant or a live rollout.

## Change and rationale

The AGY CLI 1.5.1 [official changelog](https://antigravity.google/docs/changelog), dated November 5, 2026, permits every ACP client to access models available to its account. The [ACP guide](https://antigravity.google/docs/ide/extensions/acp) still documents the earlier editor-specific restriction. Pinned CLI 1.5.7 is newer than that change; retaining a Gemini-only policy solely because of the older guide would ignore the dated release change. LupItA still verifies account availability, model advertisement, certificate integrity and owned-tool behavior before admitting any third-party candidate.

The source admission gate and router now support separately accepted Claude/GPT candidates under the existing controller. Jev remains the AI director; the programmatic director remains shadow. Manual model selection must not silently substitute a different model. Pool availability, model capabilities and retirement are independent checks.

| Candidate family | Reasoning variants | Admission limit |
|---|---|---|
| Claude Sonnet 5.5 | Low, Medium, High | Exact catalogue IDs and acceptance required |
| Claude Opus 5.5 | Low, Medium, High | Exact catalogue IDs and acceptance required |
| GPT-OSS 120B | Medium | Same checks plus certificate-bound retirement |

These are six Claude variants and one GPT-OSS variant; a catalogue preflight for all seven and the three successful family canaries do not claim seven separate live inference tests. The [official model page](https://antigravity.google/docs/models/) supplies the November 18, 2026 GPT-OSS retirement date. LupItA imposes `2026-11-18T00:00:00Z` as a conservative local deadline, rather than claiming that the provider specified a UTC hour. Certificate and acceptance proof must agree on `model_not_after`; an expired model is not eligible. Claude 4.6 is excluded from these candidates, and Claude 5.5 does not inherit the GPT-OSS retirement.

## Preserved boundaries and continuity

- The ACP transport implementation is unchanged. Its `clientInfo` name remains `lupita` and its implementation revision remains `3.5.0`; only controller/package metadata advances to `3.6.0`. Keeping its bytes preserves the separately accepted transport hash.
- No editor impersonation, native-tool escape route, default plugin restoration, credential migration, account rotation or automatic task replay is added.
- The owned tool executor, workflow/provider holds, uncertain-completion handling and process containment remain in force. Historical context is reference data, not authorization to rerun work.
- Existing project histories, Codex/AGY conversation IDs and Obsidian namespaces are not packaged, edited or restored by this release preparation. No Azure operation is included.
- Historical releases remain unchanged. The kit contains code only, and its manifest records empty context payloads. Git preserves sealed controller and artifact bytes on Windows checkout.

## Packaging and acceptance evidence

Current version references in the Python package, project factory, release builder, target verifier and CI artifact path are `3.6.0`. Visual Studio lists the new release files alongside historical ones. Console payload synchronization precedes kit-manifest generation and deterministic artifact construction.

Existing 3.5 Gemini evidence remains historical and scoped to its original checks. The new local receipts separate the seven-model catalogue preflight from the Sonnet, Opus and GPT-OSS owned-tool canaries. An initial GPT-OSS attempt stopped during initialization before any prompt was sent; the system sleep event explains the interrupted environment. That attempt is retained as a failed initialization, not counted as model acceptance. The later isolated GPT-OSS check succeeded with one new synthetic prompt and resumed its own session without replay. Before enabling candidates, review these receipts, complete required acceptance through the unchanged LupItA ACP identity and owned tools, link it to the exact runtime/adapter hashes, and bind any retirement deadlines in both certificate and proof. Never convert a cached catalogue entry, an offline assertion, an artifact hash or a past Gemini response into a claimed Claude/GPT success.

The final operator must run the applicable local checks, review acceptance evidence and use the existing snapshot, idle-session and sealed activation procedure. Installing the package does not clear provider holds, enable profiles or prove deployment. See [controlled AGY admission](AGY-CONTROLLED-REENTRY.md) and [prevention release procedure](PREVENTION-RELEASE.md).
