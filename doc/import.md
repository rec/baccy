# Import recs sessions

Use an offline folder copied from a card. With your [configuration](backup.md),
preview the import, then copy the sessions into `~/baccy/audio`.

```sh
baccy --config baccy.toml --dry-run import ~/pi-recordings/recs --copy
baccy --config baccy.toml import ~/pi-recordings/recs --copy
```

**Keep `--copy` to preserve the originals.** Omitting it moves finished
sessions and removes their verified originals. Unfinished sessions require
`--copy`.

baccy searches every level until it finds a session. For a single session
without a project in its header, add `--project NAME`. Matching sessions
are skipped. If a session conflicts, baccy leaves the source in place and
continues with the others.

Import works locally. To [publish](publish.md) imported recordings, run
`sync` when ready.
