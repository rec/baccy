# Run automatic backups on macOS

After your [first backup](backup.md), run the watcher in a terminal.
Press Control-C to stop.

```sh
baccy --config baccy.toml watch
```

The watcher checks local sources every minute by default. For a network
recorder, first verify its SSH host key and set up passwordless login.
The remote account needs `~/recs` and support for
`recs watch --recording-tracks-count`.

Transfers pause above four active tracks or when the count is unknown.
The watcher keeps completed files and retries the interrupted file when
recording drops back to the limit or recs stops. For idle-only transfers,
put `recording_tracks_allowed = 0` at the top of `baccy.toml`.

## Start at login

Stop the foreground watcher first. Installation also requests an initial
sync of configured uploads. Add `--no-sync` to skip that sync.

```sh
baccy --config baccy.toml service install
baccy service status
tail -f ~/Library/Logs/baccy/baccy.log
```

Run install again to deploy updated code. Use `baccy service restart` to
restart the installed version or `baccy service uninstall` to remove it.
