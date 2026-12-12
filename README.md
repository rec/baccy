# baccy

Back up camera cards, recs sessions and directories to a Mac. Optional rules
publish completed recordings to SSH or S3. Removing a card or deleting a
source file leaves its backup in place. Changes from the same source replace
the previous copy. Keep a separate archive if you need version history.

## First backup

Use Python 3.13 or later and uv. Keep the **reccy** checkout next to
**baccy**. Both the development environment and the installed service build
from these directories. Start in the baccy checkout.

```sh
uv sync
source .venv/bin/activate
baccy --config doc/sample-config.toml --dry-run backup
baccy --config doc/sample-config.toml backup
```

The [sample](doc/sample-config.toml) uses `~/baccy` and has no uploads.
Make your own copy as `baccy.toml` for the examples below. Pass global flags
before the command. Without `--config`, baccy uses the configuration path
recorded by the installed service. A missing configuration is an error.

Both `backup` and `watch` check the local ARP table
and try noninteractive SSH to discover recording machines, even in dry runs.
A dry run can read remote listings but writes no backups or uploads.
A real pass can publish previously backed-up sessions even if their source
is disconnected. `import` works locally. `list`, `test` and live `sync`
contact publication destinations. A confirmed `rename` changes local and
S3 data.

## Choose sources

`discover_removable = true` scans unconfigured, removable or ejectable
volumes with a filesystem UUID. It skips the backup volume. A card with a
top-level `DCIM` directory contributes recognized photos, including JPEG,
HEIC, TIFF and camera RAW files. Videos and sidecars are skipped. A directory
with a recs header in `session-record.jsonl` contributes its session files.
A lone `recording.toml` is insufficient.

Set `discover_removable = false` to disable automatic volume discovery.
Configured sources and automatic SSH discovery remain enabled.

```toml
poll_seconds = 60
stability_seconds = 60
recording_tracks_allowed = 4
verbose = true

[[sources]]
kind = "path"
name = "recs"
path = "/Volumes/Recordings/recs"
exclude = [".DS_Store"]

[[sources]]
kind = "volume"
name = "camera-card"
uuid = "F0B5CF26-1C8C-4E33-B36D-4D4F84C2F685"
relative_path = "DCIM"
```

Use a path for a fixed directory or an already mounted share. For a card,
find its UUID with `diskutil info /Volumes/CAMERA`. Keep `relative_path`
inside that volume. Each source needs a unique name. Source directories and
the backup directory must not overlap. Optional `include` and `exclude`
lists match relative paths. The defaults include everything and exclude nothing.

### Recording machines

The Mac needs a verified host key in `known_hosts` and noninteractive SSH
access. The remote account needs `~/recs` and a version of recs supporting
`recs watch --recording-tracks-count`. Add extra recording roots by MAC
address in the same TOML file.

```toml
[network_paths]
"80:3f:5d:16:d2:49" = ["/mnt/recordings/recs"]
```

The default allows up to four active recording tracks. A stopped recorder
counts as zero. Set `recording_tracks_allowed = 0` to require idle writers.
If the count exceeds the limit or becomes unknown, baccy interrupts the
transfer and keeps completed files. Watch retries the incomplete file on a
later pass. Duplicate relative paths across roots on one machine are deferred.

## Import recs sessions

Preview a folder copied from a card, then copy the sessions into the archive.

```sh
baccy --config baccy.toml --dry-run import "$HOME/pi-recordings/recs" --copy
baccy --config baccy.toml import "$HOME/pi-recordings/recs" --copy
```

**Omitting `--copy` moves finished sessions and removes the verified
originals.** Moves require a footer and no open tracks. Use `--copy` for
unfinished sessions. Use an offline source without symbolic links.

Import searches all levels below each input until it finds a session.
It preserves the date directories under each project. `--project NAME`
overrides the header and directory name. For an individual session, baccy
uses its `started_at` date and needs `--project` if the header has no project.
Matching sessions are skipped. Conflicts leave the source in place and the
command continues with other sessions. Import does not publish. Run `sync`
when ready.

## Publish recordings

Add one or more rules. Install ffmpeg for MP3 or FLAC conversion.

```toml
[[uploads]]
name = "main-mp3"
match = "main and duration > 120"
encoding = { format = "mp3", bitrate_kbps = 128 }
destination = "ssh:user@example.org:/srv/shows"

[[uploads]]
name = "originals"
match = "True"
encoding = { format = "source" }
destination = "s3:show-recordings/archive"

[[landing_pages]]
upload = "main-mp3"
destination = "ssh:user@example.org:/srv/shows"
```

Each rule selects completed audio from the archive. Match expressions support
comparisons, membership, `and`, `or` and `not`. Use `duration` in seconds,
`main`, `device`, `channels`, `track` or `format`. `player` is always `None`
and `has_player` is always false.

Tracks whose names begin with main or master, ignoring case, take precedence.
Otherwise baccy uses the top two channel numbers on the device with the
highest channel number. A tie defers rules using `main`. Specify `device`
and `channels` directly to disambiguate. A zero-frame segment remains eligible.
For a named main track with zero frames, duration uses the longest segment in
the session. Other zero-frame segments have duration zero.

`source` preserves the file format. `flac` converts to FLAC. Both keep
the session layout with web-safe names. MP3 requires `bitrate_kbps` and
keeps only the project and the filename after the final ` + `. For example,
`oderg in duo/2026/09/04/15-01-57/audio/9-10 + 20260904-150206.flac`
becomes `oderg-in-duo/20260904-150206.mp3`. If two outputs collide,
narrow the rule or use separate destinations. Landing pages link matching
uploads in the same output directory.

SSH uses your account's configuration. S3 uses the normal AWS credentials.
Set `endpoint_url` in the default profile in `~/.aws/config` for another
S3 endpoint. Set the top-level `s3_max_bandwidth` in bytes per second.

## Check and reconcile publication

```sh
baccy --config baccy.toml test
baccy --config baccy.toml list
baccy --config baccy.toml --dry-run sync
baccy --config baccy.toml sync
baccy --config baccy.toml sync "oderg in duo/2026/09"
baccy --config baccy.toml sync --verify
```

`test` checks access. `list` reports planned files present remotely and
returns a failure status for incomplete inventories. A dry-run sync lists
candidates without checking remote files.

Normal publication trusts previous successes. Run `sync` after remote deletion
or a failed transfer. It checks remote names, sizes and available S3 identity
metadata. Without a recorded size, a nonempty derivative may be accepted.
Use `--verify` to check actual bytes, including same-size replacements.
Reading remote data can take time and incur transfer charges.

Use `--config` for foreground sync of directories relative to `BACKUP_ROOT/audio`.
A partial project selection defers a shared page if it would omit recordings.
Sync the whole project to refresh it. With an installed service, bare `baccy sync`
requests a full reconciliation and returns before completion. It accepts no
directory arguments. `baccy sync --verify` runs in the foreground.

## Watch and install on macOS

```sh
baccy --config baccy.toml watch
```

Stop with Control-C. Local scans default to every 60 seconds. Network checks
run about every 10 seconds between passes. Connection failures are retried.
After authentication rejection, correct access and restart the watcher.

For automatic backups after login, use the per-user LaunchAgent.

```sh
baccy --config baccy.toml service install
baccy service status
tail -f ~/Library/Logs/baccy/baccy.log
```

Finish any rename started with an older release before upgrading. Older
progress files lack the object revisions required for safe deletion.

Install schedules an initial sync unless you add `--no-sync`. Run install
again to deploy checkout changes. `baccy service restart` restarts the
installed release. Other service commands are `stop`, `start` and `uninstall`.

## Backup layout and recovery

- Copy the entire session from `BACKUP_ROOT/audio/PROJECT/SESSION/` to
  restore recordings with their journal and relative media paths intact.
- Restore photos and other non-project files from `BACKUP_ROOT/photo/SOURCE/`.
- If different sources claim a session, check the conflict before retrying.
  Keep distinct recordings in separate projects. A matching file alone
  does not establish that the rest of the session is the same.

For a foreground backup, exit 0 means the pass completed, 1 means a failure
or unavailable source, and 3 means only deferred work remains. Check the
service log for unattended runs. Active recordings, incomplete journal lines
and local files younger than `stability_seconds` can be deferred. Let the
recorder finish and check the next pass before erasing a card.

### Rename or repair

`baccy --config baccy.toml rename PATTERN REPLACEMENT` previews direct S3
source renames and asks for confirmation. Use `--re` for a regular expression.
Rename also changes local files and journal paths. To resume, rerun the same
command with the same arguments. Leave `rename-progress.json` in place.
If an S3 revision changed, preserve both objects and review their contents
before proceeding. Resolve the pending rename before running backup, import or sync again.

For finished, offline sessions with zero frame lengths, keep a separate
copy before running the repair tool. It rewrites journals using FLAC or WAV
headers for records with zero frames.

```sh
python -m scripts.repair_zero_frame_counts "$HOME/baccy/audio/totm"
```

## License

[MIT License](LICENSE)
