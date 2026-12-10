# Genealogy web

A genealogy reader and compiler with separate public and family views. The
[installation guide](src/genealogy/installation/README.md) includes a complete
example that builds a public projection from invented records.

First-party software uses the [MIT license](LICENSE). The
[attribution record](src/genealogy/notices/ATTRIBUTION.txt) identifies the
bundled libraries, fonts and statistical data and their respective terms.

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
derivative. Both source and derivative need suitable rights, and every identified
subject needs a current scoped grant. An eligible portrait is delivered from
`GENEALOGY_PORTRAIT_ROOT` by content digest through an audience-scoped route.
Keep that directory outside all static mounts. The route verifies current access
and the byte digest on each request. Profile-only sources and citations can be
marked `profile_only` so their catalog entries disappear when unsupported.
The thumbnail route serves the same verified derivative at its intrinsic aspect ratio.
A field's source links lead to its supporting citations in the same audience.
The original and its storage locator stay outside both serving projections.

## Illustrated stories

The `stories-v1` projection adds illustrated stories to the existing profile capabilities.
Readers can open the Stories catalogue or follow a link from any associated person.
The [invented workshop letter](tests/fixtures/stories/workshop-letter.json) is an admin-only
authoring example. Its [integration tests](tests/test_stories.py) supply the invented people,
permissions, page citation and photograph, then compile, import and read it.

Keep a single canonical `narrative` with its existing ID, title, body, subjects and assertion
list. Linked claims must use explicit person endpoints listed in the story. Add `story` only to reader stories. List **every identified person** in the text, byline,
photos and captions in `subjects`. Keep uncertain readings in the text. Use `byline` and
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
can illustrate a story without appearing as anyone's profile photo. Every depicted person
needs an active grant scoped to the derivative. Unidentified subjects or unresolved rights
belong in the private draft. Leave original scans outside the reader.

Start at `visibility: admin` with no `story.review`. For publication, review the **entire**
record, source text, identifiers, image bytes, labels, captions, credit and audience, including
how the asset will appear on its source page and at its direct URL. The cited pages and
sources must independently qualify for that audience, including transcription permission
and permitted redistribution on a known rights basis. Living people need story-scoped
permission. Oral or family testimony also requires informant permission for the citation
and story. Withhold the whole story if a required item loses eligibility.

After approval, set the agreed visibility. Record the reviewed audience and digest using
the installed producer against the canonical records, then write the narrative with
`genealogy.model.write_record`. For example, with `row` the reviewed narrative and `indexed`
the dictionary of canonical records keyed by ID:

```python
from genealogy.stories import review_digest

audience = "family"
row["visibility"] = audience
row["story"]["review"] = {
    "audience": audience,
    "sha256": review_digest(row, audience, indexed),
}
```

The digest detects edits to the story, referenced claims, cited pages, source records and figure assets.
It records the reviewed revision. Computing it is an editorial step after permission
is established. Keep drafts out of both serving views. A capable producer omits stories
and their exclusive derivatives when targeting either older profile. Existing narratives
retain their existing behavior. Select the new profile through the existing descriptor
and reader acceptance process.
