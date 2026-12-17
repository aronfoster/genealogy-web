# Resume an interrupted archive connection

Use this attended command only for a combined installation with a staged
certificate pair, an already registered X.509 certificate, a dedicated download
account and role, and a completed one-page intake. It can finish a missing
bucket binding and install protected files. It creates no key, account, role
or release. Do not repeat setup on an already working installation.

## Install and verify the tools

Use the same reviewed public revision on the workstation and host. Independently
verify the checkout and launcher **before** starting Python. Protect the host
tool root, interpreter, dependencies and all ancestors from writes by other
users, including the website and release writers. The host tool root must be
separate from releases, assets and operator settings. Install the locked
dependencies and the reviewed, non-editable genealogy wheel in a dedicated
`.venv` there. The host runs its `.venv/bin/python` in isolated mode. The
operator must already trust that interpreter, its startup files and third-party
dependencies. The input digests cannot authenticate the executing interpreter.

The launcher checks ownership and permissions on tool files, installed
package entries and parent directories. Use root or the executing user as
owner and remove group and other write permissions. Only an ancestor above
the checked root can be a trusted sticky directory with a protected child.
Use a dedicated, immutable installation even when those checks pass.

Derive the following SHA-256 pins independently from approved artifacts in a
trusted Linux environment. Record them with the public revision and wheel
identity. Do not take expected values from a candidate or the host being checked.
Run with Bash in the approved checkout. Set `REFERENCE_PACKAGE` to the
`genealogy` directory unpacked from the reviewed wheel.

```bash
set -euo pipefail
export LC_ALL=C
TOOLS_SHA256=$(
  cd scripts
  sha256sum operation_files.py asset_transfer.py operator_settings.py \
    private_assets.py asset_receiver.py resume_asset_delivery.py | sha256sum | cut -d' ' -f1
)
PACKAGE_SHA256=$(
  cd "$REFERENCE_PACKAGE"
  find . -type f ! -path '*/__pycache__/*' -printf '%P\0' |
    sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
)
```

Both ends verify the script manifest and installed package contents. The
launcher sends its verified code via authenticated SSH. Each end executes
the checked module bytes without importing from a release or its data.
The combined checkout supplies corpus and release state only. Preserve the
verified files and environment unchanged during the operation.

## Installation inputs

* Follow [the asset adapter guide](ASSET_ADAPTER.md). Provide matching protected
  settings on the workstation and host. All paths in both copies describe the
  host. Use absolute normalized paths, owner-only mode 0600 for files and
  0700 for protected directories. Confirm the mounted volume identity and
  prevent remounts during setup. Keep keys, settings and receipts outside Git.
* The separate workstation release configuration must identify the active
  operator as `operator_member` (a user principal), the project, zone,
  instance, runtime service account, domain, runtime and corpus commits and
  build year. These must match the installation and selected combined release.
  The host requires its existing active configuration, locks, release metadata
  and operation journal. See the layout and pending-state rules below.
* Under the configured operator directory, the hidden staged JSON file holds
  the numeric account ID as a string in `uid`, PEM `certificate` and PEM
  `private_key`. Only the host reads the private key. The pin binds the account,
  key ID, fingerprint, public modulus and source. If no initial upload ID was
  retained, the first match cannot establish historical ID continuity.
* Use the Google Cloud CLI with an already verified SSH host key, IAP access
  and authorized non-interactive sudo. The dedicated role must allow only bucket
  metadata and object reads. Enforce uniform access, public access prevention,
  no managed folders or deletion rules and only the two legacy project-owner
  bindings plus any approved reader grant. Verify inherited and group access
  independently. The runtime identity must have neither archive nor reader
  impersonation rights.
* Supply the directory containing the protected intake `batch.json`. The
  inventory pin is SHA-256 over compact JSON of sorted `[sha256, byte_size]`
  pairs, without a trailing newline, from the approved records. The installed
  count is the number of distinct existing storage keys in the active corpus.

## Expected layout

Paths below are relative to the named roots. The normal installer supplies
the release metadata. Do not create placeholder state or clear pending files.

* Under `host_tools`, use `.venv/bin/python` and the six files in `scripts/`.
* Under `operator_dir`, the receiver reads `config.json` and takes
  `provision/operation.lock` before the release lock. It refuses any
  `split-installation.json`, `split-pending.json` or `split-receipt.json`
  under `provision/updates/`. A host `pending.json` there is accepted only
  when completed, with no conflicting configuration, under both locks.
* Under `release_root`, the receiver takes `deploy.lock`, checks
  `operation.json` and requires `current` to resolve to
  `releases/<runtime_commit>`. That directory contains `release.json`
  and `checkout/corpus/`.
* On the workstation the `updates/` directory beside `--config` must
  contain none of those four markers, even a completed `pending.json`.
  The workstation lacks the host locks and cannot reconcile an old journal.

## Invocation and recovery

Start with the read-existing-grant mode. It can complete local installation.
The command below assumes the trusted workstation environment is active.

```bash
python -I -B scripts/resume_asset_delivery.py \
  --tools-sha256 "$TOOLS_SHA256" --package-sha256 "$PACKAGE_SHA256" \
  --host-tools "$HOST_TOOLS" --settings "$SETTINGS" --host-settings "$HOST_SETTINGS" \
  --config "$CONFIG" --receipts "$RECEIPTS" --inventory-sha256 "$INVENTORY_SHA256" \
  --bucket "$BUCKET" --staged-name "$STAGED_NAME" --installed-count "$INSTALLED_COUNT"
```

Only with explicit authorization for an absent binding, add `--grant`. It
allows one conditional bucket policy update after host preparation and fresh
identity and policy checks. An absent grant after credential installation can
signal revocation and stops setup. The receiver retries only sanitized 401/403
propagation errors. It publishes the source after verifying the probe's size,
SHA-256 and exact intake generation. Success leaves the current release active.
Record the rotation deadline separately.

An SSH timeout after ten minutes or a lost response leaves the result unknown.
Wait for the host operation to finish. Preserve locks, staged state and the
pin. Retry **without** `--grant`. If still absent, investigate revocation and
confirm authority before any new grant. Never remove locks or run the updater
to force completion. Investigate conflicting files or identities privately.
Fixed phase names identify failed checks without exposing credential or
provider details. For `locks`, wait for the active operation. For `updates`,
check the journals. For `mount`, confirm the volume and device. For
`generation`, reconcile the current object with the approved intake receipt.

## Verification

With the matching wheel installed, run
`python -m pytest tests/test_resume_asset_delivery.py tests/test_asset_transfer.py tests/test_private_assets.py tests/test_operator_settings.py`.
Tests use invented settings, temporary keys, the public adapter and simulated
cloud services. They do not establish live host authorization or deployment.
