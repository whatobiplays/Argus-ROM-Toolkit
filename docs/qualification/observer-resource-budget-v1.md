# ObserverResourceBudgetV1

**Budget status:** adopted for implementation by the owner-approved [Issue #76 D1–D6 amendment](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/76#issuecomment-7569131806). **Runtime status:** inactive. Adoption fixes the limits; it does not prove that a shipping observer enforces them.

The limits below apply together. A request that exceeds any one limit fails as a complete typed result. The observer never truncates a response, drops retained history, retries implicitly, or returns partial facts. Product retention and library capacity do not change when an observer request is rejected.

An accounted-allocation estimate is not process PSS, allocator capacity, or a guarantee that a request at every maximum can succeed. Each request must fit the complete set of response, allocation, count, and deadline limits for its actual data.

## Request and response limits

| Resource | Adopted limit |
| --- | ---: |
| Admitted observer requests per process | 1; another request returns `Busy` without queueing |
| Request body / framed request | 16,384 / 16,388 bytes |
| Response body / framed response | 33,554,432 / 33,554,436 bytes |
| Accounted peak-live allocation | 134,217,728 bytes |
| Error context | 10,240 bytes |
| JNI string content | 14,336 bytes |

The inbound decoder rejects duplicate or unknown fields, malformed values, unsupported tags, and invalid structure before unbounded materialization. Its structure limits are:

| JSON structure | Adopted limit |
| --- | ---: |
| Maximum JSON nesting depth | 3 |
| Members in any object | 7 |
| Object members across the request | 9 |
| Elements in an array | 256 |
| Nested arrays | Not allowed |

## Operation deadlines

| Work | Adopted limit |
| --- | ---: |
| Readiness | 5 seconds |
| `GetJob` | 2 seconds |
| Retained history | 2 seconds |
| Full membership | 90 seconds |
| Shared-worker useful work unit | 150 milliseconds |
| Shared-worker cancellation cleanup | 50 milliseconds |

The 90-second membership limit is still subject to a shorter authorized host budget. The worker-unit limits remain in force within that request budget. The separate history reader must finish or release its snapshot within its approved request deadline and cleanup path.

## Membership limits

| Resource | Per parent | Per request |
| --- | ---: | ---: |
| Active Games | — | 25,000 |
| Membership page size | — | 128 Games |
| Resource-preflight batch | — | 16 Games |
| Membership page projection | — | 1,048,576 bytes |
| Membership identities | 16 per Game | 75,000 |
| Content entries | 16 per Game | 100,000 |
| Each metadata list (developers, publishers, genres, languages) | 16 per Game and list | 100,000 per list |
| Sources | 16 per Game | 100,000 |
| Artwork entries | 9 per Game | 225,000 |
| Provenance entries | 32 per Game | 200,000 |
| Unique prior GameId inputs | — | 256 |

The active-membership chain and all direct prior-ID lookups use one V2 view token and revision fence. Each page and detail read is individually transactional. Membership does not use a request-wide SQLite snapshot. A prior lookup follows at most one direct redirect; it does not chase redirect chains.

## Retained-history limits

| Resource | Per retained Job | Per request |
| --- | ---: | ---: |
| Retained refresh Jobs | — | 512 |
| Requested roots | 16 | 8,192 |
| Root outcomes | 16 | 8,192 |
| ScanRuns | 16 | 8,192 |
| Exclusions | 16 | 8,192 |
| Issues | 128 | 65,536 |
| Direct Retry edges | 2 | — |

History is returned in full from one coherent, read-only WAL snapshot or the operation fails. The observer does not change the application's retention policy.

## Nested and scalar payload limits

| Resource | Per parent | Per request |
| --- | ---: | ---: |
| Refresh intent entries / encoded bytes | — | 25,000 / 824,999 bytes |
| Scalar field | 4,096 bytes | — |
| Scalar values | 16,384 bytes | 16,777,216 bytes |
| Nested detail | 65,536 bytes | 16,777,216 bytes |
| Metadata containers | 65,536 bytes per Game | 16,777,216 bytes |

All byte totals use checked arithmetic and are verified before materialization, then rechecked against the same view where the query path requires it. Allocation capacities and simultaneous live copies remain separate from encoded byte lengths.

## Qualification decisions

The D3 amendment removes the fixed free-storage floor, mandatory p95 and p99 interference ratios, large matched sampling cohorts, and the 250-millisecond admission-wait criterion. No replacement storage threshold is adopted. The 250-millisecond value may be used as an exploratory observation; it is not a product timeout and cannot reject ordinary product operations. Ordinary reads and writes keep their existing ordering and timeout behavior. Observer work must not introduce ordinary-operation failures or starvation.

The D6 amendment accepts the ten targeted observations and preserves the six earlier observations as a separate evidence set. Those observations remain outside the superseded formal characterization matrix and are not pooled across artifact cohorts. No physical rerun is required unless a specific accepted claim is invalidated by a later executable change.

## Enforcement status at this checkpoint

The production ObserverV1 feature now uses the same bounded Rust request decoder and authoritative query path as the measurement build. The app-owned local-socket endpoint requires all three conditions: the persisted Diagnostics preference is true, the runtime is ready, and the generated B1 peer policy passes integrity and schema checks. Missing or invalid policy keeps the endpoint unavailable. The persisted preference defaults off and remains separate from runtime readiness and listener status.

The endpoint limits request frames to 16 KiB, accepts at most two registered connections, uses two fixed workers without a queue, and applies the effective operation deadline from the original accept time. Rust request admission returns `Busy` to a concurrent valid request. Cancellation and response delivery remain within the request's runtime lease. Membership and retained-history limits in this document are enforced by the shared query path.

These are source-level implementation results. The endpoint has not been activated or exercised on a device in this Slice C work, and final shipping-artifact isolation has not been verified. Ordinary signed Release isolation remains **UNVERIFIED**.

### December 11, 2026 artifact verification update

PR #96 subsequently recorded verification of the ordinary signed Release APK
and its parity with the separately identified local Qualification APK for the
inspected native libraries and embedded peer policy. The result applies to the
exact artifacts in the PR. On-device observer activation, B2, and
exact-distributable smoke remain separate acceptance claims.
[PR #96 ordinary signed Release artifact gate](https://github.com/whatobiplays/Argus-ROM-Toolkit/pull/96)
