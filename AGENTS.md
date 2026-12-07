# Project Notes

- For Electron-only verification stories, use a small harness under `gui/tmp_verify_*.cjs` that boots the built app by requiring `gui/dist-electron/main/index.js`, waits for the main `BrowserWindow`, then drives the renderer with `webContents.executeJavaScript()`.
- Run `npm.cmd run build` in `gui/` before those harnesses so `dist-electron` matches the current TypeScript sources.

## Final accountability and verification

Before concluding substantive work, compare the original objective and acceptance
criteria with the actions actually taken, evidence inspected, and actual result.

- Verify the applicable environment, account, repository, branch, revision, and
  deployment. Distinguish attempted, implemented, tested, independently reviewed,
  committed, pushed, merged, deployed, and operational. Do not infer success from
  an intended action, a tool invocation, or a test of a different candidate.
- Investigate material conflicting or missing evidence; do not quietly narrow
  scope, stop prematurely, invent blockers, or omit consequential tradeoffs.
- Preserve concurrent work, ownership boundaries, privacy, security, permissions,
  approval gates, and required independent validation. Access is not authorization.
- Correct material gaps when safe and authorized, then verify the correction.
  Otherwise disclose what remains unresolved, why, its impact, and what would
  resolve it. Report material assumptions, omissions, failed checks, limitations,
  and consequential decisions made without explicit guidance.
- Apply this check proportionately. Preserve existing tool, output, handoff, and
  review contracts. This self-check is not independent approval or proof of a
  passed acceptance gate.

### Voice blocking I/O audit

Keep capture, transcription, synthesis and playback off the event loop. Use
the lease-aware foreground_to_thread or start_foreground_thread helpers for
blocking audio work. They preserve the foreground activity lease until the
worker actually exits, including when a caller cancels its wait. Do not
replace them with synchronous calls or untracked work.
