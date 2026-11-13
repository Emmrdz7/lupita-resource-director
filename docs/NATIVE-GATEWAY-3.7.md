# Native terminal restoration, 3.7

TCNA's original Antigravity conversation and terminal presentation can be used
with the protected Jev executor. The native frontend's PreInvocation hook
validates the exact newly entered human step, runs the existing ProjectAgent
once, and passes its recorded result through the supported `ephemeralMessage`
hook field. One native model response presents that result with explicit
instructions to reproduce its Markdown verbatim, without additional work,
facts, reinterpretation, or tool calls. This ordinary response consumes native
model usage in addition to the Jev-selected worker; it is not zero-inference
rendering. The local turn journal preserves the authoritative worker result.
PostInvocation terminates the presentation turn. Local `/command` handling and
invalid identity events terminate before model inference. The presentation
agent requests no tools or inherited MCP servers; session permission denials and an unconditional PreToolUse deny
enforce the native execution boundary. Project hooks remain enabled explicitly.
Jev remains the resource director; Shadow and Obsidian remain in the worker path.

The native conversation database is backed up with SQLite's online backup API.
Only its own summary and artifact tree enter that backup. The native frontend
reopens the original conversation in place; other projects and protected-worker
histories are not overwritten. Human-step identity
is independent of the frontend PID, so reopening cannot replay work. Historical
content remains evidence, not authority. The blank template contains code only.
Repeated hooks reuse a stored result instead of calling the worker again. Once
a native response is present, the hook terminates without another presentation
call. An incomplete or uncertain journal remains held and is never treated as
success. Model-mediated reproduction is not an exact-rendering guarantee;
acceptance must compare the displayed response to the recorded result.

The current deployment is scoped to TCNA. The other consoles and their tasks
are unchanged. The native remote URL is registered only from its process's own
validated log. The quota footer uses project-local receipts and the existing
bounded background metadata refresher. Native input, paste, rendering and
scrollback belong to Antigravity rather than a replacement terminal editor.

The transcript-reading incident was a local dependency failure: desktop launches
could not locate PowerShell 7 although Codex's own environment could. The executor
now checks known installed PowerShell locations, including the registered desktop
runtime, validates the version, and prepares the command service before claiming
an operation. A preparation failure records `failed_before_dispatch`; actual
uncertain execution remains held. No old failed request is automatically resent.

Local acceptance and private activation receipts are separate from packaging.
The release does not assert that disconnected browser Bridges have reconnected,
does not grant native tools permission, and does not perform customer cloud work.
