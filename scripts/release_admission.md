# Off-host release admission

Run this controller only in an isolated, previously trusted installation.
The serving host, candidate checkout, GitHub workflows and PR authors must have
no access to the signing service or write access to its trust state. The adapter
uses the installed split registration command, including its normal arguments,
owner approval, recovery proof, validation, locking and immutable delivery.
Install the adapter and registration modules on the trusted interpreter's
import path. Invoke `python -I -m release_admission` for propose and issue.
Only that entry point may have access to the signing identity. Keep the
existing separate owner approval command. Enforce that separation outside
Python before enabling issuance. Installing this script alone changes no
existing service, key permissions or live policy.

## Independent inputs

Maintain `/etc/genealogy/accepted-release.json` outside candidate, staging and
registration writers. Use the existing private file permissions and strict
JSON reader. Update it under the issuer lock from authenticated installation
evidence after acceptance. Never initialize these pins from the proposed
branch tips. Restore requires an independently current register.

* Bind `installation`, `predecessor`, `accepted_recovery` (a commit and tree
  pair), and `reviewer` (hex Ed25519 public key of the independent review
  authority). Use distinct owner, reviewer, issuer and recovery identities.
* For `software` and `data` store the numeric repository `id`, `full_name`,
  numeric `owner_id`, accepted `commit` and allowed `profiles`. Each profile
  is the digest returned by `profile(entry)` for a previously audited route.
  Approve the complete PR and push matrices in advance, including all required
  workflow IDs, paths, Git blobs, immutable transitive action pins, referenced
  workflows, jobs and ordered step outcomes. Review the content of each blob
  and the pinned dependencies independently. Do not learn expected results
  from the run being authorized. Explicitly inactive jobs use JSON null.
  Audit all selectable routes. Remove obsolete profiles when trust changes.

## Before merging

In both repositories, use **Create a merge commit**. Squash and rebase
merges cannot supply the two parents this verifier requires. The owner
can disable those options in repository settings if desired.

**Current command limitation.** Immediately before merging, check whether
the signed capture still covers the current head, main base, test tree
and successful attempts. After merging, verify the actual parents and
tree. The shipped commands require an exact base. A moved base blocks
verification of that merge and all later changes in the same history,
including subsequent review preparation. Preserve the original signed
capture and hold issuance until command integration. Do not rewrite
history, move the anchor or manufacture replacement evidence.

### Parallel verification (Packet C revision 7)

Once the commands use the independent verifier, a clean owner merge
on newer main can pass automatically. Branch movement alone requires
no rebase, repeat review or second merge approval. Keep the reviewed
head and target unchanged. Conflicts, unexpected edits and material
interactions outside the approved scope require focused review.
No approval can waive a failed check or replace missing evidence.

For each source, `release_integration.integrated_history` takes the
existing history inputs plus the object directory of a complete trusted
mirror and three installed functions. Use Git 2.38 or newer. Preserve the
v1 payload as `entry.original` and keep the planned push descriptions
as `entry.original_pushes`. Keep the original checks and signature.
Supply the actual push attempts separately in `entry.pushes`.

* `classify(change)` must verify current authorization and review scope,
  inspect the original and actual changes using trusted objects, and
  return the approved original profile and complete integrated matrix.
  Reject unknown inputs and stale approvals. Pin the classifier, dependency
  closure and explicit PR-to-push equivalences in the independent register
  as `policy_sha256`. Both profiles must be independently accepted. Only
  classify a push as equivalent when it covers the same required work,
  including inputs and execution conditions. Original PR checks cover
  the integrated result directly only with the same parent and identical
  approved profile. The profile covers every check except run and attempt
  numbers, which are independently verified against signed evidence.
* `final_checks(target)` supplies the nonempty set of required final
  check digests for that exact candidate, including dependency pins.
* `execute(request)` must use the independent isolated runner. Resolve
  the requested digest against trusted definitions, verify the exact
  checkout, run uncovered work and return the exact request, current
  run and attempt numbers and conclusion. Reuse only authenticated,
  current evidence for identical inputs. Never run candidate code in
  the controller, accept a candidate's receipt or give a runner signing
  access. Never expose private inputs to public workflows.

Keep the returned decision private. Bind it to the owner-signed request
and revalidate under the reservation guard before issuance. The caller
must supply these trusted functions independently of both candidates.
The library does not install a classifier, provision a runner, enroll an
installation or change any signing, permission, recovery or deployment gate.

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
   Each merge has `pull`, `commit`, `signature`, `checks` and `pushes`.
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
| review | operation_files.py release_documents.py operator_settings.py release_admission.py release_review.py |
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

* **Isolated controller.** Install release_documents and operation_files
  alongside release_admission. Propose and issue still import
  split_registration.Controller and its CLI. Staging (split_staging)
  and registration need candidate, check_split_projection, record_ci,
  publication_process, private_assets, provisioning.core, split_proof,
  split_records, split_compatibility, split_slots and updater_bootstrap.
  Compatibility reaches split_gateway and backup. Registration uses
  split_issuer for evidence collection and sealing, split_receipts for
  registration and verification, and split_bundle for signed delivery.
  The bundle also imports deploy. Keep all signing access confined to the
  approved off-host admission process, including during retries.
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
  the accepted commit through the PR base. `entry` is the proposed next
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
authority signs those bytes while the PR remains open. Preserve the signed
entry privately and put its hex signature in `entry.signature`. Run
`release_review before software request.json --register "$REGISTER"` immediately
before the separately authorized owner merge. If anything changes, stop
and refresh the evidence while the PR is still open.

Add the actual merge as `entry.commit` and fill in push run and attempt
numbers. Run `release_review after software request.json --register "$REGISTER"`
while that merge is still main. This verifies the full source chain,
owner, signed payload, actual parents and tree, and push checks. A later
tip requires reconciliation of every intervening entry. Missing signatures
cannot be supplied retroactively. The command fails closed on incomplete
run listings (over 100 per workflow, event and SHA), or newer runs other
than completed, entirely skipped metadata notices. GitHub reads are not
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
