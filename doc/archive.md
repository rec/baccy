# Archive a performance

Use offline files. Save a JSON contribution beside each host's material.
For example, put `recorder.json` beside the `first` and `second` session
directories. List the first session and baccy follows its continuations.

```json
{
  "version": 1, "host": "recs", "run": "evening",
  "files": [{"role": "session", "path": "first"}]
}
```

```sh
baccy archive create show recorder.json
baccy archive inspect show
baccy archive verify show
baccy archive restore show restored
```

Use new destinations outside the sessions. No configuration or running
service is needed. To include other hosts, append their JSON files to the
create command. Each host and run pair must be unique.

## Choose the inputs

Use relative paths below each JSON file. Keep linked sessions together.
Include the following as needed.

- `session` includes the index, journal and referenced media. List extra
  files separately. Preserve crashed sessions from a stationary copy.
  baccy reads version 3, 4 and 5 journals and unversioned imports. For
  other versions it saves the raw journal and reports incomplete coverage
  (exit 3). It cannot follow media or continuations from those events.
  Keep the original session until a reader understands that version.
- `score` includes a uFor TOML or JSON score, its relative score references
  and local assets. List selector targets as scores too. The host name is
  the library name. Use resolved scores and local media for offline replay.
- `asset` includes another input such as a sample, SFZ include or layout.
- `observation`, `capture` and `render` preserve reports, recorded outputs
  and reference renders. Keep native reports even when also supplying
  [playback timing](https://github.com/rec/ufor/blob/main/conformance/contribution.json).

Use `external` for labels of unavailable inputs. Providers are never run
and remote media is never downloaded. Review all inputs before sharing.
Original files can contain private paths, endpoints or credentials.

## Check the result

`inspect` reads the inventory. `verify` checks references, byte counts and
SHA-256 digests. Restore checks both the archive and the new copy.
Exit 3 means missing, external or partial material. Available evidence
is still saved. Exit 1 means an error such as a changed payload.

Open `restored/1/first/portable.toml` for a relocated indexed recording.
The original `recording.toml` remains alongside it. Each numbered directory
corresponds to one contribution in command order. Keep the whole tree
including `inventory.json` and the numbered JSON files.

Replay inputs still require a compatible host. File checks alone cannot
establish identical sound or prove broadcast delivery.
