# baccy review, 12 December 2026

[Original findings and reproduction steps](https://github.com/rec/baccy/blob/a51dbf176a362a406a0d00da02dd076f8f535d8b/plan/issues.md)
for `6129004`. The table maps all 39 findings to the changes on main.

| Findings | Resolution | Change |
| --- | --- | --- |
| 1, 5 | Verify complete sessions before moving, claim the source before cleanup, reject links and open media through checked directories. | `1478d26`, `dda03a2` |
| 2, 25 | Check archive revisions and ownership across cards, Pis and imports. Identical audio does not transfer ownership. | `a6d0f0d`, `af409c4` |
| 3, 4, 11, 24 | Key derivatives by content, track the latest target, include rendered page bytes and verify repairs before recording success. | `dda03a2` |
| 6, 26 | Recheck both S3 revisions before conditional deletion. Upload SSH replacements to unique temporary names. | `b7cc1b0` |
| 7, 8, 21 | Stage journal snapshots, recover interrupted event boundaries and close temporary descriptors on failure. | `a6d0f0d` |
| 9, 20, 30 | Run reconciliation on request, interrupt lock waits, separate polling schedules and scope notifications to scanned sources. | `256c074`, `542d4cf`, `dc32406` |
| 10, 29 | Check collisions across the project, defer partial indexes and report incomplete inventories. | `dda03a2`, `b7cc1b0` |
| 12, 35 | Read stored audio lengths, handle legacy stream names and canonical escapes, and build reccy as a noneditable dependency. | `142f3ce` |
| 13, 14, 15 | Report inaccessible directories, consult journals independently of filters and constrain volume selections to their mount. | `af409c4`, `989d297` |
| 16, 17 | Check journal revisions before repair and publish prepared sessions in one rename. | `142f3ce` |
| 18, 19, 22 | Expire transient discovery failures, bound probes and contain malformed listings and incompatible expressions. | `989d297` |
| 23, 27, 28 | Serialize service installation and rollback. Persist absolute configuration paths and reject missing files. | `ef97e7e` |
| 31, 32 | Cache one digest per current source revision and stream network inventory from disk. | `dda03a2`, `542d4cf` |
| 33, 34 | Share copy decisions, digest reading, transport, S3 and MP3 naming. Clarify lock, destination check and audio names. | `a6d0f0d`, `256c074`, `989d297`, `b7cc1b0`, `142f3ce` |
| 36–39 | Correct examples, network behavior, publishing, restore paths and recovery instructions. | [README](../README.md), [quick start](../doc/index.md) |

## Verification boundaries

Local tests use synthetic files, recorder fixtures and simulated transports.
The 16,385-entry network test used 81 MiB peak resident memory including pytest.
A separate two-pass regression checked that unchanged revisions cause no second
hash reads above the previous cache limit. Live SSH, S3, launchd, removable
media and production CPU usage were not exercised.
