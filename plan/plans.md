# Remaining work

## Backups

- Decide whether `stability_seconds` should require unchanged size and
  modification time across watch passes. It currently measures file age.
- Verify macOS login and reboot startup, recovery after a watcher crash,
  uninstall and a restore from the current backup.
- Check the 55 audio paths in `oderg in duo/2026/09/04/15-01-57` against
  `evidence/session-record-v3.jsonl` and the current journal before treating
  them as missing. The [original inventory](https://github.com/rec/baccy/blob/1cc2a35c5f87f75edaea90d85fc70f35fcdcb7cc/plan/missing-files.txt)
  uses pre-import paths in the evidence journal.

## Publication

- Verify deployed listings and listening-page links against normalized remote
  paths before retiring the rollout check.
- Support named destinations, explicit main device and channel selection,
  and filename templates. Check collisions after normalization. Limit fields
  to project, session, device, track, channels, timestamp, rule and extension.
- Capture player identities, channel assignments, device channel counts and
  access profiles in recs session metadata. Map profiles to destination
  permissions without consulting a live player database. Defer publication
  when a player's policy is missing or conflicting.

## openLoop import

Only the user runs reviewed scripts against the collection. Preserve originals,
macOS metadata and provenance. Keep preparation, import and publication separate.

1. Confirm the project name, backup destinations and public recordings. Review
   the planner (`python -m baccy.openloop.plan_openloop`) and preparer
   (`python -m baccy.openloop.prepare_openloop`) with the
   [saved dates](openLoop-decisions.json). Run from the baccy checkout or pass
   `--decisions` explicitly. Ask only about unresolved dates.
2. Preview one session per show date. Keep discs separate in numeric order.
   Assign the two `unknown/xx-05-02` discs to 2003-05-03. Treat midnight as
   unknown time. Do not infer show length from summed disc durations.
3. Check free space and prepare a small batch outside watched directories,
   the collection and the backup. Review journals and the import preview.
   Resolve partial output with a reviewed script before retrying.
4. Verify one recording and one distinct listening file per disc after MP3
   naming and URL normalization. Check page links and access before publishing
   or proceeding with the full batch.
5. Check sample equivalence for the 100 WAV/Sd2f pairs. Investigate the 21
   unpaired Sd2f files and other source-only formats separately. Check the
   10,000,000-frame declaration in `2002/03/02/02032-1.wav` and the 44 trailing
   bytes in `2006/02/10/2006-02-10.wav` before conversion or import.

## Additional work beyond the prompt

None.
