# baccy

Back up camera cards, recs sessions and directories to a Mac. Start with the
[installation guide](../README.md#first-backup) and [sample configuration](sample-config.toml).
From the checkout, with the virtual environment active, preview before copying.

```sh
baccy --config doc/sample-config.toml --dry-run backup
baccy --config doc/sample-config.toml backup
```

The sample writes to `~/baccy` and has no uploads. Both commands can contact
recorders over SSH. See [source selection](../README.md#choose-sources),
[automatic backups](../README.md#watch-and-install-on-macos) and
[restore and recovery](../README.md#backup-layout-and-recovery).
