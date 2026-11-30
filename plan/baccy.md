# Remaining backup work

- Detect removable-volume disappearance during traversal and report an
  interrupted scan. `scan._files` currently treats an unreadable or missing
  directory as empty.
- Track size and modification-time observations across watch passes if the
  stability interval is to mean unchanged content, rather than merely an old
  modification time.
- Record manual macOS service checks: login/reboot startup, recovery after a
  process failure, uninstall, and restoration from the current backup. Unit
  tests do not establish these operational results.
