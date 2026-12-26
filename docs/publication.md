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

**If preparation fails, pending withdrawals do not take effect.** A tracker
reference in either audience stops the entire update before import. The
current reader keeps serving the previous records. Resolve the finding or
publish an urgent withdrawal separately. After import, verify the affected
pages and direct download links for both audiences.

* Compile both audiences with the intended publication inputs and build year.
  `compile` checks the selected audience; `projection-descriptor` and import
  check both. Recompile and import to check previously published records.
  The first failure reports the reason, audience and zero-based projection
  path. For example, `$.citations[2].locator` means the third citation in
  that audience's output. Unknown fields and keys use positions. Diagnostics
  omit record IDs, matched text and URLs.
* The compiler checks each projected string, including pasted HTTP and HTTPS
  addresses in plain text. It recognizes mixed-case schemes and escaped links
  within the decoding limit below. A question mark in `[Scan?](…)` or a
  `|` after a URL cannot hide its query. Parameters from separate links
  stay separate. The compiler also checks each exact HTTPS destination the
  reader links in a citation locator. These checks preserve supplied wording
  and link order and do not turn plain text into links.
* The check catches UUIDs labeled as document or attachment IDs, including
  `attachments[0][id]` and `documents[12].id`. It also stops external archive
  URLs like `/document/<UUID>` and `/documents/<UUID>` because the path
  alone cannot establish the source of the identifier.
* Within one query, `type`, `kind`, `entityType` or `resourceType` naming a
  document or attachment pairs with a complete UUID in `id`, `uuid` or `guid`.
  Order and intervening parameters do not matter. For example, both
  `type=attachment&id=…` and `id=…&return=/search?sort=date&type=attachment`
  trigger review. The query starts at the first `?` and ends before `#`.
  A later `?` can be part of a value. The check splits parameters at `&`
  and each pair at its first `=` before URL decoding. Whitespace ends a URL
  in text. Encode nested links so their `&` separators stay inside the value.
  The check also inspects bare queries, fragment routes and adjacent Markdown
  links separately. For a pasted HTTP(S) link or root-relative path in a
  parameter, it checks the inner query up to the next `?`, `#` or end of
  the URL. Unescaped `&` can be ambiguous and may trigger review.
* The same rule applies to a single `attachmentIds=…` assignment, an indexed
  key like `documents[0][ids]` and `type=attachment&ids=…`. A complete UUID
  at the start of **any** comma-separated item triggers review, including
  `123,<UUID>` and `missing,"<UUID>"`. Typographic dashes are normalized
  for comparison. A filename extension or `/view` after the UUID still
  triggers review; a longer alphanumeric identifier does not. Use `&` for
  parameters and commas for lists. Other delimiters are outside this check.
  `disposition=attachment` describes download behavior. A separate generic
  `id` in that URL can pass; an explicit `attachmentId` still stops publication
  or the redirect.
* The check inspects normalized copies, including invisible formatting and
  nested HTML and URL escapes. A fourth decoding pass that still changes the
  text stops compilation. In plain citation locators, the check recognizes
  register folio ranges (“Parish register, fos 104-105”) and measured extents
  (“Workshop papers, 3 linear feet, box 2”). Dotted references such as
  “MS 12, fos. 12-14” also pass. A dot or colon immediately followed by a
  number (`FOS.104`, `FOS:104`) triggers review. The undotted folio rule
  requires lowercase `register, fos` followed by a range. “Baptism Register,
  fos 104-105” still stops for review. The check scans the remaining text
  and preserves the entire locator. Ambiguous wording such as “linear
  descendant” or `gen-3` still requires private review, even in a URL.
  Withhold the material pending resolution. Any future exception needs review
  of the exact audience, record, field and value.
* Run `pytest tests/test_reader_content.py` with `TEST_DATABASE_URL` pointing
  to a disposable PostgreSQL cluster for the rendered tests. Website CI sets
  this automatically. The tests cover invented pages, API responses and
  download permissions. The reader checks short-lived download targets at
  request time. A displayed link can return 404 if the check blocks the
  redirect. Look for `Blocked asset redirect` and the reason in the application
  log; the warning omits the address and asset ID. A split gateway can
  independently deny an external redirect without this application warning.
* The approved-family `POST /api/feedback` success response still includes
  an internal issue key. The receipt client validates it and displays only
  the reference. Changing this contract requires a coordinated client and
  server update outside the projection and download checks.
* Check deployed public and approved-family views separately. Inspect source
  links, evidence, search results, messages, metadata, tooltips, accessible
  names, JSON and downloads. Verify the intended attribution and permissions.
  Inspect the actual files, including embedded text, metadata and images,
  before permitting redistribution. The projection scan cannot inspect external
  files or establish what a deployed installation serves.
