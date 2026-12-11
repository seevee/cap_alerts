# What a core test suite for incidents must cover

Moved out of [`rfc.md`](../rfc.md) §5.2 in December 2026, when the RFC became a
design record and stopped being a pending submission (see the
[roadmap](roadmap.md#the-rfc-stays-a-design-record-its-findings-go-to-the-core-proposal)).
Section numbers are the RFC's. This is the list a port to core would have to
carry with it.

- Registry purge across cycles, including storm-scale fan-out (50+ incidents in
  one cycle).
- Restart between upstream cancellation and local observation; a half-applied
  removal; an `event` rename that changes the slug.
- Restart staleness (§2.5): a restored incident past `expires` is terminated
  before any reconciliation; one within `expires` carries `stale` until cleared
  and never goes `unavailable`.
- Startup reconciliation: orphans scrubbed, still-valid incidents missing from
  one flaky reconciliation retained.
- Geometry bounds (§2.4): the byte ceiling evicts, and both surfaces return
  not-found for an evicted or unknown ref rather than raising.
- Provider-supplied termination (§2.2): a terminal lifecycle status with
  `msgType=Update` resolves to `cancel` while `expires` is ahead and `expired`
  after; unknown status fails open.
- Region-scoped area groups (§2.2): one document live for one region and
  terminal for another.
- Ingest-mode neutrality (§2.5): identical lifecycle assertions under poll and
  stream, including a reconnect backfill clearing staleness.
- Lossy-source tolerance (§2.5): absent once but within `expires` is not
  terminated; absent from one source but present on another is retained.
- Event ordering (§2.3): creation precedes update for one id; an ending fires
  once; a removal omits `entity_id` only when no entity existed.
- Removal payload (§2.3): terminal `phase` only; `removal_reason` emitted only
  on a recognized signal, absent otherwise, pairing with either phase.
- Announced-once endings (§2.3): a terminal record republished for 48 hours
  fires one removal; the same ending re-issued under a new revision fires none;
  a non-terminal reissue fires a creation and a later ending fires again.
- Boot re-validation (§2.5): known live fires nothing, unknown live fires a
  creation, known and absent on two fetch-backed reconciliations fires a
  removal with what the registry kept, terminal on the first fetch fires
  nothing, and a stream rebuild before the first fetch counts toward none of
  it.
- Geometry handle namespacing (§2.4): two entries on one provider see one alert
  and hold distinct refs; purging one leaves the other.
- Payload bound (§7.2): a bilingual incident over the ceiling is published
  under it, alternate text spent before primary, a field below the readable
  floor dropped not stubbed, measured the way the recorder measures.
