# Qualification audit and remediation

[Issue #95](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/95) audits
qualification against baseline `1de0c208e1e2dbb9b52d1a4805d8182ab96042dc`.
The [approved assurance record](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/95#issuecomment-7632458013)
defines the evidence and gates. The [approved plan disposition](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/95#issuecomment-7633261577)
records the implementation decisions under
[development-process v1.0.0](https://github.com/danielbyon/development-process/blob/7d4c601f1bd11092c845d7f0380b9686ac6ef7f6/docs/PROCESS.md).
Historical tasks retain their own pins and approvals.

## 1. Change the deterministic runner

`just test-deterministic-qualification` runs the offline Rust and Flutter
suites in that order and writes their combined output to
`build/deterministic-qualification/test.log`. When both prerequisite tools
are present, it attempts each suite. A failed change to the Flutter working
directory fails the Flutter step before invoking Flutter. The runner writes
`result=PASS` to `qualification.txt` and exits zero only if both steps
succeed. Otherwise it records `result=FAIL|exit_code=<status>` and returns
the first nonzero step status. Missing `rustup` or `fvm` produces
`result=NOT RUN` with a reason and exit status 2.

Previously, a successful Flutter invocation could mask a Rust failure.
The subprocess regression runs the production script with controlled tools
and verifies statuses, working directories, commands and logs. Historical
false-PASS impact remains unestablished. Canonical CI runs the two suites
through separate recipe lines.

## 2. Narrow the packaging job's host test invocation

The Android Qualification Release packaging job runs the packaging module,
including its conditional real Flutter payload checks. Both the canonical
quality gate and the isolated Readiness probe still run full host discovery.
The packaging job continues to initialize Gradle and the SDK, reject missing
production signing inputs, build the Qualification APK, verify provenance and
upload the verified artifact. This keeps synthetic rejection cases for wrong
signers, bad provenance and measurement payloads alongside actual APK
verification. The omitted non-packaging repeat supplied no identified unique
evidence from the initialized environment. Future tests that require that
environment need an explicit entrypoint there.

The previous packaging host test step took 58 seconds in the
[baseline CI run](https://github.com/whatobiplays/Argus-ROM-Toolkit/actions/runs/48708956782).
The savings from the focused invocation are unmeasured.

## 3. Retain distinct qualification evidence

1. Retain observer protocol, peer policy, lifecycle and host oracle checks.
   They cover default-OFF Diagnostics, bounded read-only requests and rejection
   of stale, incomplete or misbound evidence. B1 passed on the selected build.
   B2 remains `NOT_RUN` and requires the exact reviewed production observer
   artifact and separate session admission. #75, #77, #78 and #79 retain their
   host evidence, accessibility, physical integration and activation obligations. [Issue #74](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/74)
2. Retain resource enforcement tests and the separately admitted observations
   under [D1–D6](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/76#issuecomment-7569131806).
   Controlled tests check limits and cancellation. Actual memory, latency and
   cleanup observations apply to their respective artifacts and cohorts.
   Refresh only invalidated claims. The removed statistical campaign, storage
   floor and admission-wait gate yield no savings attributable to this audit.
3. Retain Rust recovery and revision tests, Flutter lifecycle and presentation
   tests, and host oracles. They cover stale views, duplicate work and lost
   committed state. Physical AND-04/AND-05 and latency acceptance remain with
   [#28](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/28).
   [#57](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/57) retains
   the blocked C5 membership observation and its 23 unrun dependent cases.
   Backend membership and complete accessible UI traversal each need evidence.
4. Retain provider contracts, archive bounds and source recovery tests.
   [#29](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/29) retains
   live provider identity and credential checks. Independently prepared
   malformed inputs and intact control records remain with
   [#33](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/33).
   [#34](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/34) retains
   both reversible source-path and permission simulations and must verify
   restoration. Physical media removal is supplemental.
5. Retain signed artifact verification, deterministic readiness, and release
   smoke and accessibility gates. [PR #96](https://github.com/whatobiplays/Argus-ROM-Toolkit/pull/96)
   records static evidence for the inspected APKs. Actual installation and
   startup, macOS credential isolation, keyboard and VoiceOver behavior, and
   release readiness keep their separate evidence requirements under #37–40.
   A valid artifact or a missing owner verdict cannot establish readiness by
   itself.

## 4. Carry forward existing dispositions

The generalized Q7 graph and alias handling, WindowManager acquisition and
projection, and obsolete tests remain deferred under
[#74](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/74). Formal B1
used the fixed Activity Manager reader, package-scoped process evidence and
independent owner observation. The fixed reader still uses the bounded
Activity Manager transport shared with Q7, and recovery uses the Q7 target
reference for a narrow legacy admission decision. The exploratory entrypoints
and validators also handle historical records whose private consumers may sit
outside the repository.

Preserve `argus-q7-exploratory-v2` and
`argus-q7-window-displays-exploratory-v1`. Recorded Activity Manager identities
accept the historical three-, four-, five- and six-file digest sets.
WindowManager requires the six-file set, including the projection source.
Fresh acquisition verifies the current commit and actual source hashes.
Follow-up review must preserve these checks, opaque aliases, rejection of
incomplete output and the supported record readers. Until that review is
complete, additional maintenance is the cost of keeping the compatibility
paths.

[#93's no-change decision and campaign stop](https://github.com/whatobiplays/Argus-ROM-Toolkit/issues/93#issuecomment-7244199701)
remain in effect. Historical failures and unavailable evidence retain their
recorded outcomes.
