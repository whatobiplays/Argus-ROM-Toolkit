# Observer resource measurement

The targeted Slice B methods and corrected Android invocation matrix are described in the [Slice B measurement plan](issue-76-slice-b-evidence/correction-20261205/targeted-capabilities/measurement-methodology.md).

This guide describes the dedicated Android build used to measure ObserverV1 inside an initialized application process. It covers deterministic workloads, query and serialization timing, cancellation completion, runtime teardown, and process memory sampling. Physical smoke results are recorded in the active Issue #76 evidence packet. The owner-adopted production limits are maintained separately in [ObserverResourceBudgetV1](observer-resource-budget-v1.md); measurement results inform enforcement work but do not establish it.

## Build variants and isolation

The `observerMeasurement` app variant has its own application ID, Kotlin source set, manifest, native-library output directory, and build record. The separate `observer-measurement` Macrobenchmark module targets that variant. Measurement-only classes, JNI exports, and Cargo features are absent from both `qualification` and ordinary `release`.

Build the two measurement APKs from `flutter/android`:

```sh
./gradlew :app:packageObserverMeasurement :observer-measurement:assembleObserverMeasurement
```

The Flutter build can copy a custom non-debug variant to the generic `app-release.apk` alias. That filename does not establish that an APK is an ordinary Release build. Ordinary Release admission uses the variant-specific `flutter/build/app/outputs/apk/release/app-release.apk` and its `output-metadata.json`, then checks the verified APK package ID, Gradle variant and output name, embedded build metadata, selected Cargo features and native library hashes, and an independently supplied signer certificate SHA-256. A measurement APK at the generic alias must not be accepted as Release.

The measurement app uses package ID `com.argusromtoolkit.argus.observermeasurement`, is non-debuggable and shell-profileable, and uses the local debug key only under that separate identity. Its Rust bridge is built with the `observer-measurement` Cargo feature into `flutter/build/native-jni/observer-measurement`. The build record is embedded in both measurement APKs and binds the source revision, source fingerprint, feature selection, toolchain, and native library hashes.

Ordinary Release signed-artifact verification remains **UNVERIFIED** until the legitimate keystore, passwords, key alias, and independent signer SHA-256 reference are available. The Release signing guard remains enabled. Qualification uses its separate identity and native output directory. These build records and APK hashes are admission evidence; they are not measurements from a device.

## Runtime and workload profiles

The Activity waits for the normal application runtime before preparing data or issuing a query. Measurement calls use that initialized runtime and its SQLite executor. Flutter, Kotlin, Rust, and SQLite therefore run in the same app process. The fixture is stored in the app's private database. The measurement build adds no production socket listener or permanent product API.

The native fixture generator accepts only the following profile names. Each uses deterministic ASCII values, so the manifest's title and source-location byte lengths also match their character lengths.

| Profile | Active Games | Identities per Game | Membership identities | Retained jobs / ScanRuns | Roots | Requested / admitted / excluded targets | Retry edges | Prior-ID inputs: active / redirect / absent | Title / source-location bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `correctness-anchor` | 3 | 1 | 3 | 2 / 2 | 5 | 4 / 2 / 2 | 1 | 1 / 1 / 1 | 32 / 48 |
| `representative-proposed` | 10,000 | 2 | 20,000 | 100 / 100 | 201 | 200 / 100 / 100 | 50 | 1 / 1 / 62 | 64 / 96 |
| `stress-proposed` | 25,000 | 3 | 75,000 | 512 / 512 | 1,025 | 1,024 / 512 / 512 | 256 | 1 / 1 / 254 | 128 / 192 |

The root count is one membership root plus two roots per retained job. The prior-ID cases exercise an active identity, a direct redirect, and identities with no match. The active member is omitted from direct lookup results; a redirect is followed once, and redirect chains are not chased. The representative and stress counts are approved characterization workloads, not product maximums. Slice A's formal matrix is complete, and its evidence packet records the results.

Before enabling the Run button, the app validates the complete database against the versioned manifest. Rust owns the numeric profile catalog. Kotlin keeps only the closed profile IDs and checks the manifest's exact field set and cross-count relationships, which avoids a second copy of every profile count. The native verifier checks the stored Games, identities, roots, jobs, ScanRuns, requested and admitted targets, exclusions, Retry edges, redirects, absent identities, and prior-ID probes against the selected profile. It rejects partial, mismatched, or reused fixture state. A warm sample validates the existing fixture and never seeds a second copy.

Membership and prior-ID reads use the real V2 query path with the same view token. Each page, member detail, and direct prior-ID lookup uses the normal query implementation. The lookup sends each requested ID once, returns direct results only, and reports a stale-view failure if the shared view token no longer matches. Host integration tests cover active membership, direct redirects, absent IDs, stale tokens, fan-out limits, and redirect-chain rejection.

Each fixture Retry pair keeps its failed source and link, then stores the successor job and ScanRun as complete. Startup recovery abandons stale active jobs. The earlier fixture used a fixed 1973 timestamp and a running successor, so reopening the app changed both successor rows to `abandoned` and failed manifest validation. The terminal successor preserves Retry-edge counts and keeps the fixture stable across process-cold runs.

Host timing evidence labels a published fixture error `failed` and keeps its stage, category, configured deadline, and elapsed time. It reports a missing setup completion as incomplete only when no fixture failure was published.

## Sampling method

The benchmark measures full active membership, retained refresh history, and matched instrumentation-only controls in two repeatable groups:

| Group | Default samples | Allowed configuration | Process and fixture handling |
| --- | ---: | ---: | --- |
| Process-cold | 10 | `freshSamples`: 1–20 | After Macrobenchmark's initial package reset and compilation preparation, seed and verify the fixture once. For later samples, force-stop and restart the app, then verify the retained fixture. Process-instance IDs must differ between recorded samples. |
| Warm process | 30 | `warmedSamples`: 1–60 | Run one unrecorded warm-up, keep the same app process, and validate the existing fixture before each recorded sample. Every recorded process-instance ID must match the warm-up and the other warm samples. |
| Focused diagnostics | 1 | `diagnosticSamples`: 1–5 | Use fresh-process setup unless the scenario explicitly measures a warm process. This covers typed failures, executor contention, cancellation, and teardown. |

Retained refresh history has fresh-process and warm-process cases. Each runs the real `RetainedLibraryRefreshHistory` request against the selected profile and records its SQL, assembly, and response-serialization phases.

The first process-cold setup clears only the measurement package after Macrobenchmark has reset the target and prepared compilation. It then seeds the fixture and checks the complete manifest. Each later sample keeps the database, verifies the same manifest before the operation, and records its SHA-256 fingerprint. A process restart after the run set verifies the manifest again. The operating-system page cache is uncontrolled for both process-cold and warm samples; the report labels this state explicitly.

The `profileId` instrumentation argument selects one of the three closed profiles above. It accepts no row counts, SQL, or arbitrary fixture parameters. The representative and stress counts are approved characterization inputs. Sample-count arguments must be integers within the listed ranges. An absent argument uses its default; a malformed or out-of-range value fails the run.

The `correctnessAnchorReadinessMembershipLifecycleDiagnostic` method runs Readiness, full active membership, and lifecycle cancellation in that order against one retained correctness-anchor fixture. The `representativeReadinessMembershipLifecycleDiagnostic` method runs the same closed sequence against the representative profile. The `stressFixturePreparationRestartDiagnostic` method prepares the stress fixture, restarts the app process, and validates the retained fixture with a second Readiness sample. Each method records one sample for every listed operation.

Fixture generation and verification happen in Macrobenchmark setup or after the measured run. Their deadlines are separate from ObserverV1 request timing. Runtime readiness and each fixture phase record its start, completion, configured deadline, and elapsed time. A periodic heartbeat reports that a phase is still alive; it does not report completed work units and never extends the phase deadline. The app records fixture failures with the failed stage, an allowlisted error category, the configured deadline, and elapsed time. It does not retain the native error payload. Fixture setup time is excluded from ObserverV1 operation latency.

## Execution deadlines

The runner applies a bounded timeout to each stage. These values let slow work finish within the configured ceiling and protect qualification runs from hangs. They do not set production ObserverV1 budgets. The exploratory request ceiling defaults to 30 minutes; the earlier 120-second value remains available for explicit timeout tests.

| Stage | Default | Allowed range or bound |
| --- | ---: | ---: |
| Macrobenchmark preparation | 900 seconds | 30–3,600 seconds |
| Runtime initialization | 300 seconds | 10–3,600 seconds |
| Fixture preparation | 10,800 seconds | 60–28,800 seconds |
| Retained-fixture validation | 900 seconds | 10–7,200 seconds |
| Storage permission confirmation | 120 seconds | 1–900 seconds |
| UI phase wait | 600 seconds | 10–21,600 seconds |
| ObserverV1 request | 1,800 seconds | 1–1,800 seconds |
| Native cancellation cleanup grace | 5 seconds | Fixed |
| PSS recovery observation | 1 second | Fixed |
| Terminal-report margin | 60 seconds | 1–600 seconds |
| Per-iteration orchestration | 120 seconds | 10–600 seconds |
| Lifecycle cancellation phase gate | 1,800 seconds | 1–7,200 seconds |
| Host preflight | 300 seconds | Fixed |
| Evidence extraction | Up to 3,690 seconds | 16 traces at 180 seconds each, one sample pull at 60 seconds, report parsing at 30 seconds, and up to 24 diagnostic commands at 30 seconds each |

The setup defaults account for measured fixture preparation: 64–66 seconds for the local representative fixture, about 390 seconds on the physical representative run, and about 993 seconds for the local stress fixture. Physical stress preparation has not been measured. The 8-hour fixture ceiling allows investigation when device setup runs longer. It remains a stop condition and is never renewed automatically.

For each method, the runner derives the minimum instrumentation timeout from Macrobenchmark preparation, fixture preparation, runtime starts, manifest validations, permission checks, UI waits, recorded samples, an unrecorded warm-up when required, terminal-report windows, cancellation cleanup, lifecycle phase gates, and orchestration. A terminal-report window covers the native request budget, 5-second cleanup grace, 1-second PSS recovery, and the configured report margin. The outer host deadline adds the 300-second preflight and evidence-extraction allowance. An explicit instrumentation timeout must meet the derived minimum. The host rejects a computed deadline above its 36-hour maximum instead of clipping inner work.

The host records JUnit status independently from the shell exit code. It stores `hostTimedOut`, the last observed harness state, process snapshots, filtered app and instrumentation Logcat, and available crash and ANR records. When Android log capture reports a permission-denied `dmesg` warning, the collector marks the optional kernel-log diagnostic unavailable and does not elevate access. Other Logcat stderr remains an incomplete-evidence reason. `terminalPublicationStatus` reports whether no new sample file appeared, exactly one appeared, multiple appeared, or publication was not observed. Sample validation then distinguishes a published typed failure, request timeout, resource-limit rejection, invalid response, and incomplete cancellation cleanup. A watchdog timeout is a harness outcome; it is not evidence that a production resource budget was exceeded.

Each target-process sample records PSS after fixture verification and before the operation (`baseline`), at observed native phase transitions, periodically every 100 ms, immediately after operation termination (`terminal`), and after a one-second recovery interval (`recovery`). Phase state is polled every 10 ms, so a short phase can end between polls. Each required phase has a `phaseMemoryObservations` entry with an availability flag, an unavailable reason, and its named checkpoint when observed. A missed asynchronous phase sample does not invalidate operation timing. Missing synchronous `baseline`, `terminal`, or `recovery` checkpoints still invalidates the sample. Named checkpoints preserve their phase, elapsed realtime, PSS in kB, and sampling duration. Periodic observations update the recorded peak, its phase and timestamp, and the sample count without retaining a growing in-process time series. The sample also records total PSS sampling time, phase-poll count and time, and any artificial phase-gate delay.

For every sample the report contains baseline PSS, sampled peak PSS, peak minus baseline, and recovery PSS. These are process-wide observations of the target app process, including Flutter, Kotlin, and Rust. Android Macrobenchmark also records `MemoryUsageMetric.Mode.Max`. Neither measurement is an instantaneous or enforceable memory bound; a sampled maximum can miss a higher peak between samples.

The `allActiveMembershipSamplingInterferenceDiagnostic` compares two process-cold membership samples against the same retained, manifest-verified representative fixture. The first uses the regular 100 ms periodic `Debug.getPss()` sampling; the second disables those periodic calls. Both keep phase-transition checkpoints, 10 ms phase polling, baseline and recovery checkpoints, and Macrobenchmark's `MemoryUsageMetric.Mode.Max`. Host admission requires one sample in each mode and separate process-instance IDs. The fixed on-then-off order can favor the second sample through cache warming, so one pair is preliminary evidence rather than a formal characterization set.

The instrumentation control runs the same measurement Activity, PSS sampler, phase polling, and report path for a fixed one-second window without issuing an ObserverV1 request. Its separate operation name allows its overhead to be compared with fresh and warm query samples. The sample records `controlWindowNs`, and its Macrobenchmark trace section covers that control interval. Native query timing remains separate from PSS sampling, phase polling, and report collection. For a phase-gated cancellation, `queryDurationNs` records the full operation interval, `phaseGateWaitNs` records the artificial coordination delay, and `queryDurationExcludingPhaseGateNs` records the interval after subtracting that delay. Missing or inconsistent cancellation timings invalidate the sample.

The benchmark APK appends one JSONL record per sample to its app-specific external files directory and logs the exact path. Each record keeps the run ID, profile, operation, mode, sample index, process-instance ID, fixture methodology and fingerprint, cache state, PSS checkpoints, phase-memory observations, native report, validity flag, and every invalidation reason. An unavailable phase observation has `available: false`, a reason, and a null checkpoint. Sample schema version 1 accepts phase observations and fixture metadata as optional fields, so earlier sample files remain readable. The report parser validates and preserves every source row. Invalid samples remain in the raw file and are excluded only from aggregate statistics. The aggregate report has its own schema version. Both the sample runner and outer characterization admission read that version from the report producer module before accepting extracted results. Generate an aggregate report on the host with:

```sh
python3 scripts/observer_measurement_report.py --input <samples.jsonl> --output <report.json>
```

The report groups valid samples by profile, operation, mode, terminal status, fixture methodology, cache state, native outcome, periodic PSS-sampling state, and metric. It reports median, nearest-rank p95, and maximum for each group. Fresh-minus-warm comparisons match profile, operation, terminal outcome, fixture methodology, native outcome, and PSS-sampling state. Cache state is the measured difference between the two modes, so each comparison records its fresh and warm cache states instead of requiring them to match. If a mode has multiple cache-state groups, the report records an exclusion rather than choosing one. Older rows without methodology or sampling metadata stay in `legacy-unspecified` or `unspecified` groups. The report retains the original sample rows, including invalid ones. PSS statistics describe sampled checkpoints; they do not establish a memory ceiling.

## Serialization, cancellation, and runtime teardown

Request serialization covers the complete ObserverV1 request envelope and four-byte frame. Response measurements cover the complete success and typed-failure envelopes and four-byte framing. The native report records result JSON serialization, envelope and frame serialization, body and frame sizes, lookup input count, and cancellation-request serialization. The measurement app returns the unframed response body through JNI; no socket transport is part of this slice. Each recorded body/frame pair is checked for the four-byte size difference.

The cancellation handle remains active through query-result JSON serialization inside one executor operation. Each V2 page and direct lookup opens and closes its snapshot while the worker remains occupied. Reports capture cancellation initiation, operation termination, the last snapshot release, interrupt retirement, cancellation-request serialization, and successful ordinary executor reuse. Cancellation is exercised during SQL, assembly, and serialization. Cancellation completion is accepted only when its lifecycle milestones and follow-up ordinary executor work are present. A queued cancellation is applied when the native operation registers its handle; an idle lifecycle event cannot cancel the next run.

The Android harness reports cancellation-gate wait separately. The gate is artificial coordination used to reach the requested phase; its delay is not attributed to production query work. If cleanup outlasts the five-second grace, the result is marked incomplete, the cancellation registration remains active, and the executor stays quarantined until cleanup finishes. Incomplete samples retain their invalidation reason and are not included in summary statistics.

An active sample keeps its immutable context until its terminal record is published. A replacement Activity waits for that record before applying a deferred intent. The record uses its own accessibility node, separate from fixture and runtime status, so later readiness updates cannot hide it from the instrumentation runner. If the Activity is recreated, it restores the last record until the next sample begins.

Initialized-runtime teardown is a separate fresh-process scenario. It calls the existing process-wide `ApplicationHost.general_shutdown()` path after runtime initialization and fixture verification. It records `runtimeTeardownDurationNs` around native shutdown, with a matching Macrobenchmark trace section, plus the shutdown result, the existing incomplete-drain flag, runtime readiness, process file-descriptor counts before and after shutdown and at recovery, and pre/post PSS. The teardown duration is included in aggregate reports. A stopped lifecycle state alone does not prove cleanup completed; a background reaper or incomplete drain is recorded as incomplete. This scenario is distinct from Activity background cancellation and does not model future production socket shutdown.

## Resource-bound evidence

Slice B adds pre-materialization admission checks to ObserverV1. The values below remain provisional implementation candidates. Production budgets remain unresolved.

| Resource | Provisional candidate | Admission point |
| --- | --- | --- |
| Request and response framing | Request body 16 KiB, request frame 16,388 bytes; response body 32 MiB, response frame body plus four bytes | Bounded parser, serializer, and framing writers |
| Retained history | 512 jobs | Request validation before history details are loaded |
| Active membership | 25,000 Games, pages of 128; resource-preflight batches of at most 16 Games; 16 identities per Game and 75,000 total | Request-wide SQL preflight, then same-snapshot per-Game and running-aggregate checks before each V2 detail read |
| Content and sources | 16 content rows per Game and 100,000 total; 16 sources per Game and 100,000 total | SQL count preflight |
| Metadata lists | 16 non-empty entries per list per Game and 100,000 per list in the result | SQL count preflight before metadata vectors are decoded |
| Provenance | 32 members per Game and 200,000 total across content and metadata provenance | SQL count preflight |
| Selected artwork | Nine rows per Game and 225,000 total | SQL count preflight before artwork details are loaded |
| Retained JobRun details | ScanRuns, requested roots, root outcomes, and exclusions: 16 per JobRun and 8,192 total; issue facts: 128 per JobRun and 65,536 total; direct Retry endpoints: two per JobRun | Per-JobRun and aggregate SQL preflight |
| GameRefresh intent | 25,000 intent identifiers and 824,999 bytes for the stored identifier list; this is separate from the 25,000-Game membership cap | Request validation and stored-container check |
| Scalar strings | 4,096 bytes per field, 16 KiB per parent, and 16 MiB across the operation | SQL byte-length preflight before materialization |
| Stored metadata containers | 64 KiB per Game and 16 MiB across the operation | Separate byte accounting for encoded metadata lists and provenance JSON |
| Nested detail encoding | 64 KiB per parent and 16 MiB total for retained-history details and full prior-ID Game details | Preflight before nested DTO construction; this encoding allowance does not cap the full active-membership payload |
| Error context | 10,240 bytes | Bounded typed-failure construction |
| Accounted observer-owned allocation | 128 MiB | Conservative preflight estimate plus fallible capacity reservation |

The 128 MiB value is an accounted observer-owned allocation ceiling, not a process-memory bound. Admission adds modeled Rust capacities and response-side JNI/Java reserves; SQLite's page cache, ART, Flutter, allocator metadata, and platform overhead remain outside the model. Stored metadata containers have separate byte limits in addition to the scalar-field cap. The request parser also enforces JSON depth and object-member limits. The accounting model does not guarantee allocator behavior or prevent an allocation failure.

`GetJob` reads authoritative counts and byte lengths before loading its detail projection. Full membership enumerates bounded pages, then checks stored resource counts in batches of at most 128 Games. Each batch is a separate executor work unit, so ordinary work can run between observer units. Before loading a Game's V2 identity detail, the query checks that Game and the running membership aggregate in the detail read's snapshot. The active Game projection is transient; its peak is charged once. Active identity results accumulate and receive a separate result-size charge. Full prior-ID details remain in the result and receive their own nested-detail and allocation charges. A limit failure returns a typed terminal result without partial membership data.

The query reserves known DTO vector capacities fallibly. SQL preflight accounts for active-detail shapes and the largest transient Game projection. It checks full prior-ID details against nested limits before the V2 read, then adds a DTO-size estimate before converting each result into `serde_json::Value`. The final response estimate includes active identity output, prior results, the response envelope, and four framing bytes. During serialization, the query-result JSON buffer and the serializer's owned `RawValue` copy can coexist with the envelope writer. The model charges two bounded geometric writer capacities plus one estimated response-sized copy. It sets each writer capacity to `min(max(2 × estimated_response_bytes, 64), 32 MiB)`, then adds the estimated response bytes. Framing happens after those serializer temporaries are released; its separate peak charges one writer capacity plus the estimated frame (`response bytes + 4`). JNI delivery happens after the frame is dropped and charges one response writer capacity, a checked modified-UTF-8 scratch reserve, a UTF-16 storage reserve, and 256 bytes for JNI object overhead. These phase peaks are compared, and the largest is charged. The Java reserve is part of this admission model even though it is not a Rust allocation. None of these estimates guarantee process-memory usage.

Retained history uses one operation-scoped, read-only SQLite connection and one coherent WAL transaction. The reader opens the initialized runtime's canonical database path and verifies the file identity, runtime generation, schema version, and user version before and after the read. It verifies WAL mode and sets `query_only=ON`, `cache_size=-8192`, `temp_store=FILE`, and `mmap_size=0`. Setup uses a 50 ms busy timeout; the active read uses zero. The connection closes with the request, and the snapshot closes before response serialization. No observer pool, write path, migration, or separate database lifecycle is created. Snapshot duration is bounded because an open WAL reader can hold checkpoint progress. Host regressions cover ordinary writes during a retained snapshot, checkpoint behavior, cancellation, database replacement, and runtime shutdown.

Admission reserves one observer-request slot and waits, within the request deadline, for already admitted ordinary work to drain. Once the queue is drained, the admission lock reserves the next queue position for the first observer unit, so later ordinary submissions cannot slip between the drain check and that unit. Ordinary work remains eligible between subsequent observer units. Observer requests do not enter a hidden queue, and only one request can be active. Cancellation wakes a waiting request. A queued no-op drain acknowledgement does not count as operation termination: the request retains ownership until work stops, the interrupt handler retires, and any snapshot closes. Host regressions cover ordinary priority, the first-unit reservation, cancellation cleanup, executor reuse, and shutdown.

The local suite covers limit boundaries, metadata and provenance accounting against SQLite, artwork admission, all four authoritative `GetJob` detail variants, resource growth between preflight and detail loading, cancellation phases, ordinary executor recovery, shutdown, and WAL checkpoint behavior. Release-mode host-scale qualification uses the approved representative and stress fixtures. Its result is recorded below. No Android build or physical Slice B measurement has run.
### Allocation accounting map

| Boundary | Check before materialization | Live allocation or charge |
| --- | --- | --- |
| JNI request conversion | Request body and frame limits, Java UTF-16 length checks before conversion, 14 KiB cumulative owned-string budget, and at most 256 prior IDs | Input strings and ID vectors use fallible reservations; the duplicate-detection set is reserved before insertion. JNI input copies are bounded but outside the Rust allocation charge |
| Membership page and cursor | Page size 128, 25,000-Game scope cap, per-field and per-parent scalar caps, and a one-MiB page-projection cap checked before owned row conversion | One page and cursor are transient. Accumulated Game IDs and identity bindings receive separate conservative charges in the membership estimate |
| Stored Game detail | SQL counts and encoded byte lengths for identities, content, sources, metadata, provenance, artwork, scalar strings, and nested collections are checked before the V2 detail projection is built | One full Game projection is live at a time; its largest SQL estimate is charged as `projection_peak_bytes`. Per-Game membership and identity indexes reserve fallibly before insertion |
| Active membership result | At most 25,000 Games, 16 identities per Game, 75,000 identities total, 16 content rows per Game, and the corresponding aggregate content cap | Serializer-backed fixed allowances cover each Game and identity record. SQLite `json_quote` byte counts cover scheme strings, and tests compare those lengths with Serde for escaping, BMP, supplementary, and NUL cases. The scheme-string contents are charged for three simultaneous copies: retained identity DTOs, the request-wide uniqueness index, and the largest live per-Game uniqueness index. Per-record reserves cover string headers and collection/index capacity. Prior details and transient projections receive separate charges. Encoded lengths and allocated-capacity reserves are tracked separately. |
| Prior Game IDs | At most 256 unique inputs, direct redirect resolution without chain chasing, and per-Game SQL preflight | Full found details remain in the result. Their nested bytes, DTO estimate, lookup allowance, and retained allocations are charged separately from active membership |
| Retained history | At most 512 jobs; per-job and aggregate ScanRun, root, exclusion, issue, and Retry limits; 64 KiB nested detail per parent and 16 MiB total | One read-only snapshot's Job details plus bounded response body and frame; the snapshot closes before serialization |
| Response serialization and framing | 32 MiB body, four-byte length prefix, writer cancellation checks, and the 128 MiB accounted-allocation ceiling | Admission takes the largest phase peak. The writer reserve is `min(max(2 × estimated response bytes, 64), 32 MiB)`. Serialization charges two such capacities plus one estimated response-sized copy. Framing charges one writer capacity plus the estimated body and four-byte prefix. Later JNI delivery charges one writer capacity, up to twice the checked modified-UTF-8 length plus its terminator, twice the response bytes for UTF-16 storage, and a 256-byte object reserve. The bridge records the frame size and drops the frame before JNI conversion. The model includes the response-side JNI/Java reserve but does not guarantee process-memory usage. |
### Earlier host-scale attempt

The Release-mode representative fixture seeded in 91.341 seconds. Validation of the retained fixture took 71.279 milliseconds. The full-membership request ended with `Executor(ObserverTimedOut)` after 234.197 milliseconds. It was in the SQL phase and had started no per-Game detail reads. The request deadline was 64 seconds and had not expired; the executor's bounded useful-work window for one SQL unit is 150 milliseconds. Cleanup completed: the snapshot was released, the interrupt retired, and the operation terminated.

The captured `EXPLAIN QUERY PLAN` for `membership_page_first` scans `idx_game_library_row_default_order` and runs correlated scalar subqueries with indexed lookups into Game, redirect, job, intent, membership, and source tables. The plan describes the query shape but does not identify which subquery consumed the work-unit window. This run therefore does not support query optimization or a deadline change.

This earlier run did not complete the approved representative workload. It did not observe request-wide resource-preflight timing, response sizes, the final accounted-allocation estimate, retained-history host results, or stress behavior. Its raw log is historical and is not evidence for the final correction candidate.

The final correction candidate's Release host-scale outcome and source binding are recorded in [`finalization-01/host-scale-result.json`](issue-76-slice-b-evidence/correction-20261204/finalization-01/host-scale-result.json), with the full console transcript beside it. The record identifies the first failed workload and marks later workloads as not run.

### Host evidence limits

Host readers reject oversized or incomplete evidence before admitting a run. Structured JSON is capped at 16 MiB. JSONL input is capped at 1 MiB per row, 16 MiB per file, and 330 rows. Rows that parse but are marked invalid remain in the report; malformed rows and overflow reject it. Captured stdout and stderr are each capped at 4 MiB.

Evidence inventory scans allow at most 512 files and 512 MiB total, with a 128 MiB per-file cap. Hashing and private-identifier scans use 64 KiB chunks and a 60-second monotonic deadline for an invocation tree. Recorded paths must resolve to regular files inside the approved repository root and cannot pass through symlinks. A scan deadline, missing file, byte limit, or path failure is recorded as incomplete evidence and prevents admission.

Subprocess output is drained without blocking either pipe. The collector sends termination after the command deadline, sends one force-kill after the existing grace period, then waits no longer than the cleanup bound. If the process or its output streams cannot be confirmed retired, the report records incomplete cleanup and cannot pass.

### Corrected Release host observations

The representative and stress runs reused retained SQLite fixtures after complete manifest verification. The fixture contents stayed unchanged across each run. Resource preflight handled no more than 16 Games per execution unit, while membership pages remained 128 Games. These are single Release-mode host observations, not Android qualification samples or statistical distributions.

The representative run completed 10,000 Games, 20,000 identities, and 64 prior-ID inputs in 2.77 seconds. It read all 10,000 Game details over 79 pages and 626 resource-preflight units. The measured response body was 6,233,201 bytes with a 6,233,205-byte frame; the checked response estimate was 7,024,192 bytes. Its phase-aware allocation peak was 43,125,409 bytes.

The response estimator uses measured field contents and serializer-backed fixed allowances: 216 encoded bytes per Game record and 181 per identity record, plus checked SQLite JSON-quoted scheme-string lengths, prior-result allowances, and outer fields. SQLite and Serde byte lengths agree for quotes, backslashes, control characters, BMP text, supplementary characters, and embedded NUL. The accounted peak is the maximum of the DTO-plus-serialization phase, the body-plus-frame phase, and the later JNI delivery phase. Persisted scheme and prior-detail JSON bytes bound the dynamic Unicode contribution; the envelope identifiers are validated as fixed-width lowercase hexadecimal. The JNI conversion allows up to 1.5× modified-UTF-8 expansion for that dynamic text and reserves up to twice the resulting encoded length plus a terminator for its temporary buffer. The UTF-16 Java storage reserve is tracked separately.

The stress observation completed 25,000 Games, 75,000 identities, and 256 prior-ID inputs. It returned all 75,000 identities after 25,000 revision-fenced detail reads. The query took 27.95 seconds: page enumeration took 377.6 ms, resource preflight 1.762 seconds, detail reads 25.079 seconds, assembly 310.1 ms, prior-ID resolution 45.9 ms, result JSON serialization 354.5 ms, envelope serialization 25.6 ms, and framing 612.9 μs. The fixture validated in 341.3 ms. Preflight used 1,564 units; the slowest took 74.4 ms, below the 150 ms shared-worker candidate.

The serialized result was 20,842,560 bytes; the complete response body was 20,842,898 bytes, and its frame was 20,842,902 bytes. The checked response estimate was 23,700,624 bytes. Phase peaks were 90,809,488 bytes for DTO plus serialization, 57,255,060 bytes for framing, and 132,032,185 bytes for JNI delivery. The final accounted peak was 132,032,185 of 134,217,728 bytes, leaving 2,185,543 bytes of modeled headroom. That narrow headroom is a characterization result, not a process-memory guarantee.

The same stress run read all 512 retained jobs in 197.1 ms and serialized a 715,769-byte response body with a 715,773-byte frame. One overlapped ordinary read waited 2.66 ms and used 47.6 μs of worker time while the full membership query ran; overlap was observed. In the SQL cancellation sample, cancellation began at 135.959 μs, the snapshot was released at 146.250 μs, the interrupt retired at 144.042 μs, and the operation terminated at 151.459 μs. Ordinary executor reuse then succeeded in 532.916 μs. These are single observations, so they do not establish latency percentiles, starvation absence, or the ordinary-operation acceptance gates. Detailed Release logs retain the raw timings, allocation components, and fixture verification.

### Targeted Android validation proposal

After the candidate and test delta receive technical review, build new measurement and Macrobenchmark artifacts. Bind each exact APK path and SHA-256 to the source fingerprint, signer, package identity, selected Gradle variant, Cargo feature set, and native-library hashes. Verify that both APKs use only the measurement package IDs and that ordinary and Qualification packages remain present and unchanged. Do not treat the generic `app-release.apk` filename as proof of an ordinary Release build. Use the designated KONKR under the approved operating conditions and the source-bound representative and stress fixtures.

Cover Readiness, every `GetJob` variant, retained history at its candidate cardinality boundaries, representative and stress full membership, prior-ID lookups, typed resource rejection, cancellation during queue wait/SQL/assembly/serialization, and initialized-runtime teardown. Verify fixture manifests before and after each run set; retain complete reports, process identity, traces, PSS, response and frame sizes, allocation estimates, and cancellation milestones. Measure WAL growth during retained-history reads, checkpoint recovery after snapshot release, concurrent ordinary writes, cancellation, and runtime shutdown.

For ordinary-work interference, collect 2,000 baseline and 2,000 verified-overlap observations for each operation class. Measure reads and writes separately, use matched fixtures and device conditions, and calculate nearest-rank p95 and p99. Apply the provisional gates of p95 at most 1.20 times baseline, p99 at most 1.50 times baseline, admission wait at most 250 ms, no starvation, and no observer-induced ordinary-operation failures. Use the predeclared noise-floor fallback for operations too fast for stable relative comparisons. The 250 ms value is a qualification gate, not a new ordinary-operation timeout.

Stop on the first invalid fixture, incomplete cancellation cleanup, missing mandatory evidence, observer-induced ordinary failure, starvation, operating-condition drift, or resource rejection of an approved characterized workload. Preserve the failed invocation and its evidence. Do not retry automatically. Review the candidate and this measurement scope before any physical run. Production budgets remain unresolved.

## Host validation and artifact review

Run the focused Rust tests from the repository root:

```sh
cargo test --manifest-path rust/crates/argus-infrastructure/Cargo.toml --features observer-measurement --test observer_measurement
cargo test --manifest-path rust/crates/argus-infrastructure/Cargo.toml --features observer-measurement --lib measurement_lookup_tests
```

Before any physical run, inspect both measurement APKs and both shipping variants at the artifact level. Verify package IDs, build variants, measurement class and JNI export isolation, Cargo feature selection, embedded native build records and library hashes, and signing provenance. Ordinary Release remains unverified if its authorized signing inputs and independent signer reference are missing. The owner granted standing authorization on 2026-11-28 for qualification on the designated KONKR Pocket Advance. The authorization remains active across rebuilt artifacts and qualification sessions; a rebuild or new session alone does not require renewed owner approval. Before each run, bind the exact candidate, APK hashes, signer, and policy pin, then match the device to the private B1 evidence and satisfy the preflight, package-isolation, evidence, stop, cleanup, and restoration requirements. Do not publish the device serial. The characterization counts remain measurement inputs rather than product limits. The authorization does not adopt production budgets or authorize Slice B, Slice C, contract activation, artifact repinning, or merge.

Source review and validation evidence live in `docs/qualification/issue-76-slice-a-evidence/`. The existing `physical-authorization-proposal.md` keeps its original checkpoint status and artifact identities. It is historical; the active authorization is in [the standing qualification record](issue-76-slice-a-evidence/diagnosis/current/measurements/methodology-correction-20261129/standing-qualification-authorization.json). The registered worktree also keeps build outputs under `flutter/build/issue76-slice-a-evidence/`. Git ignores the build directory, and the source manifest excludes the evidence directory. The manifest records each candidate's source paths, artifact hashes, and historical identities.

## Historical artifacts

These hashes identify artifacts built before the current methodology corrections. Their files and provenance remain in the earlier evidence bundle:

- Previous measurement app APK: `a27654585e95f8e1df035c820216dc0df21e6a171f756d7c46799da86ba6ef83`.
- Previous Macrobenchmark APK: `1d13c92781d1c71c6db5b575854df17504ae5535e25dc65a872a346d97247f2b`.
- Previous Qualification and Release-path APKs: `0c19b3843a52711811bb85717a1315da9449857592ea1165ae38e76cd5f3fbfc`.
- Earlier measurement APK: `48b22e17458768fb7e79fa3e724d2c24a0e8b38f87d8b8f6696ebf5f05952998`.
- Earlier Qualification APK: `51a8a29387f6af2760326b586cbe6fbd930eb377e54a3f07db57a343d7d4b35`.
- Pre-review candidate `2c946fa3e70156a7c00fe88e989a8c728f4f5bededf0694f73eb12222e3b14a8`: measurement app APK `843c87705740c9a925b62ad9799c70fa3ce83d1e6d8da8f150e9085980d7b61a`, Macrobenchmark APK `4efa54187d319340986a3a299e2bc4c81781ca0d0f03cbde27f2ec91ebca252f`, and Qualification APK `2e3c2c51c3ade0b3fd61b7c46ef9459bad179e85690d44a4e8d4ea28a9fc5df2`. The APKs and checksums remain in [the 2c946 archive](../../flutter/build/issue76-slice-a-evidence/historical/2c946fa3e70156a7/artifact-record.json).
- Earlier corrected candidate `0d5b02c8a35c00b6149ba2fbb0d509bb2f41e15fa18bb4aff7204d0f431bfbc8`: APK identities and provenance remain in [its inspection record](issue-76-slice-a-evidence/historical/0d5b02c-artifact-record/artifact-inspection.json).

## Peak-live allocation accounting

The response estimate and the allocation estimate cover different quantities. The response estimate uses bounded field contents and checked JSON encoded lengths, including the expansion caused by quotes, backslashes, control characters, and Unicode. Fixed DTO overhead is checked against the authoritative serializer. This estimate remains subject to the 32 MiB candidate response limit; the 128 MiB candidate allocation limit uses a separate peak-live model.

The allocation model includes collection backing storage and capacity, Game and identity DTOs, owned identity strings, uniqueness indexes, prior-ID inputs and nested results, transient page projections, result JSON, the response envelope and frame, and JNI delivery copies. It counts the two simultaneously owned copies of identity scheme strings used by the DTO and its uniqueness index. The per-Game tuple index is released before the request-wide membership index is built; that request-wide index is released before prior-ID resolution; active Game IDs are released before response serialization. The estimate is the largest sum of allocations that overlap in one execution phase, not the sum of every phase's peak. It describes a checked accounting model for supported capacities. It does not predict allocator metadata, fragmentation, or process PSS and does not establish a hard memory bound.

The latest Release-mode host reruns used the retained, manifest-verified fixtures. They provide one observation per profile and are not percentile estimates or replacements for the frozen Android characterization cohorts.

| Profile | Complete result | Estimated response | Result JSON | Response body / frame | Membership query | Accounted allocation peak |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Representative | 10,000 Games; 20,000 identities | 7,024,192 B | 6,232,863 B | 6,233,201 / 6,233,205 B | 4.369 s | 43,160,032 B |
| Stress | 25,000 Games; 75,000 identities | 23,700,624 B | 20,842,560 B | 20,842,898 / 20,842,902 B | 6.344 s | 132,032,185 B |

The stress response estimate exceeded the complete serialized body by 2,857,726 bytes in this run. The accounted peak was 2,185,543 bytes below the provisional 128 MiB limit. The modeled stress phase peaks were 66,323,951 bytes during membership assembly, 28,755,008 bytes during prior-ID assembly, 118,289,208 bytes during result serialization, and 132,032,185 bytes during JNI delivery. The last value includes the live response and delivery buffers covered by the model. None of these values establishes a process-wide memory ceiling.

The stress membership request returned all expected Games and identities, and the ordinary-work overlap diagnostic completed with executor reuse. The same host run then failed its Assembly-phase cancellation admission check: cancellation, snapshot-release, and interrupt-retirement timestamps did not satisfy the required Assembly ordering, even though the operation terminated and ordinary executor reuse was observed. That invocation remains failed as a complete host-scale cancellation check. Its raw record is preserved in `issue-76-slice-b-evidence/correction-20261205/accounting-lifetime/stress-membership-release.log`; earlier cancellation evidence remains historical and was not substituted for this result.
