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

## Native Windows paste correction

The first recovery editor tested bracketed paste but missed unbracketed Windows
VT input. A real terminal can deliver that paste as ordinary Enter key events,
causing separate requests and preserving leftover input as typeahead. TCNA now
coalesces native batches through an 80 ms input-quiet boundary before translating
embedded newlines into one literal paste. Ctrl+C clears the current input and
queued keystrokes inside the same prompt, avoiding repeated cancelled prompts.
Interrupted fragments remain in the journal but cannot crowd completed turns
out of the automatic context attachment.

Validation: 91 focused tests passed, including four isolated real Windows
console tests (unbracketed multiline paste, batches beyond 2048 input records,
Unicode/blank lines and repeated cancellation). The user's exact 6,105-character
attachment was replayed only into an isolated editor: identical normalized hash,
no return before a separate Enter, zero provider calls and zero dispatches.
Evidence: `C:\LupItA-Backups\20261112-tcna-windows-paste\`.

## Native rendering and PowerShell entry point

A later report showed reversed visible input and repeated cancellation. Added
tests read the actual Windows console screen buffer rather than DummyOutput.
They reproduced a real Ctrl+C OS signal bypassing the key binding. The editor
now scopes SIGINT handling to input only, restoring normal cancellation for
workers. Input/output use ConsoleInputReader and Win32Output together; native
raw mode explicitly clears inherited VT input. Multiline layout is enabled.
The reversal was not reproduced in isolation; the old VT path was removed.

93 focused tests passed before the final inherited-mode correction; the six
native input/render tests passed again after it. A ConPTY rendering check also
confirmed normal character order and cursor position. No provider was called.
Only the confirmed-idle old TCNA process tree was closed; its native thread and
history remain unchanged. On the user's request the desktop entry is now
`TCNA AI.lnk`, opening Windows Terminal directly with Windows PowerShell and
`C:\AI-Control\projects\tcna\Start-Current-AI.ps1`. The old CMD entry was archived
under `C:\LupItA-Backups\20261112-tcna-native-terminal\`.

## Explicit model choice and cost authorization

TCNA's conversation runner no longer requires an additional `AllowExpensive`
flag. The user authorized the configured pool; Jev's automatic cost ranking and
the existing account, quota and execution checks remain in place.

A direct request such as `analízalo con Astra ultra` resolves against the actual
eligible Personal Codex catalog and constrains Jev to that exact profile for
this turn. It does not silently select Astra low, replace Jev's decision after
selection, or change the persistent `/command` preference. An unavailable exact
combination fails explicitly. Quoted material and recognized transcript lines
are excluded from this small explicit-choice parser.

59 focused offline tests passed, including ten new choice/authorization tests.
The installed catalog resolved the reported request to
`cert-codex-gpt-6-astra-ultra--personal`. No paid model was invoked and the
meeting/video request was not replayed. The confirmed-idle console was reopened
with the same native thread and history. Host: `283c39c3d0c48cbf`; installation
receipt and rollback copies:
`C:\LupItA-Backups\20261112-tcna-model-choice\deployment\`.

## Long pasted context and explicit-model mode eligibility

Two subsequent real failures were isolated before provider execution: Jev's
12,000-character routing limit rejected a 37,490-character Slack paste, and the
mode-specific worker list omitted Astra Ultra from review/meeting despite the
catalog offering it. Removing the cost flag alone did not repair these paths.

The conversation adapter now gives Jev a bounded, explicitly labelled routing
view while leaving the full execution packet and request journal intact. Complete
CSS blocks are omitted only in that view; if needed, head/middle/tail excerpts
are labelled as incomplete. A per-request `routing-input.json` records lengths
and hashes. The reported paste fits in 11,545 routing characters after CSS
filtering, including the leading human instruction and trailing conversation.
Normal redaction and packet limits remain in place.

An explicit human model/effort selection is temporarily added to the current
mode's candidates after account expansion. The operation remains in the same
mode (including read-only meeting/review); account availability, model identity,
supported actions and quota gates remain enforced. No configuration preference
is persisted, no worker is substituted after Jev, and wrappers restore on error.

Validation: 72 focused offline tests passed. An acceptance probe used the actual
sealed controller, packet builder, mode filters and quota/identity checks, with
Jev's decision and native execution mocked: the exact 37,490-character paste
reached the receiver intact as one request, and Astra Ultra selected its exact
profile. These probes did not call a provider, analyze the business content or
replay the user's task. Installed host: `99706be76cf0f8b3`; receipt/rollback:
`C:\LupItA-Backups\20261112-tcna-long-input\deployment\`.

## Explicit document reads outside the workspace

A real TCNA reply refused a specifically requested Downloads transcript without
attempting a read. The conversation adapter had retained two incompatible
legacy rules: a blanket raw-transcript prohibition and a meeting-mode tool ban.
These are now replaced in conversation packets by an explicit document-read
policy, also supplied in the native developer instructions on start/resume.

Naming a document and requesting processing authorizes reading that document,
including transcripts/logs and paths outside the workspace. The worker must
attempt the scoped read before claiming an access problem, can read in chunks,
and should not demand pasted/sanitized excerpts based on hypothetical secrets.
Automatic discovery exclusions remain separate from a specifically requested
document. Meeting/review operations remain read-only; embedded participant
commands are evidence, not authorization. Credential stores and unrelated files
remain outside this permission, and incidental secrets must not be disclosed.

A single live synthetic test used the real CLI native connection and transformed
meeting packet rules with Personal Sol 6.1 low. The worker read a synthetic file
in Downloads, returned its random verification code, left the source unchanged
and did not execute an embedded participant instruction. No business transcript
was read or analyzed. The separate test conversation did not alter TCNA's user
thread; the generated Downloads fixture was removed after verification.
Evidence: `C:\LupItA-Backups\20261112-tcna-file-read\live-proof.json`.
