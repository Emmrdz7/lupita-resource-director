# Conversation quota admission and visible pool — 3.6.2

A normal TCNA question was selected by Jev, then rejected because its cached
quota had expired. Refreshing alone would have exposed another rejection:
the known remaining subscription allowance was below the local green threshold.

The conversational frontend now authorizes use of the existing subscription
independently of those advisory colors. The existing launch gate still checks
the live Codex identity, denied spending, exhaustion, blocked availability and
the project workflow holds. No purchase, automatic retry, fallback or replay is
introduced. Jev remains the selector; programmatic routing remains shadow.

Interactive consoles refresh quota metadata in a separate, hidden, bounded
process. All projects share a collection lock and ten-minute cadence. The editor
and local slash commands read cached data without waiting for the network.
Only the metadata child enables the existing read-only quota collectors. Failed
observations retain their age; retired accounts are not enabled by this change.

The pool panel wraps complete lines, including shadow statistics, without
truncating ANSI colors or Unicode characters. A historical remote URL is hidden
unless the local observer verifies an active connection. This does not install
a new remote transport or claim that browser bridges have reconnected.

## Boundaries and verification

- Meaningful regression tests exercise the actual kit launch gate for stale,
  yellow and red quotas; identity mismatch, zero quota, service denials and
  uncertain prior requests still prevent dispatch.
- Telemetry tests cover cadence, mutual exclusion, process containment,
  deadlines, noninteractive behavior and sanitized failure records.
- Native Windows input/render tests protect multiline paste and stream output.
- Deployment changes the tested console host pointer, preserving the sealed
  3.6.0 controller, AGY adapter certificate, project context and provider threads.
- Project-specific deployment and live acceptance receipts stay outside Git.
  This release contains code and a blank template, never project transcripts,
  accounts, authentication stores or business operations.
