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

Immediately before merging, confirm the signed capture below covers
the current PR head, current `main` base, test merge tree and successful
check attempts. If another PR landed first, update the branch, wait for
the required checks and obtain a fresh review and signed capture while
the PR is open. Repeat the check if the head, tree or attempts change.
After merging, verify the actual parents and tree against the capture.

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
