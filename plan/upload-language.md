# Remaining publication work

Additive upload rules, restricted match expressions, source/FLAC/MP3 encoding,
SSH/S3 destinations, artifact identities, collision checks, and web-safe targets
are implemented. The remaining proposals are:

- Named destinations shared by rules, instead of repeated destination strings.
- Filename templates with a fixed vocabulary: project, session, device, track,
  channels, timestamp, rule, and extension. Preserve collision checks after
  web-safe normalization.
- Named access profiles, mapped to destination-specific permissions, including
  player-selected access. Missing or conflicting player policy must defer an
  artifact without granting broader access.
- Immutable recs session metadata for player identities, channel assignments,
  access-profile names, and actual device channel counts. Publication must not
  query a live player database. Currently `player` is always `None` and
  `has_player` is false; default main channels are inferred from recorded
  channels unless a main/master track is named.
- An explicit override for the default main device and channel selection.

Before removing the web-safe-path rollout check, verify deployed listings and
landing-page links against actual normalized remote targets. This is a manual
check, not a request to run a sync as part of documentation maintenance.
