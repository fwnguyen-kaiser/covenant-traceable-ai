# Market data and persistence

## Following a peer value

[EdgarClient](edgar_client.py) retrieves and caches public SEC payloads. The [XBRL reader](xbrl_reader.py) selects facts and filing periods. The [price store](price_store.py) selects dated close evidence. The [datapoint builder](datapoint_builder.py) attaches source and period metadata when assembling financial datapoints for [the EDGAR provider](edgar.py). A change to the debt hierarchy belongs with fact selection and assembly. Check the [financial contract](../../../../docs/financial-data-integrity.md) before changing a tag or fallback.

[The PostgreSQL provider](postgres.py) reads the seeded universe. A reachable, populated baseline with zero matches for an industry returns an empty pool. An unavailable or unseeded database can take the configured fallback path. A selected peer with unusable inputs carries its failure reason into the workflow. Check the failed peers and exclusions in the frozen packet when investigating a missing comparable.

[The repository](postgres_repo.py) saves run-scoped copies with an origin ID. The same origin under the same run yields the same snapshot ID. These identifiers connect selected values to the run's evidence even after later baseline changes.

## Repeating a collection

Collect mode may access public services. Offline mode reads local inputs. Replay reads the datapoints in a frozen review packet and needs neither the cache nor the network. To reproduce a collection separately, retain the filing cache, dated price inputs, method and [collection manifest](edgar_manifest.py). The tracked example CSV supplies the column layout.

For a new source, implement the [provider contract](base.py), preserve identifiers and failure details, and check [evidence handling](../../../tests/providers/test_p1_evidence_and_errors.py), [component tests](../../../tests/providers/test_p2_components.py) and [mode and manifest tests](../../../tests/providers/test_p3_modes_manifest_and_clock.py).
