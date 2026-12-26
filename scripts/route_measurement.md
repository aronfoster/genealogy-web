# Route measurement and withdrawal

Use the same protected inputs when staging, registering and independently
replaying the candidate before sealing. Run once for each reader generation.

1. In the trusted producer, call `route_review.prepare` for each reviewed
   audience with validated records, the exact projected document and the
   worker pin. Supply only IDs reviewed for complete isolation. Supply any
   additional permission joins as pairs in `extra_links`. The producer adds
   assertion dependencies and depicted people from the original records.
   A valid research assertion outside the audience disqualifies its visible
   dependent from refinement. Its entire connected component retains the
   audience fence. No hidden ID enters the review. Missing or malformed
   records stop measurement. Keep private research private.
   Research links do not translate a hidden ID into a withdrawal of visible
   items. For a permission restriction, identify the affected visible items
   explicitly before issuance. Both endpoints of every permission or depicted
   person link must be present. Stop if that mapping cannot be established.
2. Keep the review material private. The binding is a consistency digest.
   Obtain accepted digests from independent protected review of the exact
   generation, pin, audience, document, IDs and joins. Never use a candidate's
   own digest as approval. An unreviewed audience gets no exemptions.
3. Supply the prepared rows as `inventory["route_reviews"]`, keyed by audience.
   Keep the two read-only snapshots and their applications open. Call
   `split_routes.measure_reader(apps, tokens, documents, inventory, pin,
   accepted_reviews=accepted, accepted_pair=pair)` in the reader worker.
   Supply `pair` from the protected check set: the exact filenames
   `split_gateway.py` and `split_serving.py` mapped to their approved
   SHA-256 hex digests. Accept both files together for this reader pin.
   Start a fresh interpreter from the immutable installation. File hashes
   cannot attest a reused interpreter or a writable import path. The worker
    checks the installed pair and imported serving types and function before
    and after measurement.
   The function measures both audiences and checks both
   through the gateway. Only the returned coverage and the existing epoch
   belong in the coverage artifact. Reproduce and compare the complete
   artifact before signing. A different descriptor, reader or role requires
   a fresh measurement.
4. Install the matching gateway and serving helper together. Only an exact
   operational handler declared by every applicable signed inventory can
   remain available under a current restriction naming an unknown item.
   Cookie or authorization requests require both declarations, even when
   only one audience is affected. An absent, stale, expired or unprocessed
   authority closes even these handlers. Recovery retains the broad
   publication fence. Recheck current authority under the cutover lock.
   Keep current policy outside any restored application backup.

The independent resource probe checks only `GET /static/site.css` with no
query string. The reader links to `/static/site.css?v=…`. Any nonempty query
string disqualifies a request from the independent-handler exception. Under
any active restriction for an applicable audience, including withdrawal of a
known item, denial of an unknown item or an expired item deadline, the bare
path can return 200 with the required declarations while the versioned URL
returns 404 in both primary and recovery. A permitted page can therefore
appear unstyled even when the probe passes.

Before rollout, test the exact asset URLs emitted by the rendered reader,
including versioned stylesheets and scripts, through both gateways for both
audiences with and without active restrictions.

Update the off-repository reader worker and its protected accepted check set
together before switching to this measurement interface. Accept the matching
`split_routes.py`, `split_gateway.py`, `route_review.py`,
`route_dependencies.py` and `split_serving.py` for the intended reader pin.
Pass the independently approved gateway and serving digests as `accepted_pair`
in every `measure_reader` call, for both primary and recovery. A caller
without `accepted_pair` fails; do not fall back to cached or partial coverage.
The old single-probe interface without review inputs still provides broad
coverage. Start a fresh worker and verify both reader roles before using the
new coverage. Changing the installed worker, accepting a reader revision and
authorizing a release are separate operations.

## Verification

Use a disposable PostgreSQL cluster with database and role creation privileges
and matching `pg_dump` and `pg_restore`. Set `TEST_DATABASE_URL` only for
that cluster. Install the built wheel with the locked development dependencies.
Run `python -m pytest tests/withdraw_wheel.py` explicitly. Website CI runs
this file against the proposed wheel and requires both cases to pass. The
public rehearsal checks both audiences and reader roles, including altered
review inputs, switch contention, a withdrawal before delivery, stale queued
activation, fresh interpreters and an older database restore. It uses a
synthetic queue and receiver and the same installed wheel for both gateway modes.

Separately, run `pytest tests/withdraw_consumer.py`
explicitly with compatible host receiver dependencies on the import path,
the public route and serving modules selected, and matching PostgreSQL
client tools. The consumer suite restores an earlier database into a fresh
database and checks both gateway modes in a new interpreter. Its disposable
signature covers measurements only. It cannot authorize a release or prove
a host traffic switch.
