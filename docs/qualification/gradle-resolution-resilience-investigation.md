# Gradle dependency resolution for the isolated Android Readiness probe

## 1. Recommendation

Keep production CI unchanged. If another implementation is justified, evaluate
one GitHub-native dependency archive with separate restore and save steps. Do
not enable it or add automatic retries on the strength of this investigation.

The current failure happens while Gradle configures the build. A compatible
seed could supply the missing metadata before task inventory. A fresh runner
without that seed still needs Maven Central. Neither earlier hosted attempt
published a usable entry. Today we also lack a verified storage budget and a
reviewed policy for executing restored plugin dependencies. The managed
providers bring additional state or broader reuse than this probe needs.

Revisit the decision when a trusted writer, an acceptable integrity policy and
space for a bounded experiment are established. The evidence needed to change
the recommendation is in section 6.

This is an L1 investigation under the [approved assurance record][contract]
and [development process v1.0.0][policy]. It covers the standalone job only.
The [qualification audit][audit] owns its own recovery and closeout. No result
here changes the disposition of an earlier run.

## 2. What failed

### 2.1. Same source tree, different executions

The [merged change][merge] narrowed host tests in the separate Android
qualification Release job. It retained full discovery in the canonical gate and
the [isolated probe][ci]. These three commits have tree
`58746c4431e47d72a5e34f969f5df0a88412fd5c` and workflow blob
`05deabc99519822aa4050586cf698b290314e592`.

| Checkout | Identity | Probe evidence |
| --- | --- | --- |
| [Branch push][head-run] | `a28be3cc19a271b1d3158eec44d5e10df575cdce` | Passed in 204 seconds. |
| [PR test merge][pr-run] | `e78aa38cdebcb91c3552b4ed5014b46149666acd` over base `1de0c208e1e2dbb9b52d1a4805d8182ab96042dc` | Passed in 167 seconds. The job executed 58 Gradle tasks. Host discovery reported 1,679 tests with two skips. The signed-copy verifier reported the test-merge SHA. |
| [Push to main][main] | `f251ffc052c00293396ac3360f45c9d390f0b400` | The probe failed in [attempt 1][m1], [attempt 2][m2] and [attempt 3][m3]. Seven other applicable jobs passed. The conditional native milestone was skipped. |

The PR's first [quality job][ndk] failed installing the NDK. The [second
attempt][pr2] reported all eight applicable jobs passing. Its probe and the
[third attempt's probe][pr3] carry the original timestamps and signed APK
digest. Count one PR probe execution. Job IDs alone would overcount it.

The successful PR probe and the three failed push probes used runner 2.338.2,
Ubuntu 24.04 image `20261129.29.1`, x64 Temurin 17.0.21-2, SDK 36,
build tools 36.0.0, Gradle 9.1.0-all and Android Gradle Plugin (AGP) 9.0.1.
All four logged `Cache mode: write`. None configured a Gradle dependency
restore or save.

On each failed push, `tasks --all` failed configuring the root buildscript
`classpath`. Each log contains 81 diagnostic lines matching a GET to
`repo.maven.apache.org` with status 429, including the
`org.jetbrains.kotlin:kotlin-stdlib:2.2.0` POM. Repeated dependency paths can
report the same error. The count does not measure requests. The shell printed
both commands, but exited on the first failure. The dry run did not complete.
The actual Gradle work, host discovery and signed-copy inspection were skipped.

[Sonatype][limits] describes aggregate consumption and [shared egress][egress]
as plausible explanations. The logs identify neither the egress address nor
the limiting window, the repository's contribution or the reason another
runner succeeded. They establish a dependency-resolution failure. They do not
establish a configuration regression or predict when a retry will succeed.

### 2.2. Earlier evidence covers a different dependency

The [earlier investigation][history] traced ordinary CI failures to
`org.robolectric:robolectric:4.16.1` through `shadows-framework` and
`nativeruntime` to `nativeruntime-dist-compat:1.0.18`. Gradle needed that
JAR on `probeUnitTestRuntimeClasspath` during
`:generateProbeUnitTestLintModel`, before test execution. Both incidents
involve Gradle's dependency cache. Their resolution stages and payloads differ.

1. The [first hosted pilot][pilot1] built the probe but recorded ten observer
   decode errors and lacked the required digest verification. Save was skipped.
2. The [second pilot][pilot2] passed inventory and dry run, then failed
   resolving the runtime artifact. Save was skipped again. The [concurrent
   ordinary job][ordinary] confirmed HTTP 429. The retained experimental
   evidence did not establish the HTTP status of either pilot's requests.
3. On macOS arm64, one isolated cold/warm pair reused a matching 659-file
   `modules-2` manifest (507,209,725 bytes). The warm trial avoided a
   159,128,857-byte target body transfer. Build times were 46.432 and 34.990
   seconds. Whole-probe times were 121.994 and 117.763 seconds. The cold and
   warm unsigned APK digests matched. These observations do not quantify
   hosted performance or the present classpath's transfer cost.

The [Owner's stop decision][stop] remains in force. No old pilot ref, ruleset,
observer or cache entry is needed for the proposal below.

## 3. Resolution, trust and integrity

### 3.1. What may be reused

The [plugin repositories][settings] are Google, Maven Central and the Gradle
Plugin Portal. Project dependencies use Google and Maven Central. The
[standalone build][build] declares AGP, JUnit 4.13.2 and Robolectric 4.16.1.
The Kotlin POM appears in the buildscript failure. It is not a new direct
dependency to add or repin.

1. Limit a candidate payload to public Gradle artifacts and matching
   repository metadata under `$GRADLE_USER_HOME/caches/modules-2`.
   [Gradle 9.1][deps] identifies repositories by URL, type and layout. Keep
   the directory structure and compatible metadata format. Omit `*.lock`
   and `gc.properties`. Check the actual archive membership, including any
   parent directory selected by a glob.
2. Keep the [wrapper distribution][wrapper] in `wrapper/dists` separate.
   Exclude JDKs, SDKs, init scripts, global properties, compiled scripts,
   transforms, configuration and task-output caches, the project's
   `.gradle/` and `build/`, credentials, keys, APKs and qualification records.
   Do not combine overlapping providers. Flutter SDK and Pub caches in
   other jobs supply no evidence about Gradle reuse.
3. Robolectric's [SDK resolver][robo] can fetch Android framework JARs into
   a Maven repository, ordinarily `~/.m2/repository`. Its existing-file path
   can bypass the download-time SHA-512 comparison. Exclude it. A Gradle
   offline check says nothing about that resolver, Android SDK installation
   or wrapper downloads.

### 3.2. Who can write

[GitHub cache scope][scope] permits reads from the current and default
branches and, for a PR, the base branch. A normal `pull_request` save is
scoped to `refs/pull/<number>/merge`. Only reruns of that PR can read that
entry. The base cannot inherit it. PR authors can read eligible base content,
and PR-scoped entries can still displace other entries through eviction.

1. **Service enforcement.** [GitHub's scoped cache token][mode] allows
   restore only with `read`, restore and save with `write`, save only with
   `write-only`, and neither with `none`. Job settings override workflow
   settings. `permissions: contents: read` governs a different token. Inspect
   the evaluated workflow and runner's effective mode. The
   `ACTIONS_CACHE_MODE` variable is exposed to JavaScript and container
   actions, not ordinary shell steps.
2. **First-party controls.** Use a read-only token and a restore-only action
   for the reviewed PR consumer. A skipped save or empty inventory alone
   cannot prove enforcement. A contributor can propose [workflow edits][prtrust]
   that change the effective mode. Even then, ordinary PR merge-ref scope
   protects the trusted base. Never promote a PR archive or execute PR code
   under a privileged base-ref writer.
3. **Other writers.** The [baseline workflow][workflow] is the only tracked
   workflow. It accepts push, PR and manual dispatch. The other Android jobs
   configure Java without Gradle caching. No overlapping Gradle publisher
   was found. Push and dispatch on the default branch can nevertheless
   receive write-capable tokens. Other jobs on the same ref can address the
   same cache. A key prefix is a naming convention, not an access boundary.
   Review every write-capable job, reusable workflow, input and action on the
   trusted ref before rollout. Check [event defaults and overrides][events],
   including privileged workflows that consume untrusted artifacts. Do not
   grant a low-trust trigger a write override.
4. **Writer admission.** Restrict publication to a reviewed repository,
   workflow and push on the exact authorized ref after every probe check
   succeeds. The token grants access for the job. A final save condition
   cannot constrain arbitrary earlier code with that token. At inspection,
   GitHub reported [main][branch] as unprotected and returned no applicable
   branch rules. Verify the actual review and writer controls before trusting
   a seed. A restricted test branch cannot establish production governance.

### 3.3. Integrity decision

The wrapper pins a version but omits `distributionSha256Sum`. The workflow
does not invoke wrapper-JAR validation. The probe has no dependency lockfile
or checked-in `gradle/verification-metadata.xml`. Gradle's normal checksums
and repository-aware storage help identify files. GitHub [does not sign or
verify cache contents][secure]. A restored buildscript can run before the
APK is inspected.

Keep the existing [artifact checks][verifier] intact. They verify the signed
test copy's content, certificate, package, manifest and embedded commit.
They cannot authenticate the plugin code that built it. Locking versions,
[checking the wrapper ZIP][zip], validating its launcher JAR and
[verifying plugin and module content][verify] serve different purposes.

Daniel must decide whether trusted writers plus ordinary resolution are
sufficient for sharing executable dependencies, or whether independently
reviewed verification metadata and wrapper checks are prerequisites. No such
controls were added here. If the accepted policy cannot detect a material
corruption risk before use, keep caching disabled. Compromised trusted
infrastructure and malicious upstream changes remain outside this assessment.

## 4. Maintained alternatives

The comparison uses the published revisions linked below. Each caching
option still depends on an initial successful online resolution and a usable
save. A cold miss falls back to the configured repositories. Public Ubuntu
runners in the incident supported Node 24 actions. The reviewed candidates
use that runtime and can keep the repository wrapper, Temurin 17 and AGP
pins. Compatibility here is a source assessment. None of these candidate
configurations ran in this investigation.

### 4.1. Gradle Actions 6.5.0

The [maintainer's guide][ga] describes GitHub Actions cache storage for
build state. The default Enhanced provider uses a [separately licensed
library][license]. Basic uses the open-source GitHub cache toolkit. Apply
GitHub's token and scope guarantees to GitHub storage only.

1. **Enhanced — defer.** The home archive includes `caches` and
   `notifications` by default, potentially including Kotlin DSL, transforms
   and local build-cache data. Filters can narrow the home portion. Downloads,
   `wrapper/dists`, generated Gradle API JARs and Java toolchains can have
   independent entries. Action-provisioned distributions are another path
   when requested. Deduplication, cleanup and summaries are useful. The
   [home key][gkey] combines protocol, OS, job, matrix/workflow hash and SHA.
   Fallback broadens to the same matrix/workflow, job, then OS. Strict
   matching limits cross-job home restores. It does not document complete
   input compatibility or the scope of every independently stored artifact.
   We cannot establish a dependency-only payload or one-entry storage bound.
2. **Basic — reject for this job.** The [implementation][basic] archives
   the entire Gradle home `caches` and `wrapper` directories. Its
   `setup-java` key uses OS, architecture, Gradle and a hash of build
   scripts, wrapper properties, selected build logic and version files.
   The list omits `gradle.properties` and a job discriminator. There are no
   explicit restore prefixes, path filters, cleanup or artifact deduplication.
   Each new key costs another whole archive. A shared key format does not
   establish shared contents or a compatible cache version.
3. **Write policy.** Both default to read-only outside the default branch.
   Explicit read-only mode suppresses provider saves. Enhanced write-only
   overrides that setting. The [post hook][gmeta] runs unless cancelled.
   [Completion][gpost] calls the save path. Basic ignores the build results.
   Cleanup on success does not guarantee save only after host and signing
   success. A default-branch dispatch is also distinct from an approved push.
4. **External — no standalone solution.** It delegates storage. A separate
   backend would need its own authenticated writer, read scope, eviction,
   integrity and cost guarantees. GitHub's token does not constrain an
   independent service. No external backend is proposed.

[Changes since 6.4.1][grel] include checks for action-provisioned Gradle
distributions and wrapper-validation fixes. Default wrapper-JAR validation
would add a check. Neither it nor the provisioning change supplies the missing
checksum for this job's own `gradlew` download.

### 4.2. Setup Java — defer

The [observed v4 revision][java4] would cache both `~/.gradle/caches` and
`~/.gradle/wrapper` if enabled. [Version 6.3.0][java] makes
`cache-path` configurable. It can narrow the primary path to `modules-2`
without changing the key. The key includes runner OS, Node architecture,
package manager and dependency-file hash, with no job or JDK identity.
The default hash includes Gradle scripts, properties, wrapper properties and
selected build logic and version files. `cache-dependency-path` can replace
that list. No dependency restore prefixes are supplied.

A separate `~/.gradle/wrapper` entry uses the wrapper-properties hash.
Dependency caching also enables [JDK caching][jutil] by default. When used,
[JDK tool-cache entries][jdk] include distribution, architecture, version,
source and verification policy in their identity. [Resolution metadata][jres]
under `RUNNER_TEMP/setup-java-jdk-resolution` uses request identity and a
freshness bucket with prefix fallback. `cache-jdk: false` disables JDK
caching. It does not remove the wrapper entry.

[Post-job saving][jpost] checks job success and `cache-read-only`. Set the
latter explicitly for consumers. Otherwise successful jobs can save missed
entries within their GitHub scope. Best-effort saves need positive confirmation.
This approach adds an action upgrade, multiple storage lifecycles and a
wrapper trust decision for a single dependency problem.

### 4.3. Split GitHub cache actions — preferred future candidate

[Restore][restore] and [save][save] at version 6.1.0 offer the narrowest
reviewable boundary. Keep Java setup caching off. Restore only an isolated
copy of the approved dependency payload before the first Gradle invocation.
A separate final save allows an explicit success, repository, event and ref
check. Avoid a combined post-job save.

1. Use a fixed probe-specific namespace and format revision, runner OS and
   architecture, Temurin identity, wrapper version and a digest of all
   effective resolution inputs. Include settings and repository order, build
   scripts, Gradle properties, wrapper configuration and relevant build logic,
   catalogs, locks and verification files when present. Check that required
   inputs exist. Reassess any new source of coordinates. Record commit and
   workflow identity separately so an unrelated source change need not
   create another archive.
2. Require exact primary and matched keys, compatible path/compression version
   and trusted ref provenance. Supply no broad restore keys. Reject partial
   matches, foreign entries and ambiguous origins. GitHub entries are
   immutable. Save once per compatible miss. Rotate the namespace for
   quarantine or a format change. Budget for old and new entries coexisting.
3. The [restore outputs][outputs] distinguish an exact hit, another match
   and an unset miss. The [bundled toolkit][toolkit] can warn on a transfer
   or extraction error and return no usable key. A green step or missing
   output cannot prove a clean miss. Check diagnostics and actual extracted
   state. Confirm publication by matching the save log and service entry.
4. The [extractor][extract] invokes tar from the workspace. A configured
   cache path alone cannot confine extraction. Establish trusted origin
   before restore and verify what the producer archives. If an extraction
   fails or its effects are uncertain, stop that job. Deleting the intended
   staging directory cannot prove the workspace is clean.

This costs a full archive per new key and requires maintaining the input
list and recovery logic. It adds no dependency authentication. Its advantage
is explicit control of payload, invalidation and publication.

### 4.4. Retry and no change

1. **Classified retry — defer.** Consider at most one delayed repeat of
   `tasks --all` after an unambiguous Maven Central HTTP 429 during root
   classpath resolution, before any tasks run. Require an observable
   recovery signal or approved cooldown within a fixed job budget. Honor
   any longer upstream delay by stopping. No immediate repeat, broad text
   match, whole-job retry or retry of a mixed, integrity, test, lint, build,
   signing or verification failure. Keep the original failure. No reliable
   cooldown is established here. Repeated configuration may amplify traffic
   and a later pass cannot measure cache benefit.
2. **No change — retain.** No new shared state, storage or retry traffic.
   Each fresh runner remains exposed to upstream availability. Reconsider
   when the prerequisites in sections 3 and 6 can be met. Mirrors, proxies
   and self-hosted runners would introduce new infrastructure and trust
   obligations outside this decision.

## 5. Cold start and recovery

| Condition | Required response in a future implementation |
| --- | --- |
| First seed or confirmed miss | Start clean and resolve normally. A trusted writer can publish only after all checks and the approved integrity checks pass. Empty, partial or failed builds never seed a consumer. |
| Evicted, stale or incompatible entry | Discard the candidate and follow the clean miss path. A PR stays read-only. The next eligible trusted push can reseed. |
| Download error, partial extraction or ambiguous match | Keep the restore separate from the active home. Reject the entire staging area. Proceed clean only if isolation is certain. Record the restore error and withhold publication. Otherwise stop. |
| Suspected corruption, wrong provenance or checksum failure | Fail closed, preserve diagnostics and stop use of the namespace. Review the cause before a fresh, authorized seed. Successful extraction cannot detect all semantic corruption. |
| Save failure, collision or unknown publication | Preserve the build result separately. Do not declare a seed until the stored entry and writer can be identified. |
| Maven Central unavailable | A complete compatible hit may satisfy some requests. If any required artifact remains unavailable, fail the affected gate. Never use an incompatible archive, skip work or publish an incomplete seed. |

A trusted producer has to reach the upstream repositories at least once.
Eviction can recreate exactly that dependency. No cache guarantees a fully
offline Android job. To back out, stop reads and writes, return to the
unchanged resolution path and let isolated entries expire. Preserve failed
attempts and never delete unrelated entries.

## 6. Proposed validation if separately authorized

### 6.1. Scope and budget

One candidate, two experimental workflow runs, three sequential fresh Ubuntu
probe jobs, at most one seed publication, no reruns. Use a new restricted
base ref and a real, reviewed, unprivileged PR against it. Keep production
and earlier pilot resources out of the experiment. Preapprove the exact refs,
writer permissions, byte and runner budgets, ordinary CI triggered by the
events, and the integrity decision. If any boundary cannot be met, do not
start.

| Execution | Controls | Required evidence |
| --- | --- | --- |
| A. Trusted push | Reviewed immutable source, new empty namespace, clean home and workspace. Verify no eligible prior entry. Allow only the designated writer to publish. | Resolve online from cold and pass every gate. Verify the allowed payload and its integrity. Match the final save to a service ID, key, version, ref, creation time and size. Stop unless the seed is confirmed. |
| B. PR hit | Same effective inputs and toolchain. Verify a fresh Gradle home before restore, no preloaded project state, alternate dependency cache, daemon, injected repository or competing provider. Use `cache-mode: read` and restore only. | Bind the exact extracted entry to A. Before any online Gradle invocation, run the probe wrapper with `--offline buildEnvironment`. Require successful configuration and the resolved classpath, including the affected Kotlin dependency and any selected version. Reject unresolved nodes. Then run the unchanged sequence. |
| C. PR invalidation and miss | Fresh runner at B's PR merge SHA. Use the same read-only mode. Exercise the actual key builder on an isolated copy of the resolution inputs. First reproduce B's key. Change only the copied `gradle.properties` by adding an inert comment. Use the resulting key for the lookup. Keep the build checkout unchanged. | Require the predicted digest change, absence of fallback to A, a confirmed miss, clean online recovery, every gate passing and no save even after success. Record the input delta and both keys. |

The [native dependency report][graph] and [offline mode][deps] test whether
the restored home can supply the buildscript classpath. Account for the
wrapper download separately. A hit alone proves restoration only when the
archive was actually extracted. A resolved offline graph with no other source
supports classpath reuse. Neither result measures total network savings.
If the selected dependency or its source cannot be established, mark reuse
inconclusive. Do not add an observer.

C establishes sensitivity to the one changed input and recovery from that
miss. A namespace-only miss would establish recovery alone. Review remaining
key inputs separately. Neither case simulates real eviction, proves every
input is covered or measures the frequency of throttling. Verify the actual
PR workflow, effective token, save conditions and before/after inventory on
both PR jobs. A miss avoids confusing a provider's exact-hit save suppression
with read-only enforcement. No active write challenge is needed.

### 6.2. Required evidence in every job

1. Record repository, checkout SHA and tree, head/base/test merge, workflow
   blob, resolved action SHAs, event/ref, run ID, attempt, job, runner image,
   JDK, Gradle, AGP and SDK. Include cache path, input digest, requested and
   matched keys, mode, entry identity, timings and bytes where exposed.
2. Run `tasks --all`, then `testProbeUnitTest lintProbe assembleProbe --dry-run`,
   followed by the real three tasks. Check inventory, test results, lint
   outcome and fresh unsigned APK. Distinguish expected dry-run skips from
   missing execution, task-output hits or stale project results.
3. Retain full `unittest` discovery in `scripts/android_qualification`.
   Record counts and skip reasons where available. The historical counts
   describe one revision. Never substitute the focused Release packaging
   module for [full discovery][host].
4. Preserve [disposable signing][sign] under private runner temporary
   storage, certificate verification, manifest and inventory checks,
   embedded `probe` variant and exact `GITHUB_SHA`, and key cleanup. Record
   unsigned and signed digests separately. The APK embeds its checkout SHA
   and the signer is disposable, so equal source trees need not produce
   identical signed bytes. No release or device claim follows.

Stop on the first failed or inconclusive required assertion, unexpected write,
unsafe payload, identity drift, exhaustion of an approved limit or need for
broader evidence. Record failures, skips, missing data and unrun executions.
A later implementation must separately establish its production writer
boundary. No performance threshold or reliability estimate follows from
three jobs.

## 7. Costs, limits and disposition

1. **Investigation.** Existing logs, source and documentation only. Zero new
   hosted experiments, experimental writes, local benchmark pairs or custom
   observers. Ordinary repository validation and review are separate.
2. **Ordinary validation.** The [branch push][push] used 5,897 aggregate job
   seconds (98 minutes 17 seconds) across eight applicable jobs. The [first
   main attempt][mainrun] used 5,727 (95 minutes 27 seconds). These sums
   include parallel jobs on different operating systems. They are neither
   wall time nor billed minutes. A documentation push and PR can each
   trigger the full workflow. Keep the canonical checks and the existing
   conditional job. Do not dispatch additional runs to recover the audit.
3. **Future pilot.** Three jobs at the observed 167–204 seconds each suggest
   501–612 runner-seconds before restore/save, offline inspection and any
   extra cold-resolution cost. This planning range is not a cap. Count
   ordinary workflows separately. One cold seed, one restore and one clean
   miss still leave two jobs exposed to cold downloads. In the prior local
   pair each trial separately downloaded a 721,155,298-byte distribution
   and accumulated 126,901,498 bytes in the SDK resolver's Maven repository.
4. **Storage.** The earlier snapshot held six entries totaling 5,941,195,572
   bytes. At 2026-12-12 01:01 UTC the [repository inventory][inventory]
   returned 15 Flutter SDK/Pub entries. The table preserves the snapshot
   because the live list changes.

| Ref | Entries | Stored bytes |
| --- | ---: | ---: |
| `refs/heads/main` | 6 | 5,936,703,473 |
| `refs/heads/codex/issue-76-clean-source-candidate` | 6 | 5,936,619,994 |
| `refs/pull/96/merge` | 3 | 174,658,943 |
| Total | 15 | 12,047,982,410 |

Both repository [storage][storage] and [retention][retention] limit requests
returned HTTP 402. GitHub documents [defaults][cost] of 10 GB and seven days
of inactivity, with eviction by oldest access. The snapshot cannot establish
configured capacity, free space, billing, or retention. Local expanded bytes
are not compressed service bytes. Refresh usage, account for concurrent
writes and old keys, and obtain an approved bound on additional storage and
eviction risk before a pilot. Do not assume the earlier budget carries over.

## 8. Assurance trace

| Obligation | Evidence and boundary | Level | Gate |
| --- | --- | --- | --- |
| 4a | Section 2 separates ordinary and experimental results and the two resolution stages. | L1 | Integration-required |
| 4b | Sections 3–4 compare actual provider paths, keys and alternatives. | L1 | Integration-required |
| 4c | Sections 3–4 distinguish writer authority, cache scope and integrity decisions. | L1 | Integration-required |
| 4d | Section 5 covers clean recovery, corruption and outage behavior. | L1 | Integration-required |
| 4e | Section 6.2 maps the unchanged gates to required observations. | L1 | Integration-required |
| 4f | Section 6 specifies the proposed experiment, identities, limits and stop rules. | L1 | Integration-required |
| 4g | Section 7 separates measured costs, estimates and unavailable limits. | L1 | Exploratory |
| 4h | A separate non-authoring reviewer must assess the full candidate and corrections. Record the exact revision and findings with the review. | L1 | Integration-required |
| 4i–4j | New hosted campaigns and repeated product, physical or release qualification are excluded. | — | Excluded |

The investigation recommends no change. This trace identifies the evidence
for review. It does not confer implementation, integration or release approval.

[contract]: https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/98#issuecomment-7640283367
[policy]: https://github.com/danielbyon/development-process/blob/7d4c601f1bd11092c845d7f0380b9686ac6ef7f6/docs/PROCESS.md
[audit]: https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/95
[merge]: https://github.com/whatobiplays/Argus-ROM-Toolkit/pull/97
[ci]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/.github/workflows/ci.yml#L507-L557
[head-run]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870802834/job/150286433242
[pr-run]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870813413/job/150286474655
[main]: https://github.com/whatobiplays/Argus-ROM-Toolkit/commit/f251ffc052c00293396ac3360f45c9d390f0b400
[m1]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48888737553/job/150349395985
[m2]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48888737553/job/150374169573
[m3]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48888737553/job/150388334826
[ndk]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870813413/job/150286474910
[pr2]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870813413/attempts/2
[pr3]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870813413/job/150385715245
[limits]: https://central.sonatype.org/faq/429-error/
[egress]: https://central.sonatype.org/faq/429-shared-egress/
[history]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/docs/qualification/gradle-dependency-caching-investigation.md#L58-L116
[pilot1]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/46138508708
[pilot2]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/46158618700
[ordinary]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/46158618947
[stop]: https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/93#issuecomment-7244199701
[settings]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/android-readiness-probe/settings.gradle.kts
[build]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/android-readiness-probe/build.gradle.kts
[deps]: https://docs.gradle.org/9.1.0/userguide/dependency_caching.html
[wrapper]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/android-readiness-probe/gradle/wrapper/gradle-wrapper.properties
[robo]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/docs/qualification/gradle-dependency-caching-investigation.md#L108-L116
[scope]: https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#restrictions-for-accessing-a-cache
[mode]: https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#controlling-cache-access-with-cache-mode
[prtrust]: https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#risks-of-pull_request_target
[workflow]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/.github/workflows/ci.yml
[events]: https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#cache-access-for-low-trust-workflow-triggers
[branch]: https://api.github.com/repos/whatobiplays/Argus-ROM-Toolkit/branches/main
[secure]: https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#best-practices-for-using-caches-securely
[verifier]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/scripts/android_qualification/readiness_probe_artifact.py#L16-L86
[zip]: https://docs.gradle.org/9.1.0/userguide/gradle_wrapper.html
[verify]: https://docs.gradle.org/9.1.0/userguide/dependency_verification.html
[ga]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/docs/setup-gradle.md#L121-L147
[license]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/DISTRIBUTION.md
[gkey]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/docs/setup-gradle.md#L227-L288
[basic]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/sources/src/cache-service-basic.ts
[gmeta]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/setup-gradle/action.yml
[gpost]: https://github.com/gradle/actions/blob/e8fca55a592a1b6a1217db26eec54c8faaf5aceb/sources/src/setup-gradle.ts#L67-L116
[grel]: https://github.com/gradle/actions/releases/tag/v6.5.0
[java4]: https://github.com/actions/setup-java/blob/cf277c60eb25467037889841efdb72551f06f6c3/src/cache.ts#L31-L45
[java]: https://github.com/actions/setup-java/blob/d1374f8ac74474200d16ef8ecee22c7ae7a51880/src/cache.ts
[jutil]: https://github.com/actions/setup-java/blob/d1374f8ac74474200d16ef8ecee22c7ae7a51880/src/util.ts#L44-L48
[jdk]: https://github.com/actions/setup-java/blob/d1374f8ac74474200d16ef8ecee22c7ae7a51880/src/jdk-cache.ts
[jres]: https://github.com/actions/setup-java/blob/d1374f8ac74474200d16ef8ecee22c7ae7a51880/src/jdk-resolution-cache.ts
[jpost]: https://github.com/actions/setup-java/blob/d1374f8ac74474200d16ef8ecee22c7ae7a51880/src/cleanup-java.ts#L31-L55
[restore]: https://github.com/actions/cache/blob/55cc8345863c7cc4c66a329aec7e433d2d1c52a9/src/restoreImpl.ts
[save]: https://github.com/actions/cache/blob/55cc8345863c7cc4c66a329aec7e433d2d1c52a9/src/saveImpl.ts
[outputs]: https://github.com/actions/cache/blob/55cc8345863c7cc4c66a329aec7e433d2d1c52a9/restore/action.yml
[toolkit]: https://github.com/actions/cache/blob/55cc8345863c7cc4c66a329aec7e433d2d1c52a9/dist/restore-only/index.js#L94490-L94530
[extract]: https://github.com/actions/cache/blob/55cc8345863c7cc4c66a329aec7e433d2d1c52a9/dist/restore-only/index.js#L94079-L94131
[graph]: https://docs.gradle.org/9.1.0/userguide/viewing_debugging_dependencies.html
[host]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/flutter/test/architecture/android_host_contract_test.dart#L185-L225
[sign]: https://github.com/whatobiplays/Argus-ROM-Toolkit/blob/f251ffc052c00293396ac3360f45c9d390f0b400/docs/qualification/android-readiness-probe.md#L47-L53
[push]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48870802834/attempts/1
[mainrun]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48888737553/attempts/1
[inventory]: https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/caches
[storage]: https://docs.github.com/en/rest/actions/cache#get-github-actions-cache-storage-limit-for-a-repository
[retention]: https://docs.github.com/en/rest/actions/cache#get-github-actions-cache-retention-limit-for-a-repository
[cost]: https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#usage-limits-and-eviction-policy
