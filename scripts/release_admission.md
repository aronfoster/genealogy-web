# Off-host release admission

Run this controller only in an isolated, previously trusted installation.
The serving host, candidate checkout, GitHub workflows and PR authors must have
no access to the signing service or write access to its trust state. The adapter
uses the installed split registration command, including its normal arguments,
owner approval, recovery proof, validation, locking and immutable delivery.
Use the verified `release_tools admit` role below for propose and issue.
Only its isolated installation may have access to the signing identity. Keep the
existing separate owner approval command. Enforce that separation outside
Python before enabling issuance. Installing this script alone changes no
existing service, key permissions or live policy. This describes the off-host
split adapter only. **For the current installation the README's `site.sh`
deployment and rollback instructions take precedence over this document
and conflicting Packet C requirements.** This adapter is not a prerequisite
for that path.

## Independent inputs

Maintain `/etc/genealogy/accepted-release.json` outside candidate, staging and
registration writers. Use the existing private file permissions and strict
JSON reader. Update it under the issuer lock from authenticated installation
evidence after acceptance. Never initialize these pins from the proposed
branch tips. Restore requires an independently current register.

* Bind `installation`, `predecessor`, `accepted_recovery` (a commit and tree
  pair), and `reviewer` (hex Ed25519 public key of the independent review
  authority). Use distinct owner, reviewer, issuer and recovery identities.
  See [hex encodings](#hex-encodings).
* For `software` and `data` store the numeric repository `id`, `full_name`,
  numeric `owner_id`, accepted `commit` and allowed `profiles`. Each profile
  is the digest returned by `profile(entry)` for a previously audited route.
  Approve the complete PR and push matrices in advance, including all required
  workflow IDs, paths, Git blobs, immutable transitive action pins, referenced
  workflows, jobs and ordered step outcomes. Review the content of each blob
  and the pinned dependencies independently. Do not learn expected results
  from the run being authorized. Explicitly inactive jobs use JSON null.
  Audit all selectable routes. Remove obsolete profiles when trust changes.

### Hex encodings

Write lowercase hex without spaces. Commit and tree IDs (40 characters) and
policy and check digests (64) are refused in any other form. Ed25519 public
keys (32 bytes), signatures (64 bytes) and `recovery_issuer` (the SHA-256 of
a public key) are decoded first, so uppercase digits and ASCII whitespace
between bytes also work. Prefixes, other separators and incomplete bytes stop
verification, as does a wrong length for `reviewer` or a signature. This
adapter does not check the length of `owner_key`, `issuer_key` or
`recovery_issuer`. Confirm those when enrolling them. Key separation compares
decoded bytes. Elsewhere the text matters: the enrolled and registered
`reviewer` must match exactly, and digests and signed decisions cover the
text as supplied. Never respell a value after it has been bound.

## Before merging

In both repositories, use **Create a merge commit**. Squash and rebase
merges cannot supply the two parents this verifier requires. The owner
can disable those options in repository settings if desired.

### Parallel verification (Packet C revision 7)

A clean owner merge on newer main can pass automatically. Branch movement alone requires
no rebase, repeat review or second merge approval. Keep the reviewed
head and target unchanged. Conflicts, unexpected edits and material
interactions outside the approved scope require focused review.
No approval can waive a failed check or replace missing evidence.

The reviewer and controller share `release_integration.history_plan`.
The controller checks both plans before executing either. Use Git 2.38
or newer and a trusted fixed PATH. Preserve the
v1 payload as `entry.original` and keep the planned push descriptions
as `entry.original_pushes`. Keep the original checks and signature.
Supply the actual push attempts separately in `entry.pushes`.

Each source in the **independent register** also needs `objects` (absolute
object directory of a complete trusted mirror), `qualification` and its
`policy_sha256` (`release_integration.digest(qualification)`). Keep the
mirror, alternates and register independently protected and current.
Never derive these settings from the request. The qualification object contains:

* `classifier`: `exact-paths-v1`. Pin the implementation in the tool manifest.
* `dependencies_sha256`: digest of the audited dependency index, including
  workflow and action dependencies. `final_checks`: a nonempty list of distinct
  SHA-256 check definitions for the selected candidate, even for unchanged sources.
* `reviews`: current authorizations keyed by `digest(entry.original)`. Each
  contains `paths` (all changed files), `dependencies` (complete input paths
  or directories), `matrix` (approved `checks` and `pushes` without run or
  attempt IDs) and `equivalents` (list of zero-based PR/push index pairs).
  Optional `parallel` supplies a separate `matrix` and `equivalents` for
  integration on a later parent. Approve both profiles independently. Declare
  equivalence only for identical work, inputs and execution conditions.

The independent authority must resolve all dependencies and material
interactions, including semantic and cross-source dependencies, before
listing a review. Omit ambiguous or revoked entries. Empty dependency lists
assert independence. Git replay compares the complete old/new object IDs,
modes and names of both changes. Only regular files qualify. Intervening
writes to reviewed paths or dependencies in either direction stop admission.
The classifier cannot infer undeclared dependencies. Keep a change blocked
when this conservative policy cannot establish eligibility.

Dependencies are literal, case-sensitive paths. Entries containing `*`, `?`
or `[` stop the check. For a file with such a name, list its directory.
`before` reports `absent_dependencies`: entries that name no file or directory
in the base or result of the reviewed or current merge. A planned or already
deleted path is valid, so this list does not stop the command. Before merging,
the independent authority must confirm that every listed path is intentional,
or correct the register and repeat `before`. An empty list does not prove
completeness: a wrong name that exists, or an omitted dependency, is not
detected. `after` and admission do not repeat this report.

**Overlapping edits.** A clean Git merge can still change the reviewed
file delta. For example, two topics editing separate lines of the same
README change the old and new blob IDs. The same applies to concurrent
edits in publication or story code. While the PR is open, refresh the
affected change against current main, run all required checks, review the
interaction and prepare a new independent capture and authorization.
Retain the superseded evidence privately. For a disjoint, independently
covered advance keep the original capture. After merge, missing or
inapplicable evidence blocks issuance; follow the recovery section below.

**Outstanding reviews across acceptance.** If A and B were reviewed on X
and A is accepted before B merges, the new source `accepted` and register
`commit` are both A. Only B belongs in the new source history. At the
independently authenticated register transition preserve the following
under `qualification.retained`:

* `outstanding`: exact `digest(entry.original)` values for still-authorized
  reviews that predate the new anchor. Keep each in current `reviews` too.
* `merges`: the contiguous oldest-first suffix from the oldest outstanding
  tested base through the new anchor. Each row holds the `change` from
  the immutable accepted decision and `dependencies` from its approved
  scope. Preserve the original signed reviews, Git objects and full sealed
  evidence privately. Never accept a candidate-supplied prefix.

Replay checks the retained signatures, ordered parents, both trees and
paths. Previously accepted changes supply interaction context only. Their
sealed checks are not dispatched again. The current anchor stays in force.
Prune obsolete outstanding IDs and unused history under the same controlled
transition; omit `retained` entirely when empty. A missing link, unavailable
key or object, incomplete dependency scope, or register over 4 MiB blocks
this path. The adapter does not write the register or authorize its advance.

**Skipped metadata events.** A later run supersedes a selected validation
unless an authenticated, independent event and workflow capture establishes
an inactive PR edit. Preserve it under `qualification.notices`, keyed by
the decimal run ID, with `review` (original payload digest), `attempt`,
`event` (`pull_request`), `action` (`edited`), `changes` (complete nonempty
list of changed fields limited to `title` and `body`), `workflow` (numeric
ID) and `blob` (independently verified executing workflow blob). Verify
the edit and exact workflow against the reviewed head and base at capture.
Authorize this exception only for audited definitions that skip every job
on such edits. Admission checks the repository, head, workflow, run and
attempt and requires the entire expected job set skipped with no steps or
runner. Push and target events never qualify for this exception. GitHub
run titles carry no authority. The runs endpoint alone omits the edit
details and executing blob. Without independent evidence keep issuance
blocked, including for historical runs.

### Independent execution and binding

Only the controller needs `runner_socket` (protected absolute Unix socket)
and `runner_uid` (positive Linux peer UID) per source in the register. Use
a dedicated, authenticated executor isolated from signing and candidate
writers. The client checks peer credentials before sending one JSON object
and closing the write side. The service must authenticate its client,
resolve pinned definitions and exact checkouts, and return one strict JSON
object followed by EOF (up to 4 MiB).

The client shares a 120-second monotonic deadline across a qualification,
including both repositories and all current lookups. Connect, send and each
receive use the remaining time. Slow responses cannot reset it. Wrap the
controller's entire guarded validation in `release_qualification.runner_budget()`
to share that deadline across authorization and the sources recheck.
Elapsed non-socket work counts against the budget, but the client cannot
interrupt Git, GitHub calls or remote work. The service must enforce its own
execution limit and close promptly. Bound other subprocesses independently.

If a wait times out, the proposal stops. Confirm the runner has
finished, then repeat the proposal with the same inputs so the runner can
reuse current evidence. Never treat a timeout as success or start new work
on a reserved retry. See `release_qualification.runner`.

* `operation: execute` requests uncovered work or reuse of current evidence
  for identical inputs. `operation: current` only reads the latest result.
  The `request` includes repository, commit, tree, policy and check digest,
  plus parent and profile for integration or candidate digest for final work.
  Resolve the candidate from the trusted installation, enrollment, authority
  and selected sources. Never transfer private inputs to public workflows.
* Return exactly `request`, `run`, `attempt`, `conclusion`. Only the identical
  request with positive current IDs and `success` qualifies. A queued,
  missing or superseded result must never return an older success. The service
  is an external prerequisite. No local command or candidate receipt fallback
  exists.

**Reservation guard.** The external controller and runner must serialize
reservations and updates to runner evidence. For initial issuance and every
reserved retry, keep the current result stable for each integration and
final check in both sources from the start of guarded validation until the
controller durably records or confirms the reservation. This applies to
every writer, including those that queue new attempts, publish results or
invalidate evidence. Keep `current` reads available throughout and return
the latest state. The adapter compares responses but cannot prevent a
change after its last lookup.

Keep the full `request.admission` private. It contains the enrollment digest,
candidate digest and both decisions, including original evidence, integrated
trees, push jobs, equivalences and execution receipts. The controller compares
the canonical decision again at authorization and in the `sources` guard.
Reserved retries use current lookups only. Once `authorize` starts, that
controller instance can only look up runner evidence, including in nested
`sources` calls and after a failed authorization. Use a new instance for a
new proposal. Any changed decision requires a fresh proposal and owner
approval. The policy digest covers the entire
qualification object. Even adding an unrelated review requires checks bound
to the new digest. Defer routine register edits between proposal and issuance.
Apply revocations immediately. Older approvals containing only the enrollment hash fail.
Preserve immutable sealed records. No seal or enrollment is created here.

### Disposable reservation rehearsal

`scripts/release_rehearsal.py` is a single-slot reference for synthetic
tests only. Keep it outside the installed tool manifest. From a disposable
checkout with the locked dev dependencies, run:

```sh
.venv/bin/pytest -q tests/test_release_integration.py -k 'guarded_rehearsal or runner_deadline'
```

The fixture seeds an isolated Unix socket reader with synthetic receipts.
All queue, publish and invalidate transitions use `update` on one local
SQLite index for both sources. `BEGIN IMMEDIATE` excludes competing writers
while independent `current` connections read committed state. On contention
stop and retry the complete operation; never discard an invalidation or fall
back to cached success. An invalidated attempt cannot be republished.

The controller takes the index writer reservation first, then opens its
separate private ledger. Initial and reserved attempts authorize and recheck
sources on one fresh adapter instance. A failed authorization stops there.
The index stays locked through the synchronous ledger commit and synthetic
seal. Interrupting seal creation leaves a reservation. Retry with the exact
same approval: an unsealed slot repeats validation using current reads only;
a sealed slot returns the stored bytes without calling admission or sealing
again. A different envelope stops. Never reset a slot to recover a failure.

This assumes trusted local storage and cooperating writers. Do not give the
runner ledger access. The fixture supplies no production service, key,
delivery path, crash recovery for external signing effects or isolation
boundary. The installed controller and executor still need independent
verification below. Keep issuance disabled.

## Recording and verifying a change

1. While the PR is open, the independent review authority calls
   `review_payload(api, source, entry)` with an authenticated repository-scoped
   GitHub REST reader. Supply the reviewed profile and selected checks with
   exact run and attempt numbers. Preserve the canonical bytes privately.
   After independent review of that exact change, sign
   `DOMAIN + encode(payload)` and store the hex signature in the entry.
   GitHub may discard the PR association after merge. Preserve the signed
   entry before closing the PR. A closed PR cannot supply a new capture.
2. Add the actual merge SHA and push checks to the entry. Populate the
   trusted enrollment's `admission` object **before staging**, since the
   independent recovery proof binds enrollment. Include `reviewer`,
   `accepted_recovery` and both source objects. Each source carries `id`,
   `full_name`, `owner` (login), `owner_id`, `accepted` and ordered `merges`
   from the accepted commit, empty only for an unchanged revision.
   Each merge has `pull`, `commit`, `signature`, `original`, `original_pushes`,
   `checks` and `pushes`.
   The disposable example in tests/test_release_admission.py constructs
   these objects for two consecutive merges per repository.
3. Propose, review the exact release request and obtain the owner's signature.
   Issue through the isolated adapter. It rechecks the chain inside the
   reservation guard and on a reserved retry. A sealed retry retains its
   immutable evidence. GitHub unavailability blocks fresh admission.
   It has no effect on live permissions.

This check never updates the installed register, grants access, acknowledges
a withdrawal or authorizes a deployment. Keep the authenticated policy
command, deployment approval, backup, recovery proof and final locked
activation checks. Rehearse with the installation's real controller and
disposable keys before enabling a signing service.

## Recovering from an inadmissible merge

Stop new releases from the affected history. Keep the serving generation
and live restrictions in place. If both histories are valid and only the
tip advanced before reservation, include the intervening merges and their
checks, restage against the new tips and obtain fresh owner approval.

1. Preserve the affected refs and evidence privately. The independent
   reviewer and owner should inspect every intervening commit and the full
   diff from the last authenticated installation to the current tip.
   If a signed capture was misplaced, recover the original from trusted
   storage and revalidate the entire chain. Never recreate it after merge.
2. If evidence cannot be recovered, a revert or later merge still leaves
   the gap in history. Keep issuance blocked. This adapter has no exception
   for advancing the accepted commit by hand. A diff review alone cannot
   authorize a new starting point.
3. One recovery option requires **separate, explicit owner approval for
   rewriting shared history**. Preserve a verified backup, coordinate a
   merge freeze and have the owner restore `main` to the last accepted
   commit after verifying its tree against installation evidence. Stop
   if the tip changed during recovery. Reapply the intended changes via
   fresh PRs with complete review, capture, two-parent merges and push
   checks. If rewriting is unacceptable, leave admission blocked pending
   an independently reviewed recovery plan.
4. Run the normal proposal, signing, deployment approval and installation
   checks. Only after authenticated installation acceptance may the trusted
   operator advance the affected `commit` in
   `/etc/genealogy/accepted-release.json` under the issuer lock. Retain
   the verified tree with the installation evidence. The repository anchor
   stores a commit ID, while `accepted_recovery` stores a commit and tree.

## Separate review and owner installations

These two roles run independently without registration or a private checkout.
Use different protected Linux environments. Neither gets an issuance key.
The reviewer uses a trusted read-only `gh` on a fixed PATH. The owner uses
only a separate approval key. Neither reads site settings. Keep inputs and
outputs in private directories outside both checkouts and the installation.

Install the locked dependencies and reviewed non-editable public wheel in
each dedicated environment. Install `release_tools.py` and
`resume_asset_delivery.py` in its site-packages as trusted bootstrap code.
The latter supplies only the existing verified loader. Never run archive
setup for this procedure. Independently authenticate both bootstrap files,
interpreter, startup files, caches and dependencies before invocation.
Keep the installation and ancestors immutable to candidates and the site.
Changing the shared loader changes its digest for future installations.

Copy only the selected row of .py files to a separate absolute directory
`TOOLS` outside the import path, owned by root or the operator, with no
group or other writes. Preserve this order for the manifest.

| Role | Files |
| --- | --- |
| review, admit | operation_files.py release_documents.py operator_settings.py release_admission.py release_review.py release_integration.py release_qualification.py |
| approve | operation_files.py release_documents.py asset_transfer.py release_owner.py |

Derive independent pins from approved reference artifacts, never from
the proposed installation. In Bash set `FILES` to the space-separated row
above and `REFERENCE_PACKAGE` to the unpacked wheel's genealogy directory.

```bash
set -euo pipefail
export LC_ALL=C
TOOLS_SHA256=$(cd scripts && sha256sum $FILES | sha256sum | cut -d' ' -f1)
PACKAGE_SHA256=$(
  cd "$REFERENCE_PACKAGE"
  find . -type f ! -path '*/__pycache__/*' -printf '%P\0' |
    sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
)
```

Use the trusted environment's absolute `PYTHON` outside the checkout.
For review define this shell function with the review pins.

```sh
release_review() {
  "$PYTHON" -I -B -m release_tools review "$TOOLS" "$TOOLS_SHA256" "$PACKAGE_SHA256" "$@"
}
```

On the separate owner machine use the approve pins. Independently inspect
the entire canonical request, including the admission evidence, then bind
its exact SHA-256 including the final newline. Use the lowercase hex
digest printed by `sha256sum`. Only after explicit approval
use the following command with private files owned by the operator (0600).

```sh
"$PYTHON" -I -B -m release_tools approve "$TOOLS" "$TOOLS_SHA256" "$PACKAGE_SHA256" \
  --request "$REQUEST" --reviewed-sha256 "$REVIEWED_SHA256" \
  --owner-key "$OWNER_KEY" --approval "$APPROVAL"
```

An identical retry is safe. A conflicting output stops the command.
This produces the registration owner envelope only. The controller must
still independently verify the request, signature, enrollment and evidence.

## Remaining installation dependencies

* **Isolated controller.** Use the same verified launcher on a separate
  machine with the `admit` role and the registration arguments after the
  two digests. Propose and issue still import
  split_registration.Controller and its CLI. Staging (split_staging)
  and registration need candidate, check_split_projection, record_ci,
  publication_process, private_assets, provisioning.core, split_proof,
  split_records, split_compatibility, split_slots and updater_bootstrap.
  Compatibility reaches split_gateway and backup. Registration uses
  split_issuer for evidence collection and sealing, split_receipts for
  registration and verification, and split_bundle for signed delivery.
  The bundle also imports deploy. Keep all signing access confined to the
  approved off-host admission process, including during retries. Before
  enabling issuance, independently verify that the installed controller
  carries the full decision and `authority` in the signed request, calls
  `authorize` before any `sources` call when issuing or retrying, stops if it
  fails, and rechecks `sources` under its reservation guard on the
  same instance, including reserved retries. For a sealed retry, the
  controller must reuse the immutable seal without repeating admission.
  The adapter cannot identify sealed state; `authorize` always requires
  current evidence. Keep issuance disabled until the actual controller,
  [runner coordination under the reservation guard](#independent-execution-and-binding),
  service isolation and retry behavior are proven.
* **Host admin.** split_update receives via split_bundle and checks
  split_receipts, split_policy and split_slots. It still needs backup,
  deploy, provisioning.core and an accepted admin package with canonical
  serialization and strict JSON. Slot helpers also import the updater
  and projection checks. Use verification keys only. The serving reader
  needs neither this toolchain nor access to protected installation files.

Keep existing copies until pinned adoption and restore are independently
proven. Installed command tests cannot establish release eligibility.

## Read-only review command

Use a trusted off-host reader with the review installation above, a trusted GitHub CLI authenticated for read-only access to the
selected repository on github.com, and private input and output files.
**Never run from a checkout under review.** Treat any error as a stop.
The reader needs no signing keys. Set `REGISTER` in the trusted operator
environment to the normalized absolute path of the independently authenticated,
current register. Keep this choice outside the request and candidate control.
Path validation alone cannot establish authenticity. Use the installed
path validator and protected release document reader (0600, strict JSON,
up to 4 MiB).
The API host stays pinned to github.com.

Prepare a private JSON request with these fields.

* `source` is the source object above with only the previous merges from
  the accepted commit through current `main`. `entry` is the proposed next
  merge, initially with `pull`, `checks` and `pushes`. Omit `commit` until after the merge. Use the complete
  preapproved check descriptions for both lanes. Include actual `run`
  and `attempt` on PR checks. Omit those two fields on future pushes.
* Pin `base`, `head`, `test_merge` and `tree` to full Git IDs from the
  reviewed checkout. Inspect the actual checkout log and tested objects
  for each required workflow. The REST association alone does not attest
  to what a job executed. Reconcile trusted base-only workflows separately.

Use data in place of software for the records source.

```sh
umask 077
release_review prepare software request.json --register "$REGISTER" > unsigned.json
```

This dry run checks history, the approved route and current PR. The
reviewer independently checks the exact change and confirms that decoded
`message_hex` equals `DOMAIN + encode(payload)`. Only the separate review
authority signs those bytes while the PR remains open. Preserve the payload
in `entry.original`, planned pushes in `entry.original_pushes` and hex
signature in `entry.signature`. Confirm the independent authority has
included the review and dependency scope in the current register.

The `before` check always requires the current PR test merge in the trusted
mirror, even when `main` has not moved. Set `test_merge` to that commit.
If `main` advanced, include all intervening entries in `source.merges`.
Retain the original `base`, `head`, `tree` and signed payload. A changed head
needs fresh review.

GitHub may show the reviewed base or current `main` on the PR and workflow
run links. Any other base stops the check, even a verified commit between
those two. This is deliberate. Refetch until GitHub shows an accepted value.
If it does not, leave the PR unmerged, refresh it against current `main` and
prepare a new capture and authorization. That capture also requires GitHub
to show current `main` as the base. If such a base appears only after the
merge, issuance stays blocked while GitHub reports it. Never edit the
evidence or the register to match.

Check the test merge's ordered parents against current `main`
and the reviewed head. GitHub can briefly serve a stale test merge. If so,
stop and fetch again until the parents match, then refresh the mirror and
request. Run `release_review before software request.json --register "$REGISTER"`
immediately before the separately authorized owner merge.

`before` reports `planned_pushes` from the selected trusted matrix. Keep
`entry.original_pushes` unchanged. After merge, add `entry.commit` and
replace `entry.pushes` with the selected push descriptions, including any
changed job and step requirements. Add the actual run and attempt numbers.
If main advanced again, reconcile every intervening merge and select the
approved parallel matrix for the actual parent before proceeding. Never
learn the matrix from observed jobs. Run
`release_review after software request.json --register "$REGISTER"`
while that merge is still main. This verifies the full source chain,
owner, signed payload, actual parents and tree, and push checks. During
`after` and admission, any retained PR run link must still identify the
same PR, repository, head and `main` target. Its base may be the signed
base or the merge's verified first parent. A later tip cannot substitute
for that parent. Initial capture still requires the exact reviewed base.

The read-only result counts uncovered checks as `pending_integration`. Even
zero pending integrations still requires final candidate checks. A later
tip requires reconciliation of every intervening entry. Missing signatures
cannot be supplied retroactively. The command fails closed on incomplete
run listings (over 100 per workflow, event and SHA), or newer runs other
than independently authenticated inactive edits. GitHub reads are not
atomic. Keep the final admission and locked release checks.

### First enrollment

Without authenticated split anchors, use Git objects, original checkout
logs and push evidence for an unsigned gap inventory only. Reconcile the
last authenticated combined installation, its inventory and software
contract with both first-parent histories and every introduced change.
A pinned dependency is a comparison point only. Recover existing signed
captures from independent storage. Record mismatches and missing evidence.

If normal history verification cannot succeed, keep issuance blocked.
A separate first-installation qualification design needs independent
review and explicit owner approval before any trust decision. Require
independent reconstruction and review of the complete proposed sources,
workflows and dependencies, reproducible builds, fresh validation for both
audiences and current rights, verified recovery under the same restrictions,
and a disposable combined-to-split rehearsal including withdrawal and
restart. Bind the authenticated predecessor, exact trees, evidence and
recovery to that decision. This command implements no bootstrap exception,
trust update, release approval or deployment.
