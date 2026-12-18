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
   accepted_reviews=accepted)` in the reader worker. Pass the accepted digest
   map separately. The function measures both audiences and checks both
   through the gateway. Only the returned coverage and the existing epoch
   belong in the coverage artifact. Reproduce and compare the complete
   artifact before signing. A different descriptor, reader or role requires
   a fresh measurement.
4. Install the matching gateway and serving helper together. Only an exact
   operational handler declared by every applicable signed inventory can
   remain available under unknown restrictions. Recovery retains the broad
   publication fence. Recheck current authority under the cutover lock.
   Keep current policy outside any restored application backup.

The existing worker needs the two route modules, `route_review.py`,
`route_dependencies.py` and `split_serving.py` in its accepted check set.
Its old single-probe call without review inputs retains broad coverage.
Changing the installed worker, accepting a reader revision and authorizing
a release are separate operations.

## Verification

The normal suite exercises the paired worker against synthetic PostgreSQL
views when `TEST_DATABASE_URL` is set. Run `pytest tests/withdraw_consumer.py`
explicitly with compatible host receiver dependencies on the import path,
the public route and serving modules selected, and matching PostgreSQL
client tools. Use a disposable cluster with database and role creation
privileges. The consumer suite restores an earlier database into a fresh
database and checks both gateway modes in a new interpreter. Its disposable
signature covers measurements only. It cannot authorize a release or prove
a host traffic switch.
