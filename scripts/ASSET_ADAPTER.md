# Private asset adapter

Use this Linux source tool with its reviewed scripts directory, the matching
installed genealogy wheel and the locked storage SDK. It does not grant access,
provision a host or authorize publication. The caller must verify the complete
tool revision, approved corpus and host before invoking it. Never execute scripts
from the input data checkout. Run in a trusted environment with trusted parent
directories, with the operator as the sole writer. Use a dedicated mount or
directory outside both checkouts for originals and a separate protected
directory for receipts. Keep credentials, originals and receipts out of Git.

## Inputs

Copy [the invented example](operator-settings.example.json) outside the
checkout. Replace every value for your installation and protect the file with
mode 0600. All fields are required. Paths must be absolute and normalized.
The operator directory holds distinct files for the source, reader credential,
identity pin, web environment and database service. Its parent directories
must be trusted. The release root, asset root and operator directory must be
disjoint. Use mode 0700 for the operator directory, asset root and receipt
directory. Configure the data mount, region, zone, instance, domain, runtime
service account email, reader account ID and custom role ID. The reader must
be a separate identity. The adapter uses the project, reader identity, source,
key and asset location for downloads. Other settings are for callers.
Set `asset_mount` to the filesystem mount point containing the originals.
It may match the database's `data_mount` or be independent. Choose `/` only
when storage on the root filesystem is intentional. Pre-create `asset_root`
strictly below the asset mount. Delivery checks the mount point and device
before opening its lock and requires mode 0700 throughout the asset tree.
Verify the correct volume identity separately and prevent remounts during
operations. Read-only audit inspects the directory supplied to it and cannot
certify the mounted volume. Check host identity, effective IAM and the
reader pin before running delivery.

The existing version 1 intake source is a separate 0600 JSON file.

```json
{"version":1,"project":"synthetic-project","bucket":"workshop-example","prefix":"accepted/v1"}
```

For delivery, the file at `asset_source` additionally specifies
`credentials_file` equal to the configured `reader_key`. Protect the key with
mode 0600. Delivery checks its service account email against the independently
configured reader and uses a read-only scope. It cannot fall back to the
runtime identity. Enforce public access prevention and uniform bucket access.
Limit the reader to bucket metadata and object reads. Use a separately authorized
intake environment with application default credentials for create and readback.

## Operations

Run from the trusted tool checkout. Supply a new receipt name per operation.
The examples use environment variables for operator-supplied paths.

```sh
python scripts/private_assets.py intake --corpus "$CORPUS" --asset-id "$ID" \
  --file "$ORIGINAL" --source-config "$INTAKE_SOURCE" --receipt "$INTAKE_RECEIPT"
python scripts/private_assets.py deliver --corpus "$CORPUS" --settings "$SETTINGS" \
  --receipt "$DELIVERY_RECEIPT"
python scripts/private_assets.py audit --corpus "$CORPUS" --assets "$ASSETS"
```

Intake freezes the reviewed bytes, creates only absent objects and downloads
the selected generation to verify it before issuing a receipt. Delivery verifies
existing files before downloading missing objects. Each read is conditional on
the generation observed at metadata lookup. The SDK can resume a partial
read at a byte offset within that generation. Size and SHA-256 must match
before installation. Conflicting files are never replaced.

A completed delivery receipt counts distinct storage keys. `verified` includes
existing files. `installed` and `objects` cover downloads in this attempt only.
For identical references sharing a key, the last record encountered supplies
the representative asset ID. Reconcile all references through the inventory.

An interrupted run can leave verified files without a delivery receipt.
Audit and retry with a fresh receipt path. Previously verified files need
no network read, so their generations will be absent from the new receipt.
When generation evidence is required, probe those objects and compare with
their approved intake generations. A new probe establishes the current source
generation only. It cannot reconstruct which generation an earlier attempt
downloaded. Never infer a grant or release approval from a receipt. Audit
prints record identifiers on failure, so keep diagnostics private.

For a receiver probe, use `GCS(source, settings=site).fetch(row, stream)`
with a fresh private binary stream and compare the returned generation to
the approved receipt. Authentication and permission failures retain their
distinct sanitized messages. Verify all imported helpers alongside the receiver.
