# Jev Director 2.0.0 — staged replica

This release reduces repeated catalog metadata with a group/variant Choice pair. Jev still makes both choices in one request. Invalid or unavailable pairs stop; shadow never substitutes, auto-promotes, or takes over at zero balance.

The package is inactive. Its replica config has `enabled:false`, no director projects, no automatic takeover/top-up, and requires an owner promotion decision. Examples and journal rows are evaluation evidence, not training.

## Replica state

- PERSONAL and Station: identical inactive source modules are staged under `profiles/*/work_control`.
- Template: identical inactive source modules are staged under `templates/project-cli-kit/src/work_control`.
- RPMINC: package payload only. Its controller/config installation paths and stopped-session state are not available in this sandbox.
- TRR: excluded; no archive, inspection, payload, or deployment action.

`deploy.ps1 -Action Verify` validates all payload hashes without writing. Install requires an exact target, exact controller/config roots, and `-SessionStopped`. It backs up every existing file and produces a receipt. Rollback restores only files still matching the installed hash, so it will not overwrite later edits.

No package action activates Jev. Promotion requires offline evaluation plus the owner's explicit decision; depleted balance is never a trigger.

`version-inventory.json` records source/package/installation state separately.
Client-content review remains pending; this release was not pushed or published.
