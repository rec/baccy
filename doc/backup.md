# Make your first backup

Use Python 3.13 or later and uv. Keep the [reccy](https://github.com/rec/reccy)
checkout beside baccy. From the baccy directory, set up your environment and
copy the [sample configuration](sample-config.toml) to a new file.

```sh
uv sync
source .venv/bin/activate
cp -n doc/sample-config.toml baccy.toml
```

Connect a card. Preview the files, then copy them to `~/baccy`.

```sh
baccy --config baccy.toml --dry-run backup
baccy --config baccy.toml backup
```

The sample finds recs sessions and camera photos on removable volumes.
Automatic photo backups skip videos and sidecars. Both commands also look for
recorders over SSH. The sample has no upload rules.

## Add a folder

Append this to `baccy.toml`, replacing the path with your folder or mounted
share. Use a unique name and keep the source outside the backup directory.

```toml
[[sources]]
kind = "path"
name = "recordings"
path = "/Volumes/Recordings/recs"
```

Run the backup again. Recently modified files may be deferred for a minute.
[Check the backup](restore.md) before erasing the card.
