# Publishing evidence for readers

For each audience, give readers enough information to find the evidence and
understand what was inspected. For example, “Workshop register, volume 2,
page 7; transcribed from a supplied scan” distinguishes a scan from the
physical volume. Link to a permitted original when available. For testimony
or notes, identify the kind of evidence and its limits. Attribute reported
inspection to the earlier researcher. Never infer an archive or custody history.

Keep Linear and YouTrack links, tracker names, ticket keys (including `GEN-42`),
attachment IDs and document filenames
out of reader fields. Check citation `locator`, `locations` and `transcription`,
asset `label`, source titles and descriptions, assertions, narrative text,
captions, credits and accessibility text. Preserve original wording and internal
locators in private administrative evidence, such as an unpublished citation or
resolved research question with references to the affected records. Keep an
original transcription restricted when needed. Follow [source fidelity](../README.md#source-fidelity)
for excerpts and editorial descriptions. Withhold restricted material until
reviewed; never strip matches from supplied text.

## Checks before publication

* Compile both audiences with the intended publication inputs and build year.
  `compile` checks the selected audience; `projection-descriptor` and import
  check both. A match stops compilation without printing the offending value.
  Checks normalize a temporary copy and reject deeply nested encodings that
  still change on the fourth decoding pass. Review ambiguous terms such as
  “linear descendant” privately. Any future
  exception needs review of the exact field and value; avoid broad exclusions.
* Run `pytest tests/test_reader_content.py` with `TEST_DATABASE_URL` pointing
  to a disposable PostgreSQL cluster for the rendered tests. Website CI sets
  this automatically. The tests cover invented pages, API responses and
  download permissions. The reader also rejects tracker redirect targets.
* Check deployed public and approved-family views separately. Inspect source
  links, evidence, search results, messages, metadata, tooltips, accessible
  names, JSON and downloads. Verify the intended attribution and permissions.
  Inspect the actual files, including embedded text, metadata and images,
  before permitting redistribution. The projection scan cannot inspect external
  files or establish what a deployed installation serves.
