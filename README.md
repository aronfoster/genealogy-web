# Genealogy web

A genealogy reader and compiler with separate public and family views. The
[installation guide](src/genealogy/installation/README.md) includes a complete
example that builds a public projection from invented records.

First-party software uses the [MIT license](LICENSE). The
[attribution record](src/genealogy/notices/ATTRIBUTION.txt) identifies the
bundled libraries, fonts and statistical data and their respective terms.

## Source fidelity

Preserve the supplied wording of source passages, names, titles, bylines,
captions and credits, including uncertainty, marked gaps and verse line breaks.
Keep normalized search forms, identity links and commentary separate. Preserve
the words when rendering layout and citation links. Label excerpts and editorial
cuts in visible passages without revealing hidden records or evidence. Any edited
version needs explicit authorization and its own label. Never replace an original
with a summary or a redaction.

Resolve false name matches in validation or reviewed metadata. For a genuine
restriction, withhold the affected material from that audience and respect
withdrawals. Test both the visible wording and the absence of private details
using invented examples.

## Browsing people and sources

Home, `/people` and `/api/people` start with the established family tree, including
spouses and adopted children. Use `scope=tree_possible` to include people with a
possible connection, `possible` for those people alone, `other` for people
classified as other people in records, or `all` for everyone visible. Other
does not establish that someone was unrelated. Possible connections are marked
on cards. Changing the scope
does not establish a relationship or change the underlying tree.

People API `scopes` entries give `value`, `label` and `count` for every choice,
including zero matches. Each count applies the submitted search before paging,
independently of the selected scope, in the current audience. Scopes overlap:
use the `all` count for the number of distinct matches. Only the explicit
`other` classification matches `scope=other`. Source `kinds` likewise count
title matches before type selection and retain the selected type at zero.

People support `sort=name_asc` (default), `name_desc`, `birth_asc`, `birth_desc`,
`death_asc` and `death_desc`. Year sorting uses the person's own accepted,
normalized dates with a Gregorian or unspecified calendar. Within a year, exact
dates precede approximate ones. Missing, conflicting, alternative, bounded,
raw-only and unsupported dates sort last in either direction. Year ties use
display name A–Z, then ID.

`/sources` and `/api/sources` support `sort=title_asc` (default) and `title_desc`.
The catalogue has no structured source date. Name and title sorts ignore case
and break ties by ascending ID in both directions.

The selected order applies to all matching rows in the current audience before
pagination. Combine `q` with `scope` for people or `kind` for sources. API responses
include `total`, numeric `next` and `previous` offsets and matching `next_url` and
`previous_url` links. Links retain explicit sorts; an omitted sort uses the default.
When there is no next or previous step, its offset and URL are null. Beyond the
last page, `previous` still steps back by 25 (to a minimum of zero).

## Choosing visibility at intake

Set `visibility` explicitly for each record. Apply existing decisions at their
approved scope. Check related records, `reader_description_visibility` and
`transcription_visibility` separately.

- `public`: approved information about confirmed deceased people and text
  specifically cleared for anonymous readers. A public story can credit a
  living author without opening their profile.
- `family`: the usual audience for family manuscripts, stories, photographs,
  living relatives and their relationships, subject to consent and restrictions.
  Check both endpoints of a relationship and everyone in an image.
- `unpublished`: an owner hold, unfinished research or a specific unresolved
  restriction. Record the affected material, reason, responsible person and
  release condition privately. Keep governance records such as consents private.
- `withheld`: preserve deliberate exclusions. Keep denials, withdrawals and
  retirement decisions in force.

Only `public` and `family` are reader audiences. A target audience supplies
neither permission nor editorial review. Only narratives with `story` metadata
wait for a story review receipt. Plain narratives and other eligible records
can appear at the next import, so clear them before setting a reader audience.
Cite the accepted source and record
only grants backed by actual authority for the particular use. Keep restricted
originals separate from eligible excerpts and derivatives. Compare both reader
versions against the source, including names, gaps, titles, bylines and captions.
Resolve a historical name shared with a living person with an exact reviewed
occurrence for each affected audience and field. Check that the private profile
and its links stay hidden.

### Upgrading content visibility

1. Install compatible validators, compilers and importers before introducing
   `unpublished` in the corpus. They accept legacy `admin` in all three visibility
   fields with the same restrictions as `unpublished`. The private `--story-status`
   report labels either hold `unpublished`. Account roles are unchanged.
2. Before importing new labels, have the operator use `genealogy db-migrate` to
   apply separately approved migrations through `010_unpublished_visibility.sql`.
   The new check accepts both spellings without changing existing rows or reader
   views. The combined updater verifies 010 before downtime for staged records
   with `visibility: unpublished`. It never applies migrations. Nested fields and
   private governance records do not use the constrained database column.
3. Run `genealogy validate CORPUS --legacy-visibility` privately. The last stderr
   line maps legacy record IDs to affected fields. It changes no files. Leave
   signed inputs intact. Even a spelling change in cited evidence can invalidate
   a story receipt. Review changed evidence and renew affected receipts only
   after approval. Rebuild both outputs and check exclusions and withdrawals.
4. For manual imports, regenerate the projection descriptor and have its new
   digest approved and pinned. The contract includes the changed entity schema,
   even when both reader documents are identical. The combined updater generates
   its descriptor during preparation.

**A failed preflight leaves pending withdrawals unapplied.** If the check cannot
verify 010, the current reader keeps serving the previous records. Resolve the
prerequisite, retry the update and verify the affected pages and direct URLs.
For urgent withdrawals on 009, keep legacy labels on staged records and publish
the withdrawal separately with compatible tooling.

Older validators and importers reject the new spelling. A software rollback
keeps the database and does not convert records. Leave the expanded check in
place and use compatible tools for subsequent imports. Never restore an older
corpus to undo a label change at the cost of later withdrawals.

## Projection compatibility

The compiler validates canonical schema version 1 and produces separate public
and family documents. The packaged projection schema defines the serving rows.
A private schema addition has no default renderer. The compiler derives supported
display fields after applying the audience, evidence and publication rules.

| Target profile | Output |
| --- | --- |
| `baseline-v1` | Original envelope and serving rows. Omit profile extensions and their exclusive catalog dependencies. |
| `profile-v1` | Declare both required capabilities, even with empty collections. Eligible current, cited assertions can supply a favorite color or a portrait. |

Both profiles enforce the deceased-only public audience. A living or possibly living
person with a public grant can appear only in an eligible family view. This deliberately
tightens the released producer's policy even for baseline-shaped output. Use the capable
producer for that input when staging rows for an older reader.

Use `genealogy projection-descriptor CORPUS OUTPUT --inputs INPUTS --projection-profile PROFILE --target-runtime COMMIT` to prepare the two document hashes, contract hash,
publication input identity and reader target for private review. The existing
`genealogy import` command accepts the approved bytes via `--descriptor`,
an independently pinned `--descriptor-sha256`, and the same profile and runtime.
It recompiles and verifies both documents before opening the import transaction.
A missing or inconsistent pin rejects the candidate. The baseline importer predates
this protocol. Use the capable importer when staging baseline-shaped output for
a released reader. Change required field types, meanings, or policy semantics
only through a new supported profile and an explicit migration. Install the
dual-reading software before enabling a new producer profile.

A portrait uses a cited `person.photo` assertion and a stripped RGB PNG
derivative. Apply the photograph policy below to portraits and story figures.
An eligible portrait is delivered from
`GENEALOGY_PORTRAIT_ROOT` by content digest through an audience-scoped route.
Keep that directory outside all static mounts. The route verifies current access
and the byte digest on each request. Profile-only sources and citations can be
marked `profile_only` so their catalog entries disappear when unsupported.
The thumbnail route serves the same verified derivative at its intrinsic aspect ratio.
A field's source links lead to its supporting citations in the same audience.
The original and its storage locator stay outside both serving projections.

## Photograph policy

Identify everyone visible, including people in the background. Hold a photograph
with unidentified subjects. A current accepted death assertion with supporting
evidence removes the need for a new depiction grant. An earlier living observation
is compatible when its validity ended strictly before an exact normalized
Gregorian death date. An unresolved living observation blocks public use.
An exact or before birth date over 110 years before the build year can preserve
an explicit public grant for that image. Age alone never supplies the waiver.
Living people require family access and an active grant scoped to the image,
in addition to normal record permissions. The most restrictive subject controls
a group. Honor existing audience limits, denials, expiry and withdrawals. Retiring
a decision cannot create a new permission. If a grant was retired in error,
review the original evidence and subsequent decisions, correct the retirement
at its original scope, and verify both audiences. Keep intentional retirements
in force. Never invent consent for a deceased person.

Ordinarily both source and derivative need permitted redistribution and a
documented license, permission or public domain basis. A collection owner who
accepts the risk of historical family photographs by unknown photographers
may classify those verified derivatives together. Set the following fields on
each eligible derivative in the private corpus.

- Set `portrait.historical_family_photo` to `"unknown_photographer"` and
  `rights_basis` to `"unknown"`. Set `redistribution` to `"permitted"` for
  that derivative only. Keep the chosen audience explicit.
- Credit the collection and any known provenance in `portrait.attribution`.
  State that the photographer is unknown. Preserve the original privately.
- Cite a cleared album or record image. A standalone family photograph can
  instead use a dedicated `record_image` source with both rights fields
  `"unknown"` and a safe locator. Mark both source and citation `profile_only`.
  Omit reader descriptions, locations and published transcriptions. This publishes
  descriptive metadata only. Story figures always require independent source
  and transcription clearance, even if the image is also a profile photo.

Never use the classification for identifiable third-party works, commercial
clippings, artwork, documents or scans. Review those separately. Story text,
transcriptions and download permissions remain independent.

For a credit correction or takedown, record the request privately, withdraw the
affected derivative, and check both audiences, direct and thumbnail URLs, source
listings and dependent stories. Keep the withdrawal in force through restore.
Only reinstate after resolving the claim and checking the new audience outputs.

## Illustrated stories

The `stories-v1` projection adds illustrated stories to the existing profile capabilities.
Readers can open the Stories catalogue or follow a link from any associated person.
The [invented workshop letter](tests/fixtures/stories/workshop-letter.json) targets
family readers and has no review receipt. Its [integration tests](tests/test_stories.py)
supply the invented people, permissions, page citation and photograph, then
compile, import and read it.

Follow [source fidelity](#source-fidelity) when preparing or rendering a story.
Keep a single canonical `narrative` with its existing ID, title, body, subjects and assertion
list. Linked claims must use explicit person endpoints listed in the story. Add `story` only to reader stories. List **every identified person** in the text,
photos and captions in `subjects`. A byline is a credit. Add the author to `subjects`
only when the story is about them. Keep uncertain readings in the text. Use `byline` and
`date_label` to preserve the author's wording or say what is unknown. Set `edition` to
`original`, `transcription` or `edited`. Keep the original document and editorial history
in the private archive.

| In the Markdown body | In the reader |
| --- | --- |
| Blank-line-separated paragraphs and `#` headings | Paragraphs and section headings under the story title |
| Lines beginning with `>` | Quoted letters or verse with line breaks preserved |
| `[[cit_…]]` | An internal source link labeled with the source title and page locator |
| `[[asn_…]]` | A link to the cited claim and its current research status |
| `[[ast_…]]` on a line of its own | Photograph at that position, with original caption, credit and page citation |

Use complete canonical IDs and at least one page citation in the body. Other Markdown links,
external images and HTML display as text. For each distinct image provide a `story.figures`
entry with `asset_id`, `citation_id`, descriptive `alt` and the original `caption`. The
citation and asset must belong to the same source. The asset uses the existing stripped PNG
derivative format with `portrait.depicted_people` and `portrait.attribution`. A group photograph
can illustrate a story without appearing as anyone's profile photo. Apply the same
photograph policy to each figure. Unidentified subjects or unresolved rights
belong in the private draft. Leave original scans outside the reader.

Choose the [intended audience at intake](#choosing-visibility-at-intake) and omit
`story.review` until approval. Keep the story `unpublished` until its references
are cleared for that audience. A broader visibility than a required reference can
fail validation of the entire corpus, even without a review receipt.
For publication, review the **entire**
record, source text, identifiers, image bytes, labels, captions, credit and audience, including
how the asset will appear on its source page and at its direct URL. The cited pages and
sources must independently qualify for that audience, including transcription permission
and permitted redistribution on a known rights basis. An ordinary page shared with a retired
profile claim can still support a story. A citation explicitly marked `profile_only` must
already be visible in the audience’s profile evidence. Living people need story-scoped
permission. Oral or family testimony also requires informant permission for the citation
and story. Withhold the whole story if a required item loses eligibility.

After editorial approval, confirm the narrative's visibility matches that audience in the
private proposal. A record with no matching receipt stays out of both serving views.
Run the following against the same validated corpus. The command prints the proposed
canonical record with its receipt for inspection in the private data change. Its input
file remains untouched. Use a distinct output file if redirecting stdout.

```sh
genealogy story-review CORPUS NARRATIVE_ID --audience family
```

`genealogy validate CORPUS` reports figure/source/depiction inconsistencies and a review
audience that differs from the record's visibility. Stronger privacy restrictions take effect
immediately. Compiling with `--projection-profile stories-v1` warns when reviewed stories
are withheld for that audience. Add `--story-status` for a private stderr report keyed by
narrative ID, including drafts, stale reviews and rights failures. Imports using this profile
also report stale and ineligible story counts for each audience. Keep the detailed report private.

For a private review without media, call `genealogy.publication.review_story_metadata(corpus,
inputs=inputs)` with `private-metadata` inputs. For each audience it checks all non-retired
stories whose effective visibility permits that audience. This excludes drafts without a
review receipt, stories with stale receipts and stories on hold. It returns public and
family documents marked `verification: metadata`. If an
expected story loses a required dependency, the entire review fails. For example, withdrawing
photo permission can withhold a story from serving and fail review. Apply withdrawals
immediately, independently of review success.

Active profile evidence can support a shared citation. The review keeps a portrait row only
if a story figure uses it or a visible `source.interpretation` names it as its subject,
including alternatives and history. Figures retain their markers, captions, credits and
citations. All assets are unavailable, with no hashes, hosted copies or profile photos.

The reviewer checks exact name occurrences before redaction. Independently check both
audiences against the same records, including eligible citation locations at their original
positions and the labels and attributions of removed portrait rows. The returned documents
alone cannot establish name policy compliance or produce a serving descriptor. Separately
validate the protected bytes and independently check both full projections before accepting
any images.

The digest detects edits to the story, referenced claims, cited pages, source records and figure assets.
It records the reviewed revision. Computing it is an editorial step after permission
is established. Keep drafts out of both serving views. A capable producer omits stories
and their exclusive derivatives when targeting either older profile. Existing narratives
retain their existing behavior. Select the new profile through the existing descriptor
and reader acceptance process.

The [synthetic album letter](tests/fixtures/stories/album-letter.json) shows three cited pages,
two photographs with a single shared caption, a clipping with a separately credited inset,
and three stanzas. Use an empty figure caption when there is no individual caption, then
transcribe the shared caption or page credit once in the body beside the figures. Preserve
an inset as a separately authorized derivative when it needs its own credit. The reader
displays figures in body order. The private asset manifest retains crop coordinates and
nesting. Person-to-person relationship claims can be linked when every person endpoint is
listed; record-persona endpoints are unsupported.

Story titles appear in the audience's catalogue and on associated person profiles. The
people and source search boxes do not index story prose. Story pages and protected
photos use private, no-store responses that vary by credentials. The archive requests
no search-engine indexing. Source links open the existing source page; the story adds
no original document download or external image URL.

## Updating a combined installation

For an existing Linux installation with the combined reader and PostgreSQL
schema, run `sh scripts/site.sh deploy` in a dedicated root-owned main clone.
The root-only sibling file `genealogy-site.json` supplies the installation paths and asset reader settings. The private operator clone supplies the input repository origin. The launcher
refreshes the public checkout, builds the installed software and validates
private assets and both projections before downtime. A complete local database
dump must succeed before import. No schema changes run.

A new reader release copies the optional public browser icon from
`src/genealogy/web/static/favicon-32.png` in the private checkout. Use a
32×32 PNG up to 64 KiB. Data-only updates and rollback retain the icon
installed with that reader. The artwork stays outside the software package.

Use `sh scripts/site.sh rollback` from the same clone to switch to the previous
reader offline or recover an interrupted switch. Both automatic startup recovery
and manual rollback keep the live database, including newer permission decisions.
After a completed rollback, another rollback stops with `No previous release`.
Use deploy to advance again. After an interrupted rollback, the first retry
restores the last working reader, which may be the newer one. The command
reports which reader is serving. Run rollback again to reach the older reader
if it is still available.

A data-only deploy keeps the prior distinct reader available. Keep both installed
releases and protect backups from web access. Older readers may omit newer features.

This path uses the existing systemd units, operator config and service guard.
It supersedes the release admission and enrollment instructions for this installation.
Use the private runbook for Cloud Shell access. The disposable test in
`tests/test_site_update.py` uses PostgreSQL 16, real reader processes, invented
data and local substitutes for service management and identity verification.

### Photograph delivery on an existing site

The site updater stages the photographs selected by either audience during
`projection-descriptor`. It checks the digest and PNG again, then installs
only those copies under `reader-portraits` in the release root. Keep that
directory reserved for the updater. The web service needs no access to the
archive. An explicit `GENEALOGY_PORTRAIT_ROOT` takes precedence over the
installed link. Check existing overrides before deploying.

New bytes arrive before import. After import the updater removes old files.
An interrupted import can leave unused copies on disk until the next update.
Neither the direct route nor the thumbnail route serves a file without an
authorized database row for that audience. Software rollback keeps the current
database and photo inventory. Older installations without the link may hide
images until the next compatible deploy.
