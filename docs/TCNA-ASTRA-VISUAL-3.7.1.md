# Exact manual model and visual evidence — 3.7.1

## Problem and behavior

The local model menu validated an exact Codex Personal model against the complete
catalog, but the next turn selected candidates only from its inferred mode. An
available Astra Ultra omitted from the review/meeting defaults was consequently
reported unavailable. A direct request such as “quiero que lo vea Astra Ultra”
also escaped the explicit-model parser.

The protected conversational runner now includes the exact validated manual
choice in the current mode before Jev chooses. Read-only modes remain read-only.
Account identity, availability, model/effort, quota, certification, action limits
and persistent execution holds still apply. An unavailable exact choice fails
without substitution. Per-turn direct choices do not overwrite the saved menu
preference or the independent Bridge preference.

## Visual tool boundary

The previous MCP executor exposed command text only: extracting a frame did not
make its pixels visible to the model. The owned executor now offers `view_image`,
`video_info` and `video_frames` alongside `run_command`.
These visual tools are exposed to the controlled Codex transport. The certified
AGY transport retains its existing command-only allowlist and is described
accordingly to Jev; its certificate is not silently broadened.

- Image responses contain MCP image blocks, not paths disguised as visual input.
- Media outside the workspace requires an exact user-named file authorization;
  authorizations persist only for that project and workspace. Document contents
  and assistant output never grant media access.
- Video inspection uses installed ffprobe/ffmpeg with fixed argument arrays,
  bounded execution, no network protocols and no changes to the source video.
- Frame batches contain at most four requested timestamps and bounded images.
- Each request records source identity, requested timestamps and delivery status
  in its `guarded-media.jsonl`. Logs do not contain image payloads or credentials.
- Metadata, transcript text, frame delivery and successful interpretation are
  distinct. Sampled frames do not establish continuous coverage, inspection of
  every source frame, or complete understanding of a process. Workers must state
  the actual scope and gaps instead of promising full viewing without evidence.

## Deployment and recovery

The source, blank kit and release artifact contain the same reviewed modules.
TCNA is upgraded by creating a new immutable console host and changing its own
launcher, hooks and settings pointers while idle. The native conversation ID,
activation timestamp, exact manual choice, execution journals and project context
are retained. Source data is not migrated, replayed or replaced. Previous host
and configuration backups support rollback without rolling back conversation data.

This repair does not perform the requested meeting analysis or any infrastructure
operation. Validation uses offline regressions plus an isolated synthetic visual
probe with the exact model and effort. Runtime evidence remains local, outside Git.
