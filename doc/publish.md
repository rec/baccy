# Publish recordings

Add an upload rule to your [configuration](backup.md). This example sends
completed main mixes longer than two minutes to an SSH server. Replace the
address and install ffmpeg for MP3 conversion.

```toml
[[uploads]]
name = "mixes"
match = "main and duration > 120"
encoding = { format = "mp3", bitrate_kbps = 128 }
destination = "ssh:user@example.org:/srv/shows"
```

For S3, use a destination such as `s3:show-recordings/mixes` with your AWS
credentials. To keep the original format, use `encoding = { format = "source" }`.

**Check the selection before enabling automatic backups.** A live backup
or watcher can publish matching recordings already in the archive.
`main` prefers tracks named main or master. Otherwise it selects the
highest two channels on the device with the highest channel number.
Use explicit device and channel criteria if that could select the wrong mix.

## Check and send

```sh
baccy --config baccy.toml test
baccy --config baccy.toml --dry-run sync
baccy --config baccy.toml sync
```

`test` checks access. The preview lists candidates without checking the
remote files. The last command sends missing or changed recordings.
Run it again after remote deletion or an interrupted transfer.

To detect same-size replacements, add `--verify` to the live sync.
Reading remote files may incur transfer charges.
