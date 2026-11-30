# Remaining openLoop import work

## Execution boundary

Keep collection originals unchanged. Any move, copy, deletion, or conversion
must use a reviewed script run by the user. The agent must not execute it
against the collection. Preparation, import, and publication are separate steps.

## Import rules and saved decisions

- One session per known show date; numbered files are successive CD discs.
  Preserve numeric disc order, original names, paths, and non-numeric labels.
- Midnight is a synthetic unknown-time placeholder. Disc start times, gaps,
  timezone, and continuous show coverage remain unknown. Summed audio duration
  is not wall-clock show duration. Do not concatenate discs.
- Map `unknown/xx-05-02-1.Sd2f` and `unknown/xx-05-02-2.Sd2f` to discs 1 and 2
  of 2003-05-03, retaining original paths as provenance.
- Keep `openLoop-decisions.json`: the scripts and tests use it. It defers
  `source/2007/02/open loop!!!.wav` and confirms 2007-07-30 for
  `source/2007/08/30/2007-07-30 open loop.wav`.
- Ask only about unresolved dates. Investigate technical validity and possible
  duplicates from evidence, without asking the user to reconstruct old details.
- Exclude Finder metadata, shell scripts, editor locks, and the deleted
  Audacity projects. Do not delete or deduplicate originals based on names,
  sizes, or apparent source/target pairings.

## Next steps

1. Confirm `openLoop` as the project name, backup destinations, and which
   recordings may be public.
2. Review the existing proposal and preparation scripts. Preview grouped
   sessions and offline destinations:

   ```sh
   uv run python scripts/plan_openloop.py openLoop --sessions
   uv run python -m scripts.prepare_openloop openLoop openLoop-prepared
   ```

   Interactive date review uses `--interactive`; answers are saved immediately
   to `openLoop-decisions.json`. Noninteractive review does not write it.
3. Have the user prepare a small representative batch, then review its journals,
   import preview, upload targets, and listening page before the full batch.
   Preparation requires `--apply`; use an unwatched destination outside both
   the collection and live backup/source directories. It copies converted
   target WAVs unchanged and emits version-4 imported-session journals.
   It does not import or upload. The October 8 inventory estimated 74.34 GB
   for this batch; recheck space before copying.
4. Verify each selected disc maps to one imported recording and distinct remote
   listening file. Preserve date-and-disc basenames and check collisions after
   MP3 naming and URL normalization. Review public access before publication.
5. Separately investigate source-only files and unknown formats before planning
   conversion or later imports. Preserve macOS metadata when archiving originals.

Preparation rejects existing session destinations, malformed/truncated WAVs,
undeclared trailing bytes, and exactly 10,000,000 frames; WAVs shorter than ten
seconds are skipped. Partial staging is retained after failure. Resolve partial
output with a separately reviewed script before retrying. Preparation has not
been established as executed against the collection.

## Outstanding evidence

The October 8 inventory found 100 target WAVs paired by stem with source
`.Sd2f` files. Each WAV was 44 bytes larger; sample equivalence and decoding
were not verified. Another 21 `.Sd2f` files had no target WAV:

```text
2003/08/06/2003-08-06-3.Sd2f
2003/08/09/2003-08-09-1.Sd2f
2003/08/09/2003-08-09-2.Sd2f
2003/08/09/2003-08-09-3.Sd2f
2003/08/23/2003-08-23-2.Sd2f
2003/08/23/2003-08-23-3.Sd2f
2003/08/30/2003-08-30-1.Sd2f
2003/08/30/2003-08-30-2.Sd2f
2003/09/06/2003-09-06-1.Sd2f
2003/09/06/2003-09-06-2.Sd2f
2003/09/13/2003-09-13-1.Sd2f
2003/09/13/2003-09-13-2.Sd2f
2003/09/19/2003-09-19-1.Sd2f
2003/09/19/2003-09-19-2.Sd2f
2003/09/19/2003-09-19-3.Sd2f
2003/09/20/2003-09-20-1.Sd2f.not.Sd2f
2003/09/20/2003-09-20-2.Sd2f
2003/09/20/20030920-2.Sd2f
2003/11/18/2003-11-18-4.Sd2f
unknown/xx-05-02-1.Sd2f
unknown/xx-05-02-2.Sd2f
```

Source-only exports also included six WAVs, two AIFs, one AIFF, three MP3s,
two `.image` files, and extensionless `2003/02/22/030222-4`. Formats and
relationships remain unverified. The three sampled source WAV headers had no
descriptive metadata. `2002/03/02/02032-1.wav` declared exactly 10,000,000
frames; `2006/02/10/2006-02-10.wav` had 44 undeclared trailing bytes. Both
require technical investigation before import.
