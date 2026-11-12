# TCNA conversational recovery — 2026-11-12

TCNA now runs a persistent native Codex conversation, with Jev selecting each
turn through its existing sealed controller. The previous recovery host started
an ephemeral worker per message. Existing TCNA transcripts, files and context
exports remain intact as historical evidence; the new native conversation has
its own durable identity and resumes that exact thread after restart.

The console supports questions, follow-up conversation, authorized file and
shell operations, native public web search, streaming responses, interactive
approval requests, persistent meeting mode, local model selection and multiline
paste. Routing diagnostics stay in project logs. `/help`, `/command`, `/usage`,
`/status`, `/history`, `/context`, `/meeting on|off`, and `/logs` are local controls.
Google/AGY remains excluded. Edge/Toyota recovery is deferred by the user.
No inherited browser/MCP profiles are enabled as a substitute. Configured
Bridges must not be represented as live verified connections.

Provider turns, Jev outcomes and resource accounting retain request identities.
Uncertain native turns block resubmission. Pending Bridge advice preserves its
reference and blocks repeated continuations; unrelated tasks do not resubmit
that advice. A possibly running native turn retains its resource reservation.
Tool results are not automatically classified as independently verified.

Validation: 85 focused offline tests passed. Synthetic live tests confirmed
same-thread restart/resume, a real file write and readback, Jev selection and
outcome accounting, and a meeting response without tools or file mutation.
Public web search is configured but was not separately exercised in acceptance.
Token accounting accumulates every model generation in a turn; earlier probe
receipts used the final generation only, so their token totals are incomplete.

Deployment evidence and backups:
`C:\LupItA-Backups\20261112-tcna-native-agent\`.
Deploy reproducibly with `scripts/install_conversation_console.py`, selecting
one explicit project and evidence directory. It verifies the existing sealed
controller, installs hash-checked modules, backs up its launcher/config, and
does not terminate processes, rewrite history, call providers or replay tasks.
Only TCNA was activated. The existing desktop entry remains `TCNA AI.cmd`.
