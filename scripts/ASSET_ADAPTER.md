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
The caller must verify mount availability, host identity, effective IAM and the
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
the generation observed at metadata lookup. The receipt records that generation.
Compare it to any required intake generation separately. Never infer a grant
or release approval from a receipt. On interruption, audit and rerun with fresh
receipt paths. An already verified object needs no network read. Conflicting
files are never replaced. Audit prints record identifiers on failure, so keep
output and diagnostics private.

For a receiver probe, use `GCS(source, settings=site).fetch(row, stream)`
with a fresh private binary stream and compare the returned generation to
the approved receipt. Authentication and permission failures retain their
distinct sanitized messages. Verify all imported helpers alongside the receiver.
