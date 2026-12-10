package com.argusromtoolkit.observermeasurement

import android.content.Intent
import android.os.SystemClock
import android.util.Log
import androidx.benchmark.macro.CompilationMode
import androidx.benchmark.macro.ExperimentalMetricApi
import androidx.benchmark.macro.MemoryUsageMetric
import androidx.benchmark.macro.Metric
import androidx.benchmark.macro.TraceSectionMetric
import androidx.benchmark.macro.junit4.MacrobenchmarkRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.uiautomator.By
import androidx.test.uiautomator.UiDevice
import androidx.test.uiautomator.Until
import com.argusromtoolkit.argus.awaitObserverTerminalReport
import com.argusromtoolkit.argus.ObserverMeasurementWarmupSession
import com.argusromtoolkit.argus.ObserverMeasurementTimeoutPolicy
import com.argusromtoolkit.argus.ObserverMeasurementAppOpsSnapshot
import com.argusromtoolkit.argus.isObserverMeasurementWarmProcess
import com.argusromtoolkit.argus.parseObserverMeasurementAppOps
import com.argusromtoolkit.argus.parseObserverMeasurementAppOpsSnapshot
import com.argusromtoolkit.argus.parseObserverMeasurementSampleCountArgument
import com.argusromtoolkit.argus.withObserverMeasurementAppOpsVerifiedRun
import com.argusromtoolkit.argus.observerTerminalStatusMatches
import com.argusromtoolkit.argus.observerReportIsAlreadyPersisted
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.util.UUID

/** Measures the isolated ObserverV1 build through its normal application runtime. */
@OptIn(ExperimentalMetricApi::class)
@RunWith(AndroidJUnit4::class)
class ObserverResourceBenchmark {
    @get:Rule
    val benchmarkRule = MacrobenchmarkRule()

    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val device = UiDevice.getInstance(instrumentation)
    private val arguments = InstrumentationRegistry.getArguments()
    private val timeoutPolicy = ObserverMeasurementTimeoutPolicy.fromArguments { name ->
        arguments.getString(name)
    }

    /** Describes one operation and its expected terminal outcome in a diagnostic sequence. */
    private data class MeasurementStep(
        val operation: String,
        val expectedStatus: String,
        val cancelPhase: String? = null,
        val cancelOnLifecycle: Boolean = false,
        val periodicPssSamplingEnabled: Boolean = true,
        /** Optional request budget for a closed deadline probe. */
        val nativeRequestBudgetMs: Long? = null,
    )

    @Test
    fun readiness() = measure(OP_READINESS)

    @Test
    fun getJob() = measure(OP_GET_JOB)

    @Test
    fun retainedRefreshHistoryFreshProcess() =
        measure(OP_RETAINED_HISTORY, sampleMode = MODE_FRESH, iterations = freshSamples)

    @Test
    fun retainedRefreshHistoryWarmed() =
        measure(OP_RETAINED_HISTORY, sampleMode = MODE_WARM, iterations = warmedSamples)

    /** Samples each primary operation in one process-cold run against the retained fixture. */
    @Test
    fun primaryFreshProcessCharacterization() = measureSequence(
        List(freshSamples) {
            listOf(
                MeasurementStep(OP_CONTROL, STATUS_CONTROL_COMPLETE),
                MeasurementStep(OP_RETAINED_HISTORY, STATUS_COMPLETE),
                MeasurementStep(OP_ALL_ACTIVE_MEMBERSHIP, STATUS_COMPLETE),
            )
        }.flatten(),
        sampleMode = MODE_FRESH,
    )

    /** Warms both query operations once before recording samples in the same process. */
    @Test
    fun primaryWarmedRetentionMembershipCharacterization() = measureSequence(
        List(warmedSamples) {
            listOf(
                MeasurementStep(OP_RETAINED_HISTORY, STATUS_COMPLETE),
                MeasurementStep(OP_ALL_ACTIVE_MEMBERSHIP, STATUS_COMPLETE),
            )
        }.flatten(),
        sampleMode = MODE_WARM,
    )

    @Test
    fun missingJobFailure() =
        measure(OP_GET_JOB_MISSING, expectedStatus = STATUS_TYPED_FAILURE)

    /** Runs the fresh-process diagnostic set against one prepared fixture. */
    @Test
    fun diagnosticsCharacterization() = measureSequence(
        List(diagnosticSamples) {
            listOf(
                MeasurementStep(OP_READINESS, STATUS_COMPLETE),
                MeasurementStep(OP_GET_JOB, STATUS_COMPLETE),
                MeasurementStep(OP_GET_JOB_MISSING, STATUS_TYPED_FAILURE),
                MeasurementStep(
                    OP_EXECUTOR_CONTENTION,
                    STATUS_EXECUTOR_CONTENTION_COMPLETE,
                    cancelPhase = PHASE_SQL,
                ),
                MeasurementStep(
                    OP_ALL_ACTIVE_MEMBERSHIP,
                    STATUS_CANCELLED_REUSED,
                    cancelPhase = PHASE_SQL,
                ),
                MeasurementStep(
                    OP_ALL_ACTIVE_MEMBERSHIP,
                    STATUS_CANCELLED_REUSED,
                    cancelPhase = PHASE_ASSEMBLY,
                ),
                MeasurementStep(
                    OP_ALL_ACTIVE_MEMBERSHIP,
                    STATUS_CANCELLED_REUSED,
                    cancelPhase = PHASE_SERIALIZATION,
                ),
                MeasurementStep(
                    OP_ALL_ACTIVE_MEMBERSHIP,
                    STATUS_CANCELLED_REUSED,
                    cancelPhase = PHASE_SQL,
                    cancelOnLifecycle = true,
                ),
            )
        }.flatten(),
        sampleMode = MODE_FRESH,
    )

    @Test
    fun allActiveMembershipFreshProcess() =
        measure(OP_ALL_ACTIVE_MEMBERSHIP, sampleMode = MODE_FRESH, iterations = freshSamples)

    @Test
    fun allActiveMembershipWarmed() =
        measure(OP_ALL_ACTIVE_MEMBERSHIP, sampleMode = MODE_WARM, iterations = warmedSamples)

    @Test
    fun instrumentationControlFreshProcess() =
        measure(OP_CONTROL, sampleMode = MODE_FRESH, iterations = freshSamples)

    @Test
    fun instrumentationControlWarmed() =
        measure(OP_CONTROL, sampleMode = MODE_WARM, iterations = warmedSamples)

    @Test
    fun ordinaryQueryContendsDuringObserverSql() =
        measure(
            OP_EXECUTOR_CONTENTION,
            cancelPhase = PHASE_SQL,
            expectedStatus = STATUS_EXECUTOR_CONTENTION_COMPLETE,
        )

    @Test
    fun cancellationDuringSql() = measure(OP_ALL_ACTIVE_MEMBERSHIP, cancelPhase = PHASE_SQL)

    @Test
    fun cancellationDuringAssembly() =
        measure(OP_ALL_ACTIVE_MEMBERSHIP, cancelPhase = PHASE_ASSEMBLY)

    @Test
    fun cancellationDuringSerialization() =
        measure(OP_ALL_ACTIVE_MEMBERSHIP, cancelPhase = PHASE_SERIALIZATION)

    @Test
    fun lifecycleCancellationCompletesAndReusesExecutor() =
        measure(
            OP_ALL_ACTIVE_MEMBERSHIP,
            cancelPhase = PHASE_SQL,
            cancelOnLifecycle = true,
        )

    @Test
    fun initializedRuntimeTeardownReleasesResources() =
        measure(
            OP_RUNTIME_TEARDOWN,
            sampleMode = MODE_TEARDOWN,
            expectedStatus = STATUS_RUNTIME_TEARDOWN_COMPLETE,
        )

    @Test
    fun allActiveMembershipSamplingInterferenceDiagnostic() = measureSequence(
        listOf(
            MeasurementStep(OP_ALL_ACTIVE_MEMBERSHIP, STATUS_COMPLETE),
            MeasurementStep(
                OP_ALL_ACTIVE_MEMBERSHIP,
                STATUS_COMPLETE,
                periodicPssSamplingEnabled = false,
            ),
        ),
    )

    @Test
    fun representativeReadinessMembershipLifecycleDiagnostic() = measureSequence(
        listOf(
            MeasurementStep(OP_READINESS, STATUS_COMPLETE),
            MeasurementStep(OP_ALL_ACTIVE_MEMBERSHIP, STATUS_COMPLETE),
            MeasurementStep(
                OP_ALL_ACTIVE_MEMBERSHIP,
                STATUS_CANCELLED_REUSED,
                cancelPhase = PHASE_SQL,
                cancelOnLifecycle = true,
            ),
        ),
    )

    @Test
    fun correctnessAnchorReadinessMembershipLifecycleDiagnostic() = measureSequence(
        listOf(
            MeasurementStep(OP_READINESS, STATUS_COMPLETE),
            MeasurementStep(OP_ALL_ACTIVE_MEMBERSHIP, STATUS_COMPLETE),
            MeasurementStep(
                OP_ALL_ACTIVE_MEMBERSHIP,
                STATUS_CANCELLED_REUSED,
                cancelPhase = PHASE_SQL,
                cancelOnLifecycle = true,
            ),
        ),
    )

    @Test
    fun stressFixturePreparationRestartDiagnostic() = measureSequence(
        listOf(
            MeasurementStep(OP_READINESS, STATUS_COMPLETE),
            MeasurementStep(OP_READINESS, STATUS_COMPLETE),
        ),
    )

    @Test
    fun ordinaryReadBaseline() = measure(OP_ORDINARY_READ_BASELINE)

    @Test
    fun ordinaryReadMembershipOverlap() = measure(OP_ORDINARY_READ_OVERLAP)

    @Test
    fun ordinaryWriteBaseline() = measure(OP_ORDINARY_WRITE_BASELINE)

    @Test
    fun ordinaryWriteMembershipOverlap() = measure(OP_ORDINARY_WRITE_OVERLAP)

    @Test
    fun retainedHistoryWalSnapshotDiagnostic() = measure(OP_RETAINED_HISTORY_WAL_PROBE)

    @Test
    fun retainedHistorySnapshotCancellationDiagnostic() =
        measure(OP_RETAINED_HISTORY_SNAPSHOT_CANCEL, cancelPhase = PHASE_ASSEMBLY)

    @Test
    fun retainedHistorySnapshotDeadlineDiagnostic() =
        measure(
            OP_RETAINED_HISTORY_DEADLINE_PROBE,
            expectedStatus = STATUS_TIMED_OUT,
            nativeRequestBudgetMs = HISTORY_REQUEST_DEADLINE_MS,
        )

    @Test
    fun resourceAdmissionBoundariesDiagnostic() = measure(OP_RESOURCE_ADMISSION_BOUNDARIES)

    /** Runs the bounded Slice B checks as one closed stress-profile instrumentation method. */
    @Test
    fun stressResourceConcurrencyCharacterization() = measureSequence(
        listOf(
            MeasurementStep(OP_ORDINARY_READ_BASELINE, STATUS_COMPLETE),
            MeasurementStep(OP_ORDINARY_READ_OVERLAP, STATUS_COMPLETE),
            MeasurementStep(OP_ORDINARY_WRITE_BASELINE, STATUS_COMPLETE),
            MeasurementStep(OP_ORDINARY_WRITE_OVERLAP, STATUS_COMPLETE),
            MeasurementStep(OP_RETAINED_HISTORY_WAL_PROBE, STATUS_COMPLETE),
            MeasurementStep(OP_RETAINED_HISTORY_WAL_PROBE, STATUS_COMPLETE),
            MeasurementStep(OP_RETAINED_HISTORY_WAL_PROBE, STATUS_COMPLETE),
            MeasurementStep(OP_RETAINED_HISTORY_WAL_PROBE, STATUS_COMPLETE),
            MeasurementStep(OP_RETAINED_HISTORY_WAL_PROBE, STATUS_COMPLETE),
            MeasurementStep(
                OP_RETAINED_HISTORY_SNAPSHOT_CANCEL,
                STATUS_CANCELLED_REUSED,
                cancelPhase = PHASE_ASSEMBLY,
            ),
            MeasurementStep(
                OP_RETAINED_HISTORY_DEADLINE_PROBE,
                STATUS_TIMED_OUT,
                nativeRequestBudgetMs = HISTORY_REQUEST_DEADLINE_MS,
            ),
            MeasurementStep(OP_RESOURCE_ADMISSION_BOUNDARIES, STATUS_COMPLETE),
        ),
    )

    private fun measure(
        operation: String,
        sampleMode: String = MODE_FRESH,
        iterations: Int = diagnosticSamples,
        cancelPhase: String? = null,
        cancelOnLifecycle: Boolean = false,
        nativeRequestBudgetMs: Long? = null,
        expectedStatus: String = when {
            operation == OP_RUNTIME_TEARDOWN -> STATUS_RUNTIME_TEARDOWN_COMPLETE
            operation == OP_CONTROL -> STATUS_CONTROL_COMPLETE
            cancelPhase != null -> STATUS_CANCELLED_REUSED
            else -> STATUS_COMPLETE
        },
    ) {
        require(sampleMode in setOf(MODE_FRESH, MODE_WARM, MODE_TEARDOWN))
        require(iterations in 1..MAX_WARM_SAMPLES)
        measureSequence(
            List(iterations) {
                MeasurementStep(
                    operation,
                    expectedStatus,
                    cancelPhase,
                    cancelOnLifecycle,
                    nativeRequestBudgetMs = nativeRequestBudgetMs,
                )
            },
            sampleMode,
        )
    }

    private fun measureSequence(
        steps: List<MeasurementStep>,
        sampleMode: String = MODE_FRESH,
    ) {
        require(sampleMode in setOf(MODE_FRESH, MODE_WARM, MODE_TEARDOWN))
        require(steps.isNotEmpty() && steps.size <= MAX_WARM_SAMPLES)
        val selectedProfile = profileId
        val runId = UUID.randomUUID().toString().replace("-", "")
        val output = sampleOutput(runId)
        val observedProcessIds = mutableSetOf<String>()
        var warmedProcessId: String? = null
        var fixtureSeeded = false
        var expectedFixtureFingerprint: String? = null
        var activeStep = steps.first()
        val warmupSession = ObserverMeasurementWarmupSession()
        var sampleIndex = 0
        val metrics = buildList<Metric> {
            add(MemoryUsageMetric(MemoryUsageMetric.Mode.Max))
            steps.map { it.operation }.distinct().forEach {
                add(TraceSectionMetric("ObserverV1.$it"))
            }
            if (steps.any { it.cancelPhase != null }) {
                if (steps.none { it.cancelOnLifecycle }) {
                    add(TraceSectionMetric("ObserverV1.Cancel"))
                }
                add(TraceSectionMetric("ObserverV1.CancellationToCompletion"))
            }
            if (steps.any { it.cancelOnLifecycle }) {
                add(TraceSectionMetric("ObserverV1.LifecycleCancelRequest"))
            }
        }

        val androidUserId = currentAndroidUserId()
        val originalAppOpsSnapshot = captureMeasurementStorageAccess(androidUserId)
        withObserverMeasurementAppOpsVerifiedRun(
            snapshot = originalAppOpsSnapshot,
            restore = { restoreMeasurementStorageAccess(androidUserId, it) },
            runBenchmark = {
                benchmarkRule.measureRepeated(
                    packageName = APP_PACKAGE,
                    metrics = metrics,
                    compilationMode = CompilationMode.DEFAULT,
                    startupMode = null,
                    iterations = steps.size,
                    setupBlock = {
                        logAppOpsCheckpoint("macrobenchmark_setup_entry", androidUserId)
                        if (sampleMode == MODE_WARM) {
                            // With startupMode=null, Macrobenchmark keeps this process across iterations.
                            // Each recorded outcome is checked against the single completed warm-up.
                            // Macrobenchmark 1.5.0 resets the target and prepares compilation before setupBlock.
                            warmedProcessId = warmupSession.prepareOnce(steps.distinct()) { warmStep ->
                                val verifyWarmFixture = {
                                    expectedFixtureFingerprint = verifyFixtureFingerprint(
                                        expectedFixtureFingerprint,
                                    )
                                }
                                if (warmStep == steps.first()) {
                                    warmProcess(
                                        warmStep,
                                        selectedProfile,
                                        runId,
                                        output,
                                        androidUserId,
                                        onFixtureVerified = verifyWarmFixture,
                                        startRuntime = {
                                            startActivityAndWait(
                                                Intent().setClassName(APP_PACKAGE, MAIN_ACTIVITY_CLASS),
                                            )
                                        },
                                    )
                                } else {
                                    warmExistingProcess(
                                        warmStep,
                                        selectedProfile,
                                        runId,
                                        output,
                                        onFixtureVerified = verifyWarmFixture,
                                    )
                                }
                            }
                            fixtureSeeded = true
                        } else {
                            device.executeShellCommand("am force-stop $APP_PACKAGE")
                            logAppOpsCheckpoint("after_force_stop", androidUserId)
                            if (!fixtureSeeded) {
                                device.executeShellCommand("pm clear $APP_PACKAGE")
                                logAppOpsCheckpoint("after_pm_clear", androidUserId)
                                prepareMeasurementStorageAccess(androidUserId)
                            }
                        }
                        requireMeasurementStorageAccess(androidUserId)
                        startActivityAndWait(
                            Intent().setClassName(APP_PACKAGE, MAIN_ACTIVITY_CLASS),
                        )
                        activeStep = steps[sampleIndex]
                        sampleIndex += 1
                        startActivityAndWait(
                            measurementIntent(
                                operation = activeStep.operation,
                                profileId = selectedProfile,
                                sampleMode = sampleMode,
                                sampleIndex = sampleIndex,
                                runId = runId,
                                expectedStatus = activeStep.expectedStatus,
                                cancelPhase = activeStep.cancelPhase,
                                cancelOnLifecycle = activeStep.cancelOnLifecycle,
                                validateExistingFixture = sampleMode == MODE_WARM || fixtureSeeded,
                                periodicPssSamplingEnabled = activeStep.periodicPssSamplingEnabled,
                            nativeRequestBudgetMs = activeStep.nativeRequestBudgetMs,
                            ),
                        )
                            awaitMeasurementStorageAccess(output)
                        awaitText(
                            STATUS_FIXTURE_READY,
                                output = output,
                                sampleMode = sampleMode,
                                observedProcessIds = observedProcessIds,
                                warmedProcessId = warmedProcessId,
                                timeoutMs = if (fixtureSeeded) {
                                    timeoutPolicy.fixtureValidationTimeoutMs
                            } else {
                                    timeoutPolicy.fixturePreparationTimeoutMs
                            },
                        )
                        expectedFixtureFingerprint = verifyFixtureFingerprint(expectedFixtureFingerprint)
                        fixtureSeeded = true
                    },
                    measureBlock = {
                        clickRunButton()
                        if (activeStep.cancelOnLifecycle) {
                            awaitText(
                                STATUS_PHASE_PAUSED,
                                timeoutMs = timeoutPolicy.lifecyclePhaseGateTimeoutMs,
                            )
                            check(device.pressHome()) { "Home action was not accepted" }
                            Thread.sleep(RECOVERY_DELAY_MS + 300L)
                            startActivityAndWait(
                                measurementIntent(
                                    operation = OP_READINESS,
                                    profileId = selectedProfile,
                                    sampleMode = sampleMode,
                                    sampleIndex = 0,
                                    runId = runId,
                                    expectedStatus = STATUS_FIXTURE_READY,
                                    validateExistingFixture = true,
                                ),
                            )
                            awaitMeasurementStorageAccess(output)
                            com.argusromtoolkit.argus.observeLifecycleCancellationRecovery<org.json.JSONObject>(
                                reportOutput = output,
                                awaitFixtureReady = { reportOutput ->
                                    // Cancellation success comes from the collected terminal record.
                                    awaitText(
                                        STATUS_FIXTURE_READY,
                acceptFixtureReadyAfterCancellation = true,
                                        output = reportOutput,
                                        sampleMode = sampleMode,
                                        observedProcessIds = observedProcessIds,
                                        warmedProcessId = warmedProcessId,
                                        timeoutMs = timeoutPolicy.terminalOutcomeTimeoutMs,
                                    )
                                },
                                collectTerminalOutcome = {
                                    awaitTerminalOutcome(
                                        expectedStatus = activeStep.expectedStatus,
                                        output = output,
                                        sampleMode = sampleMode,
                                        observedProcessIds = observedProcessIds,
                                        warmedProcessId = warmedProcessId,
                                    )
                                },
                                validateTerminalOutcome = { record ->
                                    verifySampleRecord(
                                        record = record,
                                        step = activeStep,
                                        sampleMode = sampleMode,
                                        expectedSampleIndex = sampleIndex,
                                        expectedRunId = runId,
                                        expectedProfileId = selectedProfile,
                                        fixtureFingerprint = checkNotNull(expectedFixtureFingerprint),
                                        sampleNumber = sampleIndex,
                                    )
                                },
                                verifyFixture = {
                                    verifyFixtureFingerprint(expectedFixtureFingerprint)
                                },
                            )
                        } else {
                            awaitTerminalOutcome(
                                expectedStatus = activeStep.expectedStatus,
                                output = output,
                                sampleMode = sampleMode,
                                observedProcessIds = observedProcessIds,
                                warmedProcessId = warmedProcessId,
                            )
                        }
                    },
                )
            },
            verifyCollectedSamples = {
                verifyCollectedSamples(
                    output,
                    steps,
                    sampleMode,
                    observedProcessIds,
                    warmedProcessId,
                    runId,
                    selectedProfile,
                    checkNotNull(expectedFixtureFingerprint),
                )
            },
            verifyFixtureAfterRun = {
                verifyFixtureAfterRun(
                    selectedProfile,
                    runId,
                    checkNotNull(expectedFixtureFingerprint),
                    output,
                    observedProcessIds,
                    warmedProcessId,
                )
            },
        )
        Log.i(TAG, "Raw ObserverV1 sample records: ${output.absolutePath}")
    }

    private fun warmProcess(
        step: MeasurementStep,
        selectedProfile: String,
        runId: String,
        output: File,
        androidUserId: Int,
        onFixtureVerified: () -> Unit,
        startRuntime: () -> Unit,
    ): String {
        device.executeShellCommand("am force-stop $APP_PACKAGE")
        logAppOpsCheckpoint("warm_after_force_stop", androidUserId)
        device.executeShellCommand("pm clear $APP_PACKAGE")
        logAppOpsCheckpoint("warm_after_pm_clear", androidUserId)
        prepareMeasurementStorageAccess(androidUserId)
        requireMeasurementStorageAccess(androidUserId)
        startRuntime()
        startActivityFromTestProcess(
            measurementIntent(
                operation = step.operation,
                profileId = selectedProfile,
                sampleMode = MODE_WARM,
                sampleIndex = 0,
                runId = runId,
                expectedStatus = step.expectedStatus,
                cancelPhase = step.cancelPhase,
                cancelOnLifecycle = step.cancelOnLifecycle,
            ),
        )
        awaitMeasurementStorageAccess(output)
        awaitText(
            STATUS_FIXTURE_READY,
            output = output,
            sampleMode = MODE_WARM,
            timeoutMs = timeoutPolicy.fixturePreparationTimeoutMs,
        )
        onFixtureVerified()
        clickRunButton()
        awaitTerminalOutcome(step.expectedStatus)
        return sampleProcessId()
    }

    /** Warms another operation against the verified fixture without restarting the target app. */
    private fun warmExistingProcess(
        step: MeasurementStep,
        selectedProfile: String,
        runId: String,
        output: File,
        onFixtureVerified: () -> Unit,
    ): String {
        startActivityFromTestProcess(
            measurementIntent(
                operation = step.operation,
                profileId = selectedProfile,
                sampleMode = MODE_WARM,
                sampleIndex = 0,
                runId = runId,
                expectedStatus = step.expectedStatus,
                cancelPhase = step.cancelPhase,
                cancelOnLifecycle = step.cancelOnLifecycle,
                validateExistingFixture = true,
                periodicPssSamplingEnabled = step.periodicPssSamplingEnabled,
            ),
        )
        awaitMeasurementStorageAccess(output)
        awaitText(
            STATUS_FIXTURE_READY,
            output = output,
            sampleMode = MODE_WARM,
            timeoutMs = timeoutPolicy.fixtureValidationTimeoutMs,
        )
        onFixtureVerified()
        clickRunButton()
        awaitTerminalOutcome(step.expectedStatus)
        return sampleProcessId()
    }

    private fun verifyFixtureFingerprint(previous: String?): String {
        val contentDescription = device.findObject(By.descStartsWith(FIXTURE_MANIFEST_PREFIX))
            ?.contentDescription
            ?.toString()
        val actual = contentDescription?.removePrefix(FIXTURE_MANIFEST_PREFIX)
        check(actual != null && FIXTURE_FINGERPRINT.matches(actual)) {
            "Verified fixture manifest fingerprint was not published"
        }
        check(previous == null || actual == previous) {
            "Fixture manifest changed during the measurement run set"
        }
        Log.i(TAG, "state=fixture_invariant_verified manifestSha256=$actual")
        return actual
    }

    private fun verifyFixtureAfterRun(
        selectedProfile: String,
        runId: String,
        expectedFingerprint: String,
        output: File,
        observedProcessIds: MutableSet<String>,
        warmedProcessId: String?,
    ) {
        device.executeShellCommand("am force-stop $APP_PACKAGE")
        startMainActivityAndWait()
        startActivityFromTestProcess(
            measurementIntent(
                operation = OP_READINESS,
                profileId = selectedProfile,
                sampleMode = MODE_FRESH,
                sampleIndex = 0,
                runId = runId,
                expectedStatus = STATUS_COMPLETE,
                validateExistingFixture = true,
            ),
        )
        awaitMeasurementStorageAccess(output)
        awaitText(
            STATUS_FIXTURE_READY,
            output = output,
            sampleMode = MODE_FRESH,
            observedProcessIds = observedProcessIds,
            warmedProcessId = warmedProcessId,
            timeoutMs = timeoutPolicy.fixtureValidationTimeoutMs,
        )
        verifyFixtureFingerprint(expectedFingerprint)
        Log.i(TAG, "state=fixture_post_run_validation_passed profile=$selectedProfile")
    }

    private fun startMainActivityAndWait() {
        startActivityFromTestProcess(
            Intent().setClassName(APP_PACKAGE, MAIN_ACTIVITY_CLASS),
        )
        // Let the app initialize before the measurement Activity covers its main window.
        check(
            device.wait(
                Until.hasObject(By.pkg(APP_PACKAGE)),
                timeoutPolicy.runtimeInitializationTimeoutMs,
            ),
        ) {
            "Main application Activity did not become visible before fixture verification"
        }
        device.waitForIdle()
    }

    private fun verifyCollectedSamples(
        output: File,
        steps: List<MeasurementStep>,
        sampleMode: String,
        observedProcessIds: Set<String>,
        warmedProcessId: String?,
        runId: String,
        profileId: String,
        fixtureFingerprint: String,
    ) {
        val records = output.readLines().filter { it.isNotBlank() }
        check(records.size == steps.size) {
            "Expected exactly ${steps.size} sample records, found ${records.size}"
        }
        val processIds = mutableListOf<String>()
        records.forEachIndexed { index, line ->
            val record = org.json.JSONObject(line)
            val step = steps[index]
            verifySampleRecord(
                record = record,
                step = step,
                sampleMode = sampleMode,
                expectedSampleIndex = index + 1,
                expectedRunId = runId,
                expectedProfileId = profileId,
                fixtureFingerprint = fixtureFingerprint,
                sampleNumber = index + 1,
            )
            val processId = record.optString("processInstanceId")
            check(processId.isNotEmpty()) { "Sample ${index + 1} has no process identity" }
            processIds += processId
        }
        if (sampleMode == MODE_WARM) {
            check(processIds.distinct().size == 1 && processIds.firstOrNull() == warmedProcessId) {
                "Warmed samples did not retain the verified process instance"
            }
            check(processIds.toSet() == observedProcessIds) {
                "Warmed sample collection does not match its verified process"
            }
        } else {
            check(processIds.distinct().size == steps.size && processIds.toSet() == observedProcessIds) {
                "Process-cold samples did not use distinct target processes"
            }
        }
    }

    private fun verifySampleRecord(
        record: org.json.JSONObject,
        step: MeasurementStep,
        sampleMode: String,
        expectedSampleIndex: Int,
        expectedRunId: String,
        expectedProfileId: String,
        fixtureFingerprint: String,
        sampleNumber: Int,
    ) {
        check(record.optBoolean("valid") && record.optJSONArray("invalidationReasons")?.length() == 0) {
            "Sample $sampleNumber did not pass validity checks"
        }
        check(record.optString("runId") == expectedRunId) {
            "Sample $sampleNumber belongs to a different run"
        }
        check(record.optString("profileId") == expectedProfileId) {
            "Sample $sampleNumber used an unexpected profile"
        }
        check(record.optInt("sampleIndex", -1) == expectedSampleIndex) {
            "Sample $sampleNumber has an unexpected sample index"
        }
        check(record.optString("operation") == step.operation) {
            "Sample $sampleNumber has an unexpected operation"
        }
        check(record.optString("terminalStatus") == step.expectedStatus) {
            "Sample $sampleNumber has an unexpected terminal status"
        }
        check(record.optString("fixtureMethodology") == FIXTURE_METHODOLOGY) {
            "Sample $sampleNumber has an unexpected fixture methodology"
        }
        check(record.optString("cacheState") == cacheStateForSampleMode(sampleMode)) {
            "Sample $sampleNumber has an unexpected cache-state label"
        }
        check(record.optString("fixtureManifestSha256") == fixtureFingerprint) {
            "Sample $sampleNumber used a different fixture manifest"
        }
        check(record.optString("processInstanceId").isNotEmpty()) {
            "Sample $sampleNumber has no process identity"
        }
        if (step.cancelOnLifecycle) verifyCancellationMilestones(record)
    }

    private fun verifyCancellationMilestones(record: org.json.JSONObject) {
        val report = record.optJSONObject("nativeReport")
        check(report != null) { "Lifecycle cancellation sample has no native report" }
        for (field in CANCELLATION_MILESTONE_FIELDS) {
            check(report!!.optLong(field, 0L) > 0L) {
                "Lifecycle cancellation sample is missing $field"
            }
        }
        check(report!!.optBoolean("cancellationComplete")) {
            "Lifecycle cancellation did not complete"
        }
        check(report.optBoolean("ordinaryExecutorReuse")) {
            "Ordinary executor reuse was not confirmed after lifecycle cancellation"
        }
    }

    private fun measurementIntent(
        operation: String,
        profileId: String,
        sampleMode: String,
        sampleIndex: Int,
        runId: String,
        expectedStatus: String,
        cancelPhase: String? = null,
        cancelOnLifecycle: Boolean = false,
        validateExistingFixture: Boolean = false,
        periodicPssSamplingEnabled: Boolean = true,
        nativeRequestBudgetMs: Long? = null,
    ) = Intent().apply {
        setClassName(APP_PACKAGE, ACTIVITY_CLASS)
        putExtra(EXTRA_OPERATION, operation)
        putExtra(EXTRA_PROFILE, profileId)
        putExtra(EXTRA_SAMPLE_MODE, sampleMode)
        putExtra(EXTRA_SAMPLE_INDEX, sampleIndex)
        putExtra(EXTRA_RUN_ID, runId)
        putExtra(EXTRA_EXPECTED_STATUS, expectedStatus)
        putExtra(EXTRA_VALIDATE_EXISTING, validateExistingFixture)
        putExtra(EXTRA_CANCEL_PHASE, cancelPhase)
        putExtra(EXTRA_CANCEL_ON_LIFECYCLE, cancelOnLifecycle)
        putExtra(EXTRA_PERIODIC_PSS_SAMPLING_ENABLED, periodicPssSamplingEnabled)
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_RUNTIME_INITIALIZATION_MS,
        timeoutPolicy.runtimeInitializationTimeoutMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_FIXTURE_PREPARATION_MS,
        timeoutPolicy.fixturePreparationTimeoutMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_FIXTURE_VALIDATION_MS,
        timeoutPolicy.fixtureValidationTimeoutMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_PERMISSION_CONFIRMATION_MS,
        timeoutPolicy.permissionConfirmationTimeoutMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_PHASE_WAIT_MS,
        timeoutPolicy.phaseWaitTimeoutMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_NATIVE_REQUEST_BUDGET_MS,
        nativeRequestBudgetMs ?: timeoutPolicy.nativeRequestBudgetMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_TERMINAL_REPORT_MARGIN_MS,
        timeoutPolicy.terminalReportMarginMs,
    )
    putExtra(
        ObserverMeasurementTimeoutPolicy.EXTRA_LIFECYCLE_PHASE_GATE_MS,
        timeoutPolicy.lifecyclePhaseGateTimeoutMs,
    )
    }

    private fun startActivityFromTestProcess(intent: Intent) {
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        instrumentation.context.startActivity(intent)
    }

    /** Reads the current Android user before configuring measurement storage access. */
    private fun currentAndroidUserId(): Int {
        val output = device.executeShellCommand("am get-current-user").trim()
        val userId = output.lineSequence().firstOrNull()?.trim()?.toIntOrNull()
        check(userId != null && userId >= 0) {
            "Android current user could not be resolved for measurement setup"
        }
        return userId
    }

    /** Captures the storage AppOp mode before the benchmark changes it. */
    private fun captureMeasurementStorageAccess(
        androidUserId: Int,
    ): ObserverMeasurementAppOpsSnapshot {
        val output = device.executeShellCommand(
            "appops get --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE",
        )
        val snapshot = parseObserverMeasurementAppOpsSnapshot(output)
        Log.i(
            TAG,
            "state=appops_snapshot user=selected output=${sanitizeAppOpsOutput(output)}",
        )
        return snapshot
    }

    /** Restores and verifies the captured storage AppOp mode. */
    private fun restoreMeasurementStorageAccess(
        androidUserId: Int,
        snapshot: ObserverMeasurementAppOpsSnapshot,
    ) {
        val restoreOutput = device.executeShellCommand(
            "appops set --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE " +
                snapshot.packageModeForRestore(),
        )
        Log.i(
            TAG,
            "state=appops_scoped_restore user=selected " +
                "output=${sanitizeAppOpsOutput(restoreOutput)}",
        )
        val restoredOutput = device.executeShellCommand(
            "appops get --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE",
        )
        val restoredSnapshot = parseObserverMeasurementAppOpsSnapshot(restoredOutput)
        check(snapshot.hasSameModesAs(restoredSnapshot)) {
            "Measurement package AppOp state differs from its pre-run value"
        }
        Log.i(
            TAG,
            "state=appops_scoped_restore_verified " +
                "output=${sanitizeAppOpsOutput(restoredOutput)}",
        )
    }

    /** Temporarily grants storage access needed by the measurement package. */
    private fun prepareMeasurementStorageAccess(androidUserId: Int) {
        val packages = device.executeShellCommand(
            "pm list packages --user $androidUserId $APP_PACKAGE",
        )
        check(packages.lineSequence().any { it.trim() == "package:$APP_PACKAGE" }) {
            "Measurement package is not installed for the current Android user"
        }

        val setupOutput = device.executeShellCommand(
            "appops set --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE allow",
        )
        Log.i(
            TAG,
            "state=appops_scoped_setup user=selected " +
                "output=${sanitizeAppOpsOutput(setupOutput)}",
        )
        check(logAppOpsCheckpoint("after_scoped_grant", androidUserId)) {
            "Package-scoped storage access setup did not result in an allowed AppOp"
        }
    }

    /** Stops startup when the measurement package lacks effective all-files access. */
    private fun requireMeasurementStorageAccess(androidUserId: Int) {
        val output = device.executeShellCommand(
            "appops get --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE",
        )
        val parsed = parseObserverMeasurementAppOps(output)
        Log.i(
            TAG,
            "state=appops_assertion_output user=selected " +
                "output=${sanitizeAppOpsOutput(output)}",
        )
        if (!parsed.allowed) {
            Log.e(
                TAG,
                "state=all_files_access_missing uidMode=${parsed.uidMode ?: "unset"} " +
                    "packageMode=${parsed.packageMode ?: "unset"} " +
                    "reason=${parsed.failureReason ?: "unknown"}",
            )
            error("All files access must be enabled for the measurement package in Android settings")
        }
        Log.i(TAG, "state=all_files_access_verified")
    }

    private fun logAppOpsCheckpoint(
        name: String,
        androidUserId: Int,
    ): Boolean {
        val output = device.executeShellCommand(
            "appops get --user $androidUserId $APP_PACKAGE MANAGE_EXTERNAL_STORAGE",
        )
        val parsed = parseObserverMeasurementAppOps(output)
        Log.i(
            TAG,
            "state=appops_checkpoint name=$name user=selected " +
                "output=${sanitizeAppOpsOutput(output)}",
        )
        return parsed.allowed
    }

    private fun sanitizeAppOpsOutput(output: String): String {
        val sanitized = output
            .replace(Regex("(?i)\\b(uid|user)\\s*[=:]\\s*\\d+\\b")) {
                "${it.groupValues[1]}=<redacted>"
            }
            .replace("\r\n", "\n")
            .replace('\r', ' ')
            .replace("\n", " | ")
        return if (sanitized.length <= MAX_APP_OPS_DIAGNOSTIC_CHARS) {
            sanitized
        } else {
            sanitized.take(MAX_APP_OPS_DIAGNOSTIC_CHARS) + "...[truncated]"
        }
    }

    /** Waits for the Activity to confirm effective storage access before fixture preparation. */
    private fun awaitMeasurementStorageAccess(
        output: File? = null,
    ) {
        val deadline = System.currentTimeMillis() + timeoutPolicy.permissionConfirmationTimeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (device.hasObject(By.desc(STATUS_STORAGE_ACCESS_VERIFIED))) return
            explicitFixtureFailure(output)?.let { error(it) }
            if (device.hasObject(By.desc(STATUS_STORAGE_ACCESS_MISSING)) ||
                device.hasObject(By.text(STATUS_STORAGE_ACCESS_MISSING))
            ) {
                error("Measurement application does not have effective all-files access")
            }
            Thread.sleep(STORAGE_ACCESS_POLL_INTERVAL_MS)
        }
        val lastState = LAST_OBSERVED_STATES.firstOrNull { device.hasObject(By.text(it)) }
            ?: "unavailable"
        explicitFixtureFailure(output)?.let { error(it) }
        error("Measurement application storage access was not verified; last harness state: $lastState")
    }

    private fun explicitFixtureFailure(output: File?): String? {
        if (!device.hasObject(By.text(STATUS_FIXTURE_FAILURE))) return null
        val reportText = device.findObject(By.descStartsWith(SAMPLE_REPORT_PREFIX))
            ?.contentDescription
            ?.toString()
            ?.removePrefix(SAMPLE_REPORT_PREFIX)
        if (reportText != null && reportText.startsWith("{")) {
            if (output != null) {
                output.parentFile?.mkdirs()
                output.appendText(reportText + "\n")
            }
            val outcome = runCatching {
                org.json.JSONObject(reportText).optJSONObject("nativeOutcome")
            }.getOrNull()
            val stage = outcome?.optString("stage")?.takeIf(String::isNotBlank) ?: "unavailable"
            val category = outcome?.optString("code")?.takeIf(String::isNotBlank) ?: "unavailable"
            val elapsedMs = outcome?.optLong("elapsedMs", -1L) ?: -1L
            return "Explicit fixture failure stage=$stage category=$category elapsedMs=$elapsedMs"
        }
        return "Fixture setup failed without a readable terminal record"
    }

    private fun awaitText(
        text: String,
        acceptFixtureReadyAfterCancellation: Boolean = false,
        output: File? = null,
        sampleMode: String? = null,
        observedProcessIds: MutableSet<String>? = null,
        warmedProcessId: String? = null,
        timeoutMs: Long = timeoutPolicy.phaseWaitTimeoutMs,
    ) {
        val waitStartedAt = SystemClock.elapsedRealtime()
        require(timeoutMs > 0L) { "UI state wait deadline must be positive" }
        val selector = if (acceptFixtureReadyAfterCancellation) {
            require(text == STATUS_FIXTURE_READY) {
                "Cancellation readiness can only extend the fixture-ready selector"
            }
            By.text(
                java.util.regex.Pattern.compile(
                    com.argusromtoolkit.argus.ObserverFixtureReadiness.uiAutomatorPattern,
                ),
            )
        } else {
            By.text(text)
        }
        val deadline = waitStartedAt + timeoutMs
        while (true) {
            explicitFixtureFailure(output)?.let { failure ->
                Log.e(TAG, "state=explicit_fixture_failure detail=$failure")
                error(failure)
            }
            if (device.hasObject(selector)) break
            val remainingMs = deadline - SystemClock.elapsedRealtime()
            if (remainingMs <= 0L) {
                appendIfReportExists(output, sampleMode, observedProcessIds, warmedProcessId)
                val lastState = LAST_OBSERVED_STATES.firstOrNull { device.hasObject(By.text(it)) }
                    ?: if (device.hasObject(By.textContains("Fixture manifest rejected"))) {
                        "Fixture manifest rejected"
                    } else {
                        "unavailable"
                    }
                Log.e(
                    TAG,
                    "state=wait_timeout expected=$text timeoutMs=$timeoutMs " +
                        "elapsedMs=${SystemClock.elapsedRealtime() - waitStartedAt} " +
                        "lastHarnessState=$lastState",
                )
                error("Observer measurement did not reach '$text'; last harness state: $lastState")
            }
            device.wait(
                Until.hasObject(selector),
                minOf(remainingMs, UI_STATE_POLL_INTERVAL_MS),
            )
        }
        Log.i(
            TAG,
            "state=wait_satisfied expected=$text timeoutMs=$timeoutMs " +
                "elapsedMs=${SystemClock.elapsedRealtime() - waitStartedAt}",
        )
    }

    private fun clickRunButton() {
        val runButton = device.wait(
            Until.findObject(By.text(RUN_BUTTON)),
            RUN_BUTTON_TIMEOUT_MS,
        )
        if (runButton == null) {
            val lastState = LAST_OBSERVED_STATES.firstOrNull { device.hasObject(By.text(it)) }
                ?: "unavailable"
            Log.e(TAG, "state=run_button_missing expected=$RUN_BUTTON lastHarnessState=$lastState")
            error("Observer Run button '$RUN_BUTTON' was not available; last harness state: $lastState")
        }
        runButton.click()
    }

    /** Waits for a terminal record, writes it, then fails if its outcome was unexpected. */
    private fun awaitTerminalOutcome(
        expectedStatus: String,
        output: File? = null,
        sampleMode: String? = null,
        observedProcessIds: MutableSet<String>? = null,
        warmedProcessId: String? = null,
    ): org.json.JSONObject {
        val waitStartedAt = SystemClock.elapsedRealtime()
        val report = awaitObserverTerminalReport(
            timeoutMs = timeoutPolicy.terminalOutcomeTimeoutMs,
            pollIntervalMs = TERMINAL_REPORT_POLL_INTERVAL_MS,
            nowMillis = { SystemClock.elapsedRealtime() },
            sleep = { Thread.sleep(it) },
            findReport = {
                device.findObject(By.descStartsWith(SAMPLE_REPORT_PREFIX))
                    ?.contentDescription
                    ?.takeIf { it.startsWith(SAMPLE_REPORT_PREFIX) }
                    ?.removePrefix(SAMPLE_REPORT_PREFIX)
            },
        )
        if (report == null) {
            appendIfReportExists(output, sampleMode, observedProcessIds, warmedProcessId)
            val lastState = LAST_OBSERVED_STATES.firstOrNull { device.hasObject(By.text(it)) }
                ?: "unavailable"
            val elapsedMs = SystemClock.elapsedRealtime() - waitStartedAt
            Log.e(
                TAG,
                "state=terminal_report_wait_timeout expectedStatus=$expectedStatus " +
                    "timeoutMs=${timeoutPolicy.terminalOutcomeTimeoutMs} elapsedMs=$elapsedMs " +
                    "lastHarnessState=$lastState",
            )
            error(
                "Observer terminal report was not published within ${elapsedMs}ms; " +
                    "last harness state: $lastState",
            )
        }
        val sample = if (output == null) {
            org.json.JSONObject(report)
        } else {
            appendSample(
                output,
                sampleMode ?: MODE_FRESH,
                observedProcessIds ?: mutableSetOf(),
                warmedProcessId,
                report,
            )
        }
        val actualStatus = sample.optString("terminalStatus", "unavailable")
        val elapsedMs = SystemClock.elapsedRealtime() - waitStartedAt
        Log.i(
            TAG,
            "state=terminal_report_collected expectedStatus=$expectedStatus " +
                "actualStatus=$actualStatus elapsedMs=$elapsedMs",
        )
        if (!observerTerminalStatusMatches(expectedStatus, actualStatus)) {
            val invalidations = sample.optJSONArray("invalidationReasons")?.toString() ?: "[]"
            Log.e(
                TAG,
                "state=unexpected_terminal_outcome expectedStatus=$expectedStatus " +
                    "actualStatus=$actualStatus invalidationReasons=$invalidations",
            )
            error(
                "Observer measurement ended as '$actualStatus'; expected '$expectedStatus'. " +
                    "The terminal sample record was preserved.",
            )
        }
        return sample
    }

    private fun appendIfReportExists(
        output: File?,
        sampleMode: String?,
        observedProcessIds: MutableSet<String>?,
        warmedProcessId: String?,
    ) {
        if (output == null) return
        val reportText = device.findObject(By.descStartsWith(SAMPLE_REPORT_PREFIX))
            ?.contentDescription
            ?.takeIf { it.startsWith(SAMPLE_REPORT_PREFIX) }
            ?.removePrefix(SAMPLE_REPORT_PREFIX)
            ?: return
        if (!observerReportIsAlreadyPersisted(output, reportText)) {
            appendSample(
                output,
                sampleMode ?: MODE_FRESH,
                observedProcessIds ?: mutableSetOf(),
                warmedProcessId,
                reportText = reportText,
            )
        }
    }

    private fun appendSample(
        output: File,
        sampleMode: String,
        observedProcessIds: MutableSet<String>,
        warmedProcessId: String?,
        reportText: String? = null,
    ): org.json.JSONObject {
        val report = reportText ?: checkNotNull(
            device.findObject(By.descStartsWith(SAMPLE_REPORT_PREFIX)),
        ) { "Observer sample report is missing" }
            .contentDescription
            .toString()
            .removePrefix(SAMPLE_REPORT_PREFIX)
        check(report.startsWith("{")) { "Observer sample record is malformed" }
        val record = org.json.JSONObject(report)
        val processId = record.optString("processInstanceId")
        check(processId.isNotEmpty()) { "Observer sample process identity is missing" }
        if (processId.isNotEmpty()) {
            if (sampleMode == MODE_WARM) {
                check(isObserverMeasurementWarmProcess(warmedProcessId, processId)) {
                    "Warmed measurements did not reuse the warm-up process"
                }
                check(observedProcessIds.isEmpty() || processId in observedProcessIds) {
                    "Warmed measurements crossed target process boundaries"
                }
            } else {
                check(processId !in observedProcessIds) {
                    "Fresh-process measurements reused a target process"
                }
            }
            observedProcessIds += processId
        }
        output.parentFile?.mkdirs()
        output.appendText(report + "\n")
        return record
    }

    private fun sampleProcessId(): String {
        val element = checkNotNull(device.findObject(By.descStartsWith(SAMPLE_REPORT_PREFIX)))
        val report = element.contentDescription.toString().removePrefix(SAMPLE_REPORT_PREFIX)
        return org.json.JSONObject(report).optString("processInstanceId")
    }

    private fun sampleOutput(runId: String): File {
        val directory = checkNotNull(instrumentation.context.getExternalFilesDir(null)) {
            "Instrumentation external files directory is unavailable"
        }
        return File(directory, "observer-measurement-$runId.jsonl")
    }

    private val profileId: String by lazy {
        val selected = arguments.getString(ARG_PROFILE_ID) ?: PROFILE_CORRECTNESS
        require(selected in PROFILES) { "Unknown closed observer workload profile: $selected" }
        selected
    }

    private val freshSamples by lazy {
        boundedArgument(ARG_FRESH_SAMPLES, DEFAULT_FRESH_SAMPLES, 1, MAX_FRESH_SAMPLES)
    }
    private val warmedSamples by lazy {
        boundedArgument(ARG_WARMED_SAMPLES, DEFAULT_WARMED_SAMPLES, 1, MAX_WARM_SAMPLES)
    }
    private val diagnosticSamples by lazy {
        boundedArgument(ARG_DIAGNOSTIC_SAMPLES, DEFAULT_DIAGNOSTIC_SAMPLES, 1, MAX_DIAGNOSTIC_SAMPLES)
    }

    private fun boundedArgument(name: String, default: Int, minimum: Int, maximum: Int): Int {
        return parseObserverMeasurementSampleCountArgument(
            name,
            arguments.getString(name),
            default,
            minimum,
            maximum,
        )
    }

    companion object {
        private const val APP_PACKAGE = "com.argusromtoolkit.argus.observermeasurement"
        private const val MAIN_ACTIVITY_CLASS = "com.argusromtoolkit.argus.MainActivity"
        private val LAST_OBSERVED_STATES = listOf(
            "Storage access missing",
            "Waiting for runtime",
            "Runtime unavailable",
            "Checking fixture manifest",
        "Fixture setup failed",
            "Fixture ready",
            "Fixture ready after cancellation",
        )
        private const val ACTIVITY_CLASS = "com.argusromtoolkit.argus.ObserverMeasurementActivity"
        private const val TAG = "ArgusObserverMeasure"
        private const val EXTRA_OPERATION = "observer.operation"
        private const val EXTRA_PROFILE = "observer.profile"
        private const val EXTRA_VALIDATE_EXISTING = "observer.validateExistingFixture"
        private const val EXTRA_CANCEL_PHASE = "observer.cancelPhase"
        private const val EXTRA_CANCEL_ON_LIFECYCLE = "observer.cancelOnLifecycle"
        private const val EXTRA_SAMPLE_MODE = "observer.sampleMode"
        private const val EXTRA_SAMPLE_INDEX = "observer.sampleIndex"
        private const val EXTRA_RUN_ID = "observer.runId"
        private const val EXTRA_EXPECTED_STATUS = "observer.expectedStatus"
        private const val EXTRA_PERIODIC_PSS_SAMPLING_ENABLED =
            "observer.periodicPssSamplingEnabled"
        private const val RUN_BUTTON = "RUN"
        private const val RUN_BUTTON_TIMEOUT_MS = 2_000L
        private const val STATUS_FIXTURE_READY =
            com.argusromtoolkit.argus.ObserverFixtureReadiness.FIXTURE_READY_LABEL
        private const val STATUS_FIXTURE_READY_AFTER_CANCELLATION =
            com.argusromtoolkit.argus.ObserverFixtureReadiness.FIXTURE_READY_AFTER_CANCELLATION_LABEL
        private const val STATUS_COMPLETE = "Complete"
        private const val STATUS_TYPED_FAILURE = "Typed failure complete"
        private const val STATUS_CANCELLED_REUSED =
            com.argusromtoolkit.argus.ObserverFixtureReadiness.CANCELLED_AND_REUSED_STATUS
        private const val STATUS_PHASE_PAUSED = "Paused at cancellation phase"
        private const val STATUS_EXECUTOR_CONTENTION_COMPLETE = "Executor contention complete"
        private const val STATUS_CONTROL_COMPLETE = "Instrumentation control complete"
        private const val STATUS_TIMED_OUT = "Failed: TimedOut"
        private const val STATUS_RUNTIME_TEARDOWN_COMPLETE = "Runtime teardown complete"
        private const val STATUS_FIXTURE_FAILURE = "Fixture setup failed"
        private const val SAMPLE_REPORT_PREFIX = "observer-sample-json:"
        private const val FIXTURE_MANIFEST_PREFIX = "observer-fixture-manifest-sha256:"
        private const val FIXTURE_METHODOLOGY = "retained-verified-fixture-v1"
        private val FIXTURE_FINGERPRINT = Regex("[0-9a-f]{64}")
        private val CANCELLATION_MILESTONE_FIELDS = listOf(
            "cancelInitiatedNs",
            "operationTerminatedNs",
            "snapshotReleasedNs",
            "interruptRetiredNs",
        )
        private const val OP_READINESS = "Readiness"
        private const val OP_GET_JOB = "GetJob"
        private const val OP_GET_JOB_MISSING = "GetJobMissing"
        private const val OP_RETAINED_HISTORY = "RetainedLibraryRefreshHistory"
        private const val OP_ALL_ACTIVE_MEMBERSHIP = "AllActiveLibraryMembership"
        private const val OP_EXECUTOR_CONTENTION = "ExecutorContention"
        private const val OP_CONTROL = "InstrumentationControl"
        private const val OP_RUNTIME_TEARDOWN = "RuntimeTeardown"
        private const val OP_RETAINED_HISTORY_WAL_PROBE = "RetainedHistoryWalProbe"
        private const val OP_RETAINED_HISTORY_DEADLINE_PROBE = "RetainedHistoryDeadlineProbe"
        private const val OP_RETAINED_HISTORY_SNAPSHOT_CANCEL =
            "RetainedHistorySnapshotCancellation"
        private const val OP_RESOURCE_ADMISSION_BOUNDARIES = "ResourceAdmissionBoundaries"
        private const val OP_ORDINARY_READ_BASELINE = "OrdinaryReadBaseline"
        private const val OP_ORDINARY_READ_OVERLAP = "OrdinaryReadMembershipOverlap"
        private const val OP_ORDINARY_WRITE_BASELINE = "OrdinaryWriteBaseline"
        private const val OP_ORDINARY_WRITE_OVERLAP = "OrdinaryWriteMembershipOverlap"
        private const val HISTORY_REQUEST_DEADLINE_MS = 2_000L
        private const val PHASE_SQL = "sql"
        private const val PHASE_ASSEMBLY = "assembly"
        private const val PHASE_SERIALIZATION = "serialization"
        private const val MODE_FRESH = "fresh"
        private const val MODE_WARM = "warm"
        private const val MODE_TEARDOWN = "teardown"
        private fun cacheStateForSampleMode(sampleMode: String): String = when (sampleMode) {
            MODE_WARM -> "warm-process-os-cache-uncontrolled"
            else -> "process-cold-os-cache-uncontrolled"
        }
        private const val ARG_PROFILE_ID = "profileId"
        private const val ARG_FRESH_SAMPLES = "freshSamples"
        private const val ARG_WARMED_SAMPLES = "warmedSamples"
        private const val ARG_DIAGNOSTIC_SAMPLES = "diagnosticSamples"
        private const val PROFILE_CORRECTNESS = "correctness-anchor"
        private val PROFILES = setOf(
            PROFILE_CORRECTNESS,
            "representative-proposed",
            "stress-proposed",
        )
        private const val DEFAULT_FRESH_SAMPLES = 10
        private const val DEFAULT_WARMED_SAMPLES = 30
        private const val DEFAULT_DIAGNOSTIC_SAMPLES = 1
        private const val MAX_FRESH_SAMPLES = 20
        private const val MAX_WARM_SAMPLES = 60
        private const val MAX_DIAGNOSTIC_SAMPLES = 5
        private const val RECOVERY_DELAY_MS = 1_000L
        private const val TERMINAL_REPORT_POLL_INTERVAL_MS = 50L

        private const val STORAGE_ACCESS_POLL_INTERVAL_MS = 50L
        private const val UI_STATE_POLL_INTERVAL_MS = 100L
        private const val STATUS_STORAGE_ACCESS_VERIFIED = "Storage access verified"
        private const val STATUS_STORAGE_ACCESS_MISSING = "Storage access missing"
        private const val MAX_APP_OPS_DIAGNOSTIC_CHARS = 2_048
    }
}
