# Resume an interrupted archive connection

Use this attended operation only when the operator has already registered the
VM's public X.509 certificate, created a dedicated service account and custom
role, and completed intake into a dedicated private bucket. The installation
must use the standard protected operator layout and installed asset adapter.
No cloud resources or keys are created. The current release stays active.

## Before running

* Review both Python files from the same immutable revision. Use a clean
  checkout in an operator-only directory. Verify both files against the
  reviewed digests before running Python 3.11+ in isolated mode.
* The authorized operator needs the Google Cloud CLI, a verified SSH host key,
  IAP access and non-interactive sudo on the selected VM. The two authenticated
  connections allow the VM to check its local key before granting access and
  verify a real download afterward. The private key stays on the VM.
* Use a dedicated bucket with uniform access, public access prevention, no
  managed folders or deletion rules, and only the two legacy project-owner
  bindings plus any existing approved download grant. One completed batch
  must cover the whole current inventory in one page. Unresolved group or
  inherited permissions require separate review.
* The installed adapter must provide protected reads, locking, source validation,
  audit, generation-aware fetch with content verification and atomic no-replace
  installation. The staged root-only JSON contains the numeric account ID
  as a string in `uid`, a PEM `certificate` and its PEM `private_key`.
  The receiver records the verified account, key ID, certificate fingerprint,
  public modulus and source in a root-only pin. If the original upload ID was
  never retained, the first match relies on the staged certificate, account
  ID and sole active uploaded key. It cannot prove historical ID continuity.

## Inputs and effects

Use `python3 -I scripts/resume_asset_delivery.py --help` for the options.
Supply the private operator configuration, bucket, receipt directory containing
`batch.json`, hidden staged basename and expected installed asset count.
The adapter blob is the approved Git blob ID of the installed
`scripts/private_assets.py`. The receiver digest is the SHA-256 of the reviewed
`asset_receiver.py` bytes. The inventory digest is SHA-256 of a compact JSON
array of sorted `[sha256, byte_size]` pairs with no trailing newline, derived
independently from the approved records. Keep these inputs outside the public
repository.

With `--grant`, an absent binding can be added once using the bucket policy
etag. The role must grant exactly bucket metadata and object reads. The script
does not add listing, write or website permissions. Without this flag it
requires the binding to exist. Both modes can finish the root-only installation.

After an uncertain write, omit `--grant` on retry. If the grant is absent,
resolve the cause and confirm authority before adding it. Preserve the pin,
key and staged state on failure. An error after a successful grant leaves the
binding in place. A conflicting identity, role, file or generation requires
investigation. Success means the host verified a generation-bound download
and installed the source configuration. Record the rotation deadline and
use the installation's normal approved updater for delivery and deployment.

### Lost SSH responses

The workstation waits up to ten minutes per SSH call. If the call times out,
the generic command or provider error can appear while the host still holds
its operation locks. A missing response leaves the outcome unknown. Wait
for the host operation to finish. Do not delete locks, remove the staged
key or start the updater. Retry without `--grant` to finish an existing
binding without another IAM write. An absent binding during preparation
requires confirming that the first operation has ended and that access
is still authorized before attempting a grant.

### Installed adapter

This command targets installations with a separate operator checkout.
The reader wheel does not install the host adapter. Review the adapter blob
before pinning it. Its `source_failure` maps 401 and 403 to errors starting
with `Private asset authentication failed` and `Private asset permission denied`.
Only those errors allow a bounded retry. Check those mappings when the
adapter changes. Unknown errors stop the download without publishing the source.

## Tests

Run `python -m pytest tests/test_resume_asset_delivery.py` with the locked
development dependencies. The synthetic cases use temporary keys and files,
an in-memory provider and a simulated asset adapter. They do not contact
cloud services or establish live authorization or deployment evidence.
