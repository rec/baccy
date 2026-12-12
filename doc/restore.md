# Restore files from a backup

With the default backup location, look in `~/baccy/audio` for projects and
`~/baccy/photo` for photos and other files grouped by source.

```sh
ls ~/baccy/audio
ls ~/baccy/photo
```

Copy a whole session directory to a new location so its journal stays
with the recordings. For example, replace this path with your session
and choose a destination that does not yet exist.

```sh
cp -R ~/baccy/audio/show/2026/10/16/22-59-51 ~/restored-show
```

Open the restored files and check the tracks and durations before erasing
a card. If the backup reported deferred files, let recording finish and
[run another backup](backup.md). Check any conflicts before retrying.

Deleting a source file leaves its backup in place. Changes from the same
source replace the previous copy. Keep a separate archive for older versions.
