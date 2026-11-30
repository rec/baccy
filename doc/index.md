# baccy

Back up mounted camera cards, recs sessions, and configured directories to one
local archive. Source deletion does not delete backed-up files. Optional upload
rules publish completed audio to SSH or S3 destinations.

Start with the [sample configuration](sample-config.toml), saved as
`baccy.toml`, and preview a backup before copying:

```sh
baccy --config baccy.toml --dry-run backup
baccy --config baccy.toml backup
```

Automatic camera discovery copies recognized photos under `DCIM`; it does not
copy videos or other card contents. Automatic recs discovery requires a
`session-record.jsonl` whose first record is a header. Explicit path sources
can select other files.

Copies are stored under `BACKUP_ROOT/photo/SOURCE/` for photos and other
non-project files, and `BACKUP_ROOT/audio/PROJECT/` for recs sessions. Restore
by copying the required files from those directories.

For unattended backups on macOS:

```sh
baccy --config baccy.toml service install
baccy service status
```

The service starts after login and runs an isolated installed release. Install
again to deploy updates; restarting only restarts the installed version.
Commands without `--config` use the installed daemon's configuration.
