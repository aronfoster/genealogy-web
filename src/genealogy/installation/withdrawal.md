# Withdraw publication permission

Use an independently installed, approved copy of the command on the protected
issuer. It only adds denials to an existing signed v1 policy. It cannot bootstrap
a host, grant access, extend a deadline or approve a release. Git edits, builds
and deployments have no role in delivery. Run it first and reconcile the records
only after confirming enforcement.

## Trust and inputs

Only the authorized policy operator may write the issuer directory, invoke its
transport or use the dedicated raw Ed25519 policy key. Use a trusted absolute
path with protected parents, an operator-owned directory (0700), and regular
single-link files (0600). Keep every input, receipt and digest private. Do not
run from a candidate checkout. The serving host must already pin the public key,
protect its policy journal separately from release backups and guard every
reader and byte route with the same live policy. Prohibit bypass and shared
caching. The host needs no signing key.

Install an operator-owned executable called `receive` (0700) in that directory.
It must use mutually authenticated transport to the enrolled host, e.g. a fixed
SSH destination with mandatory pinned host key checking, batch authentication
and a forced policy receiver command. Forward stdin unchanged to the installed
v1 receiver, propagate its exit code and return its stdout unchanged. The
transport is trusted. A digest alone cannot authenticate a responding host.
Never choose a destination or executable from decision data.

Use the controller's protected `enrollment.json`, `authority.json`,
`policy.key` and exact last acknowledged signed envelope as `previous.json`.
All writers must coordinate on the issuer and policy locks. Freeze conflicting
publication while an operation is unresolved. Create a private `withdraw.json`
with exactly these fields.

| Field | Value |
| --- | --- |
| previous | Lowercase SHA-256 of the exact previous envelope bytes |
| authority | Lowercase SHA-256 of the current authority serialized with genealogy.model.canonical_bytes, including the final newline |
| denied | Object with both public and family arrays of sorted unique projected IDs |

For example, a family-only decision might have
`"denied":{"public":[],"family":["ast_example","nar_example","per_example","src_example"]}`.
Verify the full affected scope against the accepted inventories, including
dependent derivatives and both audiences where applicable. The command accepts
explicit IDs, not names or inferred relationships. It cannot detect a validly
formed but mistaken ID. If scope is unknown, use the protected host's emergency
access controls to close all potentially affected access until resolved.

## Publish and confirm

```sh
python -I -m genealogy.withdraw --issuer /protected/issuer
```

The command verifies the signed predecessor and authority, persists one signed
successor per predecessor, advances the policy epoch and sends the successor.
The data revision, policy digest, prior restrictions and deadlines are retained.
Pending pairs lose switch authorization. The receiver serializes with cutover,
fences new sends, drains existing sends and verifies durable readback before
replying. A busy updater may delay acknowledgement beyond enforcement.

Require exit zero, the exact SHA-256 reply and the matching private
`withdraw-<previous>.ack` envelope. Check both readers for denial of the affected
routes, including direct downloads, search, counts and conditional requests.
Verify unaffected controls. Use the acknowledged envelope as the next
predecessor. Preserve the journal. Reissue any pending release against current
authority with separate fresh approval.

A capable reader can keep a result whose complete measured dependencies exclude
the denied items. A whole-audience dependency without fresh clean evidence
closes that result. A baseline recovery reader closes affected publication
results across that audience. No-stage withdrawal clears prior clean proofs.
Missing or expired local authority denies access. This command creates no
outage allowance. Previously downloaded copies cannot be recalled.

## Interruption and recovery

The transport timeout is 30 seconds. The host may already be enforcing the
withdrawal when that limit is reached. On timeout, interrupted acknowledgement
or a busy lock, leave the decision, predecessor and private outbox intact.
Retry the identical command. It validates
the saved bytes and contacts the receiver again even if a local receipt exists.
Never infer success from an epoch change or reset authority to an older value.

If a concurrent statement superseded the predecessor, stop competing publishers.
Authenticate the host's latest signed journal entry and compare all accumulated
restrictions with the pending decision. Use the protected v1 issuer to sign a
no-stage successor of that actual head including all pending denials, at the
advanced epoch or a higher one as required. Deliver and verify it normally.
An expired decision requires fresh current authority. Never restore an old
permission snapshot from a release backup. After loss of the entire journal,
keep traffic closed until independent current history has been re-established.

## Disposable checks

Website CI runs the issuer tests in `tests/test_withdraw.py`. It does not run
`tests/withdraw_consumer.py`, which needs the separate host modules. Before
each pin change, rerun these four tests against the proposed pinned pair.
From the website checkout, install the candidate website wheel in an
isolated environment with the compatible consumer dependencies. Point
`CONSUMER_SCRIPTS` at the independently reviewed split consumer modules.
No host credentials or running services are used.

```sh
PYTHONPATH="$PWD/tests:$CONSUMER_SCRIPTS" python -m pytest tests/withdraw_consumer.py
```

These tests use the actual publication, admission and gateway functions with
invented responses and both precise and whole-audience inventories. They do
not measure the dependency coverage of an installed website.
