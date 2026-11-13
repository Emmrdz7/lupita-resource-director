# TCNA startup repair — 2026-11-05

## Problem and correction

TCNA's saved AGY conversation has an empty `workspace_uris` summary. The launcher
previously treated this as JSON, then tried its native-log verification fallback.
Each resumed process replaced the registry's original verified log reference with
its new log path before that log existed. A failed startup therefore broke the
next resume. The generated project entry also bypassed the exception handler in
the launcher's `__main__` block.

The launcher now validates workspace metadata explicitly, retains the verified
original `conversation_proof` independently of each process's current log, and
handles expected failures in the exported `main()`. Missing proof stops with a
controlled error; it never creates a replacement conversation or searches other
projects. The proof's original native log must remain available and must not be
deleted by future log rotation.

## Deployment and recovery

- Source: `templates/project-cli-kit/chat/session-runtime/session_launcher.py`.
- Regression coverage: `tests/test_project_session_resume.py`.
- Regenerated source manifest; installed a new sealed TCNA release:
  `C:\AI-Control\projects\tcna\releases\v3-project-cli-96ac20d3cd9a`.
- Desktop entry unchanged: `C:\Users\Emmanuel Rodriguez\Desktop\TCNA AI.cmd`.
- Backed up the registry and conversation DB before recovery under
  `C:\LupItA-Backups\20261105-tcna-resume`.
- Recovered the binding from the prior TCNA native log dated `20261105T142920`;
  independently verified its PID, workspace and exact conversation UUID before
  attaching it as retained proof. Did not edit the conversation database.
- Only TCNA was deployed. Jev configuration, bridge policies, browser accounts,
  other project installations and pending Bridge authorization remain unchanged.

## Verification

`python -B -m unittest tests.test_project_session_resume tests.test_project_integration_upgrade tests.test_project_provisioning_time`

**27 tests passed**, including two consecutive child failures without a new log,
same-conversation retention, cross-project rejection, missing proof, malformed
workspace metadata and the imported entry point's controlled error handling.
The tests use synthetic children; no provider requests were submitted.

Opened the actual desktop launcher. Native runtime evidence confirms connected
status and the original conversation `948cbca9-e708-4f40-a817-8d5f333274cb`.
Startup stderr was empty and all 63 sealed release files matched their hashes.

The saved history retained **6,523 steps**, with none added or removed. After the
native AGY resume, step 6324's status changed from 2 to 6 and one matching byte
in its payload changed from `02` to `06`; all other fields and payload bytes
remained identical to the backup. This is recorded explicitly rather than
claiming that the database stayed byte-for-byte identical.

Evidence: `C:\LupItA-Backups\20261105-tcna-resume\verification.json`,
`binding-recovery.json`, `before.json`, and `deployment\tcna-receipt.json`.
The backup database and registry remain local and are not versioned in Git.
