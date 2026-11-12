# Local resource selector

Version 3.3.2 replaces model-mediated `/command` execution with local handling
before inference. `/command` and `/command manual` open the scrollable
pool → model → effort and Bridge → advisor → mode tree. Apply persists the
explicit project-local choice; Auto restores Jev; Cancel changes nothing.

The existing slash registration supplies discovery. Antigravity still records
its local human input event; this is not a binary-native command extension.
The documented PreInvocation `terminationBehavior: terminate` stops inference
with a local SDK completion marker. That metadata lets the interactive TUI
return to idle; no assistant reply is generated. The local process opens the menu directly, without an
AI tool call, Jev, memory retrieval or provider request.

See [Antigravity hooks](https://antigravity.google/docs/hooks) and
[skills](https://antigravity.google/docs/skills/).

## Modules and deployment

- `templates/project-cli-kit/native_command_hook.py`: sealed controller lookup,
  exact native human/session matching, at-most-once launch journal, local GUI
  worker and unchanged payload forwarding for ordinary turns.
- `scripts/install_local_commands.py`: code-only companion installation;
  backs up the original hook and slash registration, replaces PreInvocation
  only, retains PostToolUse/Stop and all other hooks. No session restart or
  business runtime swap.
- `templates/project-cli-kit/command_templates.py`: discovery metadata that
  explicitly forbids model-driven execution or replay.
- `src/work_control/master.py`: the independent Master input loop handles the
  same command directly and defaults to the scrollable tree.

The journal lives in the owning controller's `runtime/local-commands`. It
records native human step, conversation, action, child PID and zero model calls.
An uncertain launch is never automatically repeated. Child output is private
beside its receipt. A process-started receipt alone does not prove a rendered
window or user selection; the worker log contains the result after closing.

## Verification and limits

Tests cover native settings metadata, exact input and session matching,
duplicate suppression, failure without model fallback, ordinary payload
forwarding and the actual Tk tree. Separate native CLI acceptance checks
verify zero-token termination and scoped hook discovery. No Bridge consultation
is sent for this change. Personal, RPMINC, Station, TCNA and Smurfit receive
the same companion; retired TRR is excluded.

Native interactive acceptance also confirms that editing the PreInvocation
handler path is adopted in the same running probe conversation: the next
command executes the replacement handler without restarting the process.

This opens a desktop window. It does not turn the phone browser into a desktop
GUI. Master retains its remote text options. The source template ships the
same local handler for future projects. Production sessions are not sent
synthetic messages or restarted to verify adoption; discovery is checked
read-only and native hot reload is tested in a separate probe session.
