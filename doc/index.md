# baccy

Back up camera cards, recs recordings and folders to your Mac. By default,
baccy keeps the files in `~/baccy`. You can also publish recordings to SSH or S3.

- [Make your first backup](backup.md)
- [Run automatic backups on macOS](watch.md)
- [Import sessions copied from a card](import.md)
- [Publish recordings and check uploads](publish.md)
- [Restore files from a backup](restore.md)
- [Archive a performance for offline use](archive.md)

From the checkout with the virtual environment active, preview a backup with
the [sample configuration](sample-config.toml).

```sh
baccy --config doc/sample-config.toml --dry-run backup
```
