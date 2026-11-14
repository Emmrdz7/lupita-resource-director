# Image-heavy conversation resume and native CLI rollout — 3.7.2

After a successful visual analysis, a subsequent message could fail with
`Oversized RPC frame`. The app-server resume response included previous turn
items, including images. The local transport correctly rejected that response
at its 4 MiB boundary, but every subsequent resume requested the same oversized
history again.

Owned Codex resumes now request `excludeTurns: true`. This omits historical
turn items from the control-plane response while resuming the same stored
conversation. It does not delete messages, images, project memory, or pending
turn state. The frame limit and no-replay rules remain in force. It makes no
new model request and does not retry the failed user task.

The release extends the proven TCNA native terminal configuration to the active
project CLIs: RPMINC, PERSONAL, LupItA Station and Smurfit. Activation requires
verified controller and host hashes, an idle project, a project-only continuity
snapshot and a consistent copy of the original native conversation. Existing
manual selections and browser/memory namespaces remain project-specific.

RPM's legacy shared session registry requires a validated copy of its own row
to its project registry. Other projects' records and the original shared
registry must remain unchanged. Native gateway hooks replace legacy execution
hooks with a backup; both must never run together. Only certified AGY resources
may be re-enabled, following the existing runtime/catalog gate. Provider holds,
execution safeguards and retired projects are not reset.

Validation includes a real stdio regression for an image-heavy resume, a
control-plane-only resume of the affected TCNA thread, the module suite and
package checks. Deployment evidence records each project's conversation ID,
history count, protected-file hashes and launcher binding. User-task execution
and claims of complete video coverage are outside these checks.
