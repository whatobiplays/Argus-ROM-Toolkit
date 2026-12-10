package com.argusromtoolkit.argus

import android.app.Activity
import android.os.Build
import android.os.Debug
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.os.Trace
import android.util.Log
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.TimeUnit

/** Names one fixture profile from the native measurement catalog. */
private data class WorkloadProfile(val id: String) {
    companion object {
        const val EXTRA_PROFILE = "observer.profile"
        val all = listOf(
            WorkloadProfile("correctness-anchor"),
            WorkloadProfile("representative-proposed"),
            WorkloadProfile("stress-proposed"),
        )

        fun fromId(id: String?): WorkloadProfile? = all.firstOrNull { it.id == id }
    }
}

/** Holds the identity returned by a complete fixture manifest verification. */
private data class VerifiedMeasurementFixture(
    val jobRunId: String,
    val priorGameIds: Array<String>,
    val manifestFingerprint: String,
)

/** Runs bounded ObserverV1 measurements against the initialized application runtime. */
class ObserverMeasurementActivity : Activity() {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val activityWorkGate = ObserverMeasurementActivityWorkGate()
    private val worker = Executors.newSingleThreadExecutor()
    private val fixturePhaseExecutor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "observer-fixture-phase").apply { isDaemon = true }
    }
    private val fixturePhaseRunner = BoundedFixturePhaseRunner(fixturePhaseExecutor)
    private val phaseMonitor = ScheduledThreadPoolExecutor(1).apply {
        setExecuteExistingDelayedTasksAfterShutdownPolicy(true)
        setContinueExistingPeriodicTasksAfterShutdownPolicy(false)
        setRemoveOnCancelPolicy(true)
    }
    private lateinit var status: TextView
    /** Keeps terminal records discoverable while fixture and runtime status changes. */
    private lateinit var sampleReport: TextView
    private lateinit var permissionStatus: TextView
    private lateinit var runButton: Button
    private var operation = OP_READINESS
    private var workloadProfile = WorkloadProfile.all.first()
    private var jobRunId = ""
    private var priorGameIds = emptyArray<String>()
    private var runtimePollCount = 0
    private var runtimeWaitLogged = false
    private var cancelPhase: Int? = null
    private var cancelOnLifecycle = false
    private var validateExistingFixture = false
    private var timeoutPolicy = ObserverMeasurementTimeoutPolicy.fromArguments { null }
    private var lastOperationStatus: String? = null
    private var cancellationTraceCookie: Int? = null
    private var nextCancellationTraceCookie = 1
    private var sampleMode = "fresh"
    private var sampleIndex = 0
    private var runId = ""
    private var expectedStatus = ""
    private var periodicPssSamplingEnabled = true
    private var fixtureVerified = false
    private var fixtureManifestFingerprint: String? = null
    private var sampleFixtureFingerprint: String? = null
    private var runtimeWaitStartedAt = 0L
    private var storageAccessVerified = false
    private var runtimeShutdownStarted = false
    private var shutdownPhaseMonitorAfterSample = false
    private var sampleTask: ScheduledFuture<*>? = null
    private var sampleCollector: MeasurementPssSampler? = null
    private val cancellationTraceLock = Any()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(createContent())
        Log.i(TAG, "state=activity_created")
        activeActivity = this
        SAMPLE_HANDOFF.lastCompletedReport()?.let {
            sampleReport.contentDescription = "$SAMPLE_REPORT_PREFIX$it"
        }
        val deferredIntent = pendingActivityIntent
        if (deferredIntent != null) {
            pendingActivityIntent = null
            activateIntent(deferredIntent)
        } else if (!SAMPLE_HANDOFF.defer(intent)) {
            activateIntent(intent)
        }
    }

    override fun onNewIntent(intent: android.content.Intent) {
        super.onNewIntent(intent)
        if (!SAMPLE_HANDOFF.defer(intent)) activateIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        activeActivity = this
    }

    override fun onStop() {
        if (!runtimeShutdownStarted) requestCancellation(TRACE_LIFECYCLE_CANCEL)
        super.onStop()
    }

    override fun onDestroy() {
        activityWorkGate.markDestroyed()
        mainHandler.removeCallbacksAndMessages(null)
        if (!runtimeShutdownStarted) requestCancellation(TRACE_LIFECYCLE_CANCEL)
        sampleTask?.cancel(false)
        worker.shutdown()
        fixturePhaseExecutor.shutdownNow()
        if (SAMPLE_HANDOFF.activeContext() == null) {
            phaseMonitor.shutdown()
        } else {
            shutdownPhaseMonitorAfterSample = true
        }
        if (activeActivity === this) activeActivity = null
        super.onDestroy()
    }

    private fun activateIntent(newIntent: android.content.Intent) {
        setIntent(newIntent)
        if (!acceptIntent(newIntent)) {
            status.text = STATUS_INVALID_PROFILE
            return
        }
        storageAccessVerified = false
        permissionStatus.text = STATUS_STORAGE_ACCESS_CHECKING
        permissionStatus.contentDescription = STATUS_STORAGE_ACCESS_CHECKING
        runtimePollCount = 0
        runtimeWaitStartedAt = 0L
        runtimeWaitLogged = false
        waitForRuntime()
    }

    private fun acceptIntent(newIntent: android.content.Intent): Boolean {
        workloadProfile = WorkloadProfile.fromId(
            newIntent.getStringExtra(WorkloadProfile.EXTRA_PROFILE) ?: WorkloadProfile.all.first().id,
        ) ?: return false
        operation = newIntent.getStringExtra(EXTRA_OPERATION) ?: OP_READINESS
        if (!isMeasurableOperation(operation)) return false
        validateExistingFixture = newIntent.getBooleanExtra(EXTRA_VALIDATE_EXISTING, false)
        cancelPhase = when (newIntent.getStringExtra(EXTRA_CANCEL_PHASE)) {
            "sql" -> PHASE_SQL
            "assembly" -> PHASE_ASSEMBLY
            "serialization" -> PHASE_SERIALIZATION
            else -> null
        }
        cancelOnLifecycle = newIntent.getBooleanExtra(EXTRA_CANCEL_ON_LIFECYCLE, false)
        sampleMode = newIntent.getStringExtra(EXTRA_SAMPLE_MODE) ?: "fresh"
        if (sampleMode !in setOf("fresh", "warm", "teardown")) return false
        sampleIndex = newIntent.getIntExtra(EXTRA_SAMPLE_INDEX, 0)
        if (sampleIndex !in 0..MAX_SAMPLE_INDEX) return false
        runId = newIntent.getStringExtra(EXTRA_RUN_ID).orEmpty()
        if (!RUN_ID_PATTERN.matches(runId)) return false
        expectedStatus = newIntent.getStringExtra(EXTRA_EXPECTED_STATUS).orEmpty()
        periodicPssSamplingEnabled = newIntent.getBooleanExtra(
            EXTRA_PERIODIC_PSS_SAMPLING_ENABLED,
            true,
        )
        fixtureVerified = false
        fixtureManifestFingerprint = null
        timeoutPolicy = try {
            timeoutPolicyFromIntent(newIntent)
        } catch (error: IllegalArgumentException) {
            Log.e(TAG, "state=invalid_timeout_policy errorType=${error.javaClass.simpleName}")
            return false
        }
        return true
    }

    private fun timeoutPolicyFromIntent(
        measurementIntent: android.content.Intent,
    ): ObserverMeasurementTimeoutPolicy {
        fun seconds(
            extraName: String,
            defaultMs: Long,
            minimumSeconds: Int,
            maximumSeconds: Int,
        ): String {
            val timeoutMs = ObserverMeasurementTimeoutPolicy.validateTimeoutMs(
                extraName,
                measurementIntent.getLongExtra(extraName, defaultMs),
                minimumSeconds,
                maximumSeconds,
            )
            return (timeoutMs / 1_000L).toString()
        }

        val arguments = mapOf(
            ObserverMeasurementTimeoutPolicy.ARG_RUNTIME_INITIALIZATION_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_RUNTIME_INITIALIZATION_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_RUNTIME_INITIALIZATION_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_RUNTIME_INITIALIZATION_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_RUNTIME_INITIALIZATION_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_FIXTURE_PREPARATION_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_FIXTURE_PREPARATION_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_FIXTURE_PREPARATION_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_FIXTURE_PREPARATION_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_FIXTURE_PREPARATION_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_FIXTURE_VALIDATION_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_FIXTURE_VALIDATION_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_FIXTURE_VALIDATION_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_FIXTURE_VALIDATION_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_FIXTURE_VALIDATION_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_PERMISSION_CONFIRMATION_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_PERMISSION_CONFIRMATION_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_PERMISSION_CONFIRMATION_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_PERMISSION_CONFIRMATION_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_PERMISSION_CONFIRMATION_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_PHASE_WAIT_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_PHASE_WAIT_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_PHASE_WAIT_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_PHASE_WAIT_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_PHASE_WAIT_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_NATIVE_REQUEST_BUDGET_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_NATIVE_REQUEST_BUDGET_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_NATIVE_REQUEST_BUDGET_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_NATIVE_REQUEST_BUDGET_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_NATIVE_REQUEST_BUDGET_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_TERMINAL_REPORT_MARGIN_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_TERMINAL_REPORT_MARGIN_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_TERMINAL_REPORT_MARGIN_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_TERMINAL_REPORT_MARGIN_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_TERMINAL_REPORT_MARGIN_SECONDS,
            ),
            ObserverMeasurementTimeoutPolicy.ARG_LIFECYCLE_PHASE_GATE_SECONDS to seconds(
                ObserverMeasurementTimeoutPolicy.EXTRA_LIFECYCLE_PHASE_GATE_MS,
                ObserverMeasurementTimeoutPolicy.DEFAULT_LIFECYCLE_PHASE_GATE_SECONDS * 1_000L,
                ObserverMeasurementTimeoutPolicy.MIN_LIFECYCLE_PHASE_GATE_SECONDS,
                ObserverMeasurementTimeoutPolicy.MAX_LIFECYCLE_PHASE_GATE_SECONDS,
            ),
        )
        return ObserverMeasurementTimeoutPolicy.fromArguments { arguments[it] }
    }

    private fun createContent(): LinearLayout {
        status = TextView(this).apply { text = "Waiting for runtime" }
        sampleReport = TextView(this).apply {
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_YES
            layoutParams = LinearLayout.LayoutParams(1, 1)
        }
        permissionStatus = TextView(this).apply {
            text = STATUS_STORAGE_ACCESS_CHECKING
            contentDescription = STATUS_STORAGE_ACCESS_CHECKING
        }
        runButton = Button(this).apply {
            text = "Run"
            isEnabled = false
            setOnClickListener(::runMeasurement)
        }
        val cancelButton = Button(this).apply {
            text = "Cancel"
            setOnClickListener {
                val cancelled = requestCancellation(TRACE_CANCEL)
                if (cancelled) status.text = STATUS_CANCEL_REQUESTED
            }
        }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(permissionStatus)
            addView(status)
            addView(sampleReport)
            addView(runButton)
            addView(cancelButton)
        }
    }

    private fun waitForRuntime() {
        if (!activityWorkGate.isActive()) return
        runButton.isEnabled = false
        status.text = "Waiting for runtime"
        if (runtimeWaitStartedAt == 0L) {
            runtimeWaitStartedAt = SystemClock.elapsedRealtime()
        }
        if (!verifyStorageAccessFromApplicationProcess()) {
            publishFixtureFailure(
                reason = "storage_access_missing",
                failure = ObserverMeasurementFixtureFailure(
                    "storage_permission",
                    "StorageAccessMissing",
                ),
                elapsedMs = SystemClock.elapsedRealtime() - runtimeWaitStartedAt,
            )
            return
        }
        val runtimeReady = try {
            ObserverMeasurementNative.nativeRuntimeReady()
        } catch (error: LinkageError) {
            Log.e(TAG, "state=native_readiness_failed errorType=${error.javaClass.simpleName}")
            status.text = "Runtime initialization failed"
            publishFixtureFailure(
                reason = "runtime_initialization_failed",
                failure = ObserverMeasurementFixtureFailure(
                    "runtime_availability",
                    "NativeLinkageError",
                ),
                configuredDeadlineMs = timeoutPolicy.runtimeInitializationTimeoutMs,
                elapsedMs = SystemClock.elapsedRealtime() - runtimeWaitStartedAt,
            )
            return
        } catch (error: RuntimeException) {
            Log.e(TAG, "state=native_readiness_failed errorType=${error.javaClass.simpleName}")
            status.text = "Runtime initialization failed"
            publishFixtureFailure(
                reason = "runtime_initialization_failed",
                failure = ObserverMeasurementFixtureFailure(
                    "runtime_availability",
                    "RuntimeInitializationFailed",
                ),
                configuredDeadlineMs = timeoutPolicy.runtimeInitializationTimeoutMs,
                elapsedMs = SystemClock.elapsedRealtime() - runtimeWaitStartedAt,
            )
            return
        }
        if (runtimeReady) {
            Log.i(
                TAG,
                "state=runtime_ready polls=$runtimePollCount " +
                    "elapsedMs=${SystemClock.elapsedRealtime() - runtimeWaitStartedAt}",
            )
            activityWorkGate.runIfActive { prepareFixture() }
            return
        }
        if (SystemClock.elapsedRealtime() - runtimeWaitStartedAt >=
            timeoutPolicy.runtimeInitializationTimeoutMs
        ) {
            status.text = "Runtime unavailable"
            val elapsedMs = SystemClock.elapsedRealtime() - runtimeWaitStartedAt
            Log.e(
                TAG,
                "state=runtime_unavailable polls=$runtimePollCount " +
                    "deadlineMs=${timeoutPolicy.runtimeInitializationTimeoutMs} elapsedMs=$elapsedMs",
            )
            publishFixtureFailure(
                reason = "runtime_unavailable",
                failure = ObserverMeasurementFixtureFailure(
                    "runtime_availability",
                    "RuntimeNotReady",
                ),
                configuredDeadlineMs = timeoutPolicy.runtimeInitializationTimeoutMs,
                elapsedMs = elapsedMs,
            )
            return
        }
        if (!runtimeWaitLogged) {
            runtimeWaitLogged = true
            Log.i(TAG, "state=waiting_for_runtime")
        }
        activityWorkGate.runIfActive {
            mainHandler.postDelayed(::waitForRuntime, RUNTIME_POLL_INTERVAL_MS)
        }
    }

    /** Checks effective all-files access in the measurement application's process. */
    private fun verifyStorageAccessFromApplicationProcess(): Boolean {
        if (storageAccessVerified) return true

        val allowed = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            try {
                Environment.isExternalStorageManager()
            } catch (error: SecurityException) {
                Log.e(
                    TAG,
                    "state=app_context_storage_access_check_failed " +
                        "errorType=${error.javaClass.simpleName}",
                )
                false
            }
        } else {
            false
        }
        if (!allowed) {
            status.text = STATUS_STORAGE_ACCESS_MISSING
            permissionStatus.text = STATUS_STORAGE_ACCESS_MISSING
            permissionStatus.contentDescription = STATUS_STORAGE_ACCESS_MISSING
            Log.e(TAG, "state=app_context_storage_access_missing")
            return false
        }

        storageAccessVerified = true
        permissionStatus.text = STATUS_STORAGE_ACCESS_VERIFIED
        permissionStatus.contentDescription = STATUS_STORAGE_ACCESS_VERIFIED
        Log.i(TAG, "state=app_context_storage_access_verified")
        return true
    }

    private fun prepareFixture() {
        if (!activityWorkGate.isActive()) return
        status.text = "Checking fixture manifest"
        val selectedProfile = workloadProfile
        val setupStartedAt = SystemClock.elapsedRealtime()
        val phase = if (validateExistingFixture) "validation" else "preparation"
        val timeoutMs = fixtureTimeoutMs(validateExistingFixture)
        Log.i(
            TAG,
            "state=fixture_setup_started profile=${selectedProfile.id} " +
                "phase=$phase deadlineMs=$timeoutMs",
        )
        worker.execute {
            if (!activityWorkGate.isActive()) return@execute
            val nativeResult = try {
                runFixturePhase(
                    phase,
                    selectedProfile,
                    timeoutMs,
                ) {
                    if (validateExistingFixture) {
                        ObserverMeasurementNative.nativeValidateFixture(selectedProfile.id)
                    } else {
                        ObserverMeasurementNative.nativePrepareFixture(selectedProfile.id)
                    }
                }
            } catch (error: FixturePhaseTimeoutException) {
                Log.e(
                    TAG,
                    "state=fixture_setup_timeout phase=${error.phase} " +
                        "deadlineMs=${error.timeoutMs} " +
                        "elapsedMs=${SystemClock.elapsedRealtime() - setupStartedAt}",
                )
                runOnUiThreadWhileActive {
                    status.text = "Fixture setup timed out during ${error.phase}"
                    publishFixtureFailure(
                        reason = "fixture_phase_timed_out:${error.phase}",
                        failure = ObserverMeasurementFixtureFailure(
                            "fixture_timeout",
                            if (error.phase == "validation") "ValidationTimeout" else "PreparationTimeout",
                        ),
                        configuredDeadlineMs = error.timeoutMs,
                        elapsedMs = SystemClock.elapsedRealtime() - setupStartedAt,
                    )
                }
                return@execute
            } catch (error: RuntimeException) {
                Log.e(
                    TAG,
                    "state=fixture_native_call_failed phase=$phase " +
                        "errorType=${error.javaClass.simpleName} " +
                        "elapsedMs=${SystemClock.elapsedRealtime() - setupStartedAt}",
                )
                runOnUiThreadWhileActive {
                    status.text = "Fixture operation failed"
                    publishFixtureFailure(
                        reason = "fixture_native_call_failed",
                        failure = ObserverMeasurementFixtureFailure(
                            if (phase == "validation") "retained_fixture_validation" else "fixture_preparation",
                            "NativeCallException",
                        ),
                        configuredDeadlineMs = timeoutMs,
                        elapsedMs = SystemClock.elapsedRealtime() - setupStartedAt,
                    )
                }
                return@execute
            } catch (error: LinkageError) {
                Log.e(
                    TAG,
                    "state=fixture_native_linkage_failed phase=$phase " +
                        "errorType=${error.javaClass.simpleName} " +
                        "elapsedMs=${SystemClock.elapsedRealtime() - setupStartedAt}",
                )
                runOnUiThreadWhileActive {
                    status.text = "Fixture runtime unavailable"
                    publishFixtureFailure(
                        reason = "fixture_native_linkage_failed",
                        failure = ObserverMeasurementFixtureFailure(
                            "runtime_availability",
                            "NativeLinkageError",
                        ),
                        configuredDeadlineMs = timeoutMs,
                        elapsedMs = SystemClock.elapsedRealtime() - setupStartedAt,
                    )
                }
                return@execute
            }
            val nativeFailure = classifyFixtureNativeFailure(nativeResult, phase)
            if (nativeFailure != null) {
                val elapsedMs = SystemClock.elapsedRealtime() - setupStartedAt
                Log.e(
                    TAG,
                    "state=fixture_native_failure stage=${nativeFailure.stage} " +
                        "category=${nativeFailure.category} deadlineMs=$timeoutMs elapsedMs=$elapsedMs",
                )
                runOnUiThreadWhileActive {
                    status.text = "Fixture failed: ${nativeFailure.stage} (${nativeFailure.category})"
                    publishFixtureFailure(
                        reason = "fixture_native_failure",
                        failure = nativeFailure,
                        configuredDeadlineMs = timeoutMs,
                        elapsedMs = elapsedMs,
                    )
                }
                return@execute
            }
            if (!activityWorkGate.isActive()) return@execute
            val parsed = try {
                runFixturePhase(
                    "manifest_verification",
                    selectedProfile,
                    fixtureTimeoutMs(validatingExisting = true),
                ) { parseAndVerifyFixture(nativeResult, selectedProfile) }
            } catch (error: Exception) {
                Log.e(
                    TAG,
                    "state=fixture_manifest_rejected errorType=${error.javaClass.simpleName} " +
                        "deadlineMs=${fixtureTimeoutMs(validatingExisting = true)} " +
                        "elapsedMs=${SystemClock.elapsedRealtime() - setupStartedAt}",
                )
                runOnUiThreadWhileActive {
                    status.text = "Fixture manifest rejected"
                    publishFixtureFailure(
                        reason = "fixture_manifest_rejected",
                        failure = ObserverMeasurementFixtureFailure(
                            "manifest_verification",
                            "MalformedManifest",
                        ),
                        configuredDeadlineMs = fixtureTimeoutMs(validatingExisting = true),
                        elapsedMs = SystemClock.elapsedRealtime() - setupStartedAt,
                    )
                }
                return@execute
            }
            runOnUiThreadWhileActive {
                jobRunId = parsed.jobRunId
                priorGameIds = parsed.priorGameIds
                fixtureManifestFingerprint = parsed.manifestFingerprint
                fixtureVerified = true
                status.contentDescription = "$FIXTURE_MANIFEST_PREFIX${parsed.manifestFingerprint}"
                status.text = fixtureReadyStatus(lastOperationStatus)
                runButton.isEnabled = true
                Log.i(
                    TAG,
                    "state=fixture_verified profile=${selectedProfile.id} " +
                        "priorIdCount=${parsed.priorGameIds.size} " +
                        "manifestSha256=${parsed.manifestFingerprint}",
                )
                Log.i(
                    TAG,
                    "state=fixture_setup_completed profile=${selectedProfile.id} " +
                        "phase=$phase elapsedMs=${SystemClock.elapsedRealtime() - setupStartedAt}",
                )
            }
        }
    }

    /** Posts fixture status updates only while this Activity is still active. */
    private fun runOnUiThreadWhileActive(action: () -> Unit) {
        val callback = activityWorkGate.callbackIfActive(action) ?: return
        runOnUiThread { callback() }
    }

    private fun <T> runFixturePhase(
        phase: String,
        profile: WorkloadProfile,
        timeoutMs: Long,
        action: () -> T,
    ): T {
        val startedAt = SystemClock.elapsedRealtime()
        val active = AtomicBoolean(true)
        val heartbeat = object : Runnable {
            override fun run() {
                if (!active.get() || !activityWorkGate.isActive()) return
                val elapsedMs = SystemClock.elapsedRealtime() - startedAt
                val nativeProgress = drainFixtureProgress(phase, profile)
                Log.i(
                    TAG,
                    "state=fixture_phase_heartbeat phase=$phase profile=${profile.id} " +
                        "elapsedMs=$elapsedMs deadlineMs=$timeoutMs " +
                        "progressCaptureVersion=1 $nativeProgress " +
                        fixtureEnvironmentSnapshot(),
                )
                activityWorkGate.runIfActive {
                    mainHandler.postDelayed(this, FIXTURE_PROGRESS_INTERVAL_MS)
                }
            }
        }
        Log.i(
            TAG,
            "state=fixture_phase_started phase=$phase profile=${profile.id} " +
                "deadlineMs=$timeoutMs progressCaptureVersion=1 " +
                fixtureEnvironmentSnapshot(),
        )
        activityWorkGate.runIfActive {
            mainHandler.postDelayed(heartbeat, FIXTURE_PROGRESS_INTERVAL_MS)
        }
        var outcome = "failed"
        return try {
            fixturePhaseRunner.run(phase, timeoutMs, action).also { outcome = "completed" }
        } catch (error: FixturePhaseTimeoutException) {
            outcome = "timed_out"
            Log.e(
                TAG,
                "state=fixture_phase_timed_out phase=$phase profile=${profile.id} " +
                    "deadlineMs=$timeoutMs elapsedMs=${SystemClock.elapsedRealtime() - startedAt}",
            )
            throw error
        } finally {
            active.set(false)
            mainHandler.removeCallbacks(heartbeat)
            val elapsedMs = SystemClock.elapsedRealtime() - startedAt
            val nativeProgress = drainFixtureProgress(phase, profile)
            Log.i(
                TAG,
                "state=fixture_phase_heartbeat phase=$phase profile=${profile.id} " +
                    "elapsedMs=$elapsedMs deadlineMs=$timeoutMs " +
                    "progressCaptureVersion=1 $nativeProgress " +
                    fixtureEnvironmentSnapshot(),
            )
            if (outcome == "completed") {
                ObserverMeasurementNative.nativeClearFixtureProgress()
                Log.i(
                    TAG,
                    "state=fixture_phase_completed phase=$phase profile=${profile.id} " +
                        "elapsedMs=$elapsedMs",
                )
            } else {
                Log.i(
                    TAG,
                    "state=fixture_phase_finished phase=$phase profile=${profile.id} " +
                        "outcome=$outcome elapsedMs=$elapsedMs",
                )
            }
        }
    }

    private fun drainFixtureProgress(phase: String, profile: WorkloadProfile): String {
        val defaultSnapshot =
            "stage=unavailable category=unavailable eventSequence=0 completedCount=0 " +
                "totalCount=0 elapsedMs=0 lastProgressAgeMs=0 droppedCount=0"
        return try {
            var snapshot: String? = null
            ObserverMeasurementNative.nativeDrainFixtureProgress()
                .lineSequence()
                .filter(String::isNotBlank)
                .forEach { line ->
                    when {
                        line.startsWith("event ") -> Log.i(
                            TAG,
                            "state=fixture_phase_progress phase=$phase profile=${profile.id} " +
                                line.removePrefix("event "),
                        )

                        line.startsWith("snapshot ") -> {
                            snapshot = line.removePrefix("snapshot ")
                        }

                        else -> Log.e(
                            TAG,
                            "state=fixture_progress_capture_failed phase=$phase " +
                                "category=malformed_payload",
                        )
                    }
                }
            snapshot ?: run {
                Log.e(
                    TAG,
                    "state=fixture_progress_capture_failed phase=$phase " +
                        "category=snapshot_missing",
                )
                defaultSnapshot
            }
        } catch (error: LinkageError) {
            Log.e(
                TAG,
                "state=fixture_progress_capture_failed phase=$phase category=linkage " +
                    "errorType=${error.javaClass.simpleName}",
            )
            defaultSnapshot
        } catch (error: RuntimeException) {
            Log.e(
                TAG,
                "state=fixture_progress_capture_failed phase=$phase category=runtime " +
                    "errorType=${error.javaClass.simpleName}",
            )
            defaultSnapshot
        }
    }

    /** Reads setup-only counters for this process and its app data filesystem. */
    private fun fixtureEnvironmentSnapshot(): String {
        fun processIoBytes(counter: String): String =
            runCatching {
                java.io.File("/proc/self/io").useLines { lines ->
                    lines.firstNotNullOfOrNull { line ->
                        val (name, value) = line.split(':', limit = 2)
                        value.trim().toLongOrNull()?.takeIf { name == counter }
                    }
                }
            }.getOrNull()?.toString() ?: "unavailable"

        val processCpuTimeMs =
            runCatching { android.os.Process.getElapsedCpuTime().toString() }
                .getOrDefault("unavailable")
        val processThreadCount =
            runCatching { java.io.File("/proc/self/task").list()?.size?.toString() }
                .getOrNull() ?: "unavailable"
        val cpuTicks =
            runCatching {
                java.io.File("/proc/stat").useLines { lines ->
                    val counters =
                        lines.firstOrNull { it.startsWith("cpu ") }
                            ?.trim()
                            ?.split(Regex("\\s+"))
                            ?.drop(1)
                            ?.mapNotNull(String::toLongOrNull)
                    counters?.takeIf { it.size >= 4 }?.let {
                        (it[3] + (it.getOrNull(4) ?: 0L)) to it.sum()
                    }
                }
            }.getOrNull()
        val availableCpuCores =
            runCatching { Runtime.getRuntime().availableProcessors().toString() }
                .getOrDefault("unavailable")
        val deviceCpuIdleTicks = cpuTicks?.first?.toString() ?: "unavailable"
        val deviceCpuTotalTicks = cpuTicks?.second?.toString() ?: "unavailable"
        val storage = runCatching { android.os.StatFs(filesDir.absolutePath) }.getOrNull()
        val dataFreeBytes = storage?.availableBytes?.toString() ?: "unavailable"
        val dataTotalBytes = storage?.totalBytes?.toString() ?: "unavailable"
        val thermalStatus =
            runCatching {
                getSystemService(android.os.PowerManager::class.java)
                    ?.currentThermalStatus
                    ?.toString()
            }.getOrNull() ?: "unavailable"
        val wifiState =
            runCatching {
                when (
                    android.provider.Settings.Global.getInt(
                        contentResolver,
                        android.provider.Settings.Global.WIFI_ON,
                        -1,
                    )
                ) {
                    1 -> "on"
                    0 -> "off"
                    else -> "unavailable"
                }
            }.getOrDefault("unavailable")

        return "environmentCaptureVersion=1 availableCpuCores=$availableCpuCores " +
            "deviceCpuIdleTicks=$deviceCpuIdleTicks deviceCpuTotalTicks=$deviceCpuTotalTicks " +
            "processCpuTimeMs=$processCpuTimeMs processThreadCount=$processThreadCount " +
            "processReadBytes=${processIoBytes("read_bytes")} " +
            "processWriteBytes=${processIoBytes("write_bytes")} dataFreeBytes=$dataFreeBytes " +
            "dataTotalBytes=$dataTotalBytes thermalStatus=$thermalStatus wifiState=$wifiState"
    }

    private fun fixtureTimeoutMs(validatingExisting: Boolean): Long =
        if (validatingExisting) {
            timeoutPolicy.fixtureValidationTimeoutMs
        } else {
            timeoutPolicy.fixturePreparationTimeoutMs
        }

    /** Verifies fixture fields, relationships, and overflow-safe cardinalities. */
    private fun parseAndVerifyFixture(
        text: String,
        profile: WorkloadProfile,
    ): VerifiedMeasurementFixture {
        val values = linkedMapOf<String, String>()
        text.lineSequence().filter { it.isNotEmpty() }.forEach { line ->
            val separator = line.indexOf('=')
            require(separator > 0) { "malformed fixture output" }
            val key = line.substring(0, separator)
            require(values.put(key, line.substring(separator + 1)) == null) {
                "duplicate fixture field"
            }
        }
        require(values.keys == EXPECTED_FIXTURE_OUTPUT_FIELDS) {
            "fixture output fields do not match the versioned manifest"
        }
        val manifest = EXPECTED_MANIFEST_FIELDS.associateWith { field ->
            values.getValue(field)
        }
        require(manifest.getValue("manifest.profileId") == profile.id) {
            "fixture profile does not match the selected profile"
        }
        require(manifest.getValue("manifest.fixtureVersion") == FIXTURE_VERSION.toString()) {
            "fixture version is unsupported"
        }
        require(manifest.getValue("manifest.relationshipsValid") == "true") {
            "fixture relationship verification failed"
        }
        fun count(field: String): Long = manifest.getValue("manifest.$field")
            .toLongOrNull()
            ?.also { require(it >= 0) { "manifest.$field cannot be negative" } }
            ?: error("manifest.$field is not a non-negative integer")

        val gameCount = count("activeGameCount")
        val identityCount = count("identityCount")
        val membershipCount = count("membershipCount")
        val identitiesPerGame = count("identitiesPerGame")
        val retainedJobs = count("retainedJobCount")
        val priorLookupCount = count("priorLookupCount")
        require(gameCount > 0 && identitiesPerGame in 1L..3L) {
            "manifest has an invalid active membership shape"
        }
        val expectedMembershipCount = checkedObserverFixtureProduct(
            "membership cardinality",
            gameCount,
            identitiesPerGame,
        )
        require(membershipCount == expectedMembershipCount && identityCount == membershipCount) {
            "membership and identity cardinalities do not match"
        }
        require(count("membershipIdentityBindingCount") == gameCount) {
            "not every Game has the expected membership binding"
        }
        require(count("deterministicMembershipIdentityCount") == membershipCount) {
            "deterministic membership identities are incomplete"
        }
        require(retainedJobs > 0 && count("scanRunCount") == retainedJobs) {
            "retained jobs and ScanRuns do not match"
        }
        val expectedLibraryRootCount = checkedObserverFixtureSum(
            "library root cardinality",
            1,
            checkedObserverFixtureProduct("library root cardinality", 2, retainedJobs),
        )
        require(count("libraryRootCount") == expectedLibraryRootCount) {
            "fixture root cardinality does not match its jobs"
        }
        val requestedTargets = count("requestedTargetCount")
        val admittedTargets = count("admittedTargetCount")
        val excludedTargets = count("excludedTargetCount")
        val expectedRequestedTargets = checkedObserverFixtureProduct(
            "requested target cardinality",
            2,
            retainedJobs,
        )
        val classifiedTargetCount = checkedObserverFixtureSum(
            "classified target cardinality",
            admittedTargets,
            excludedTargets,
        )
        require(requestedTargets == expectedRequestedTargets &&
            classifiedTargetCount == requestedTargets
        ) {
            "fixture target cardinalities do not match its jobs"
        }
        require(count("retryLinkCount") == retainedJobs / 2) {
            "fixture Retry edge cardinality does not match its jobs"
        }
        require(priorLookupCount in 3L..MAX_PRIOR_LOOKUP_COUNT.toLong() &&
            count("priorActiveCount") == 1L &&
            count("priorRedirectCount") == 1L &&
            count("priorAbsentCount") == priorLookupCount - 2
        ) {
            "prior-ID lookup cases do not match the profile"
        }
        require(count("gameTitleLength") in 32L..128L &&
            count("sourceLocationLength") in 48L..192L
        ) {
            "fixture field lengths are outside the closed profile range"
        }
        val jobId = values["jobRunId"].orEmpty()
        require(jobId.isNotEmpty()) { "GetJob fixture ID is missing" }
        val ids = values["priorGameIds"].orEmpty().split(',').toTypedArray()
        require(ids.size == priorLookupCount.toInt()) { "prior GameId count is incomplete" }
        require(ids.all { GAME_ID_PATTERN.matches(it) }) { "prior GameId is malformed" }
        require(ids.toSet().size == ids.size) { "prior GameIds are not unique" }
        val fingerprint = MessageDigest.getInstance("SHA-256")
            .digest(
                values.toSortedMap().entries.joinToString("\n") { (key, value) ->
                    "$key=$value"
                }.toByteArray(Charsets.UTF_8),
            )
            .joinToString("") { byte -> "%02x".format(byte.toInt() and 0xff) }
        return VerifiedMeasurementFixture(jobId, ids, fingerprint)
    }

    private fun publishFixtureFailure(
        reason: String,
        failure: ObserverMeasurementFixtureFailure = ObserverMeasurementFixtureFailure(
            "fixture_preparation",
            "NativeFixtureError",
        ),
        configuredDeadlineMs: Long? = null,
        elapsedMs: Long = 0L,
    ) {
        fixtureVerified = false
        status.text = STATUS_FIXTURE_FAILURE
        val failureReason = "fixture_failure:${failure.stage}:${failure.category}"
        Log.e(
            TAG,
            "state=fixture_failure reason=$reason stage=${failure.stage} " +
                "category=${failure.category} " +
                "deadlineMs=${configuredDeadlineMs ?: -1L} elapsedMs=$elapsedMs",
        )
        val record = JSONObject()
            .put("schemaVersion", 1)
            .put("runId", runId)
            .put("processInstanceId", PROCESS_INSTANCE_ID)
            .put("profileId", workloadProfile.id)
            .put("operation", operation)
            .put("sampleMode", sampleMode)
            .put("sampleIndex", sampleIndex)
            .put("terminalStatus", STATUS_FIXTURE_FAILURE)
            .put("valid", false)
            .put("invalidationReasons", JSONArray().put(failureReason))
            .put("checkpoints", JSONArray())
            .put("nativeReport", JSONObject())
            .put(
                "nativeOutcome",
                JSONObject()
                    .put("kind", "fixture_failure")
                    .put("stage", failure.stage)
                    .put("code", failure.category)
                    .put("configuredDeadlineMs", configuredDeadlineMs ?: JSONObject.NULL)
                    .put("elapsedMs", elapsedMs),
            )
            .put("harness", JSONObject())
        sampleReport.contentDescription = "$SAMPLE_REPORT_PREFIX$record"
    }

    private fun runMeasurement(@Suppress("UNUSED_PARAMETER") button: android.view.View) {
        runButton.isEnabled = false
        sampleReport.contentDescription = null
        when (operation) {
            OP_CONTROL -> {
                runControlSample()
                return
            }
            OP_RUNTIME_TEARDOWN -> {
                runRuntimeTeardownSample()
                return
            }
        }
        if (!ObserverMeasurementNative.nativeQueueRun()) {
            status.text = "A measurement is active or queued"
            runButton.isEnabled = true
            return
        }
        // Queue acceptance confirms any timed-out worker has left quarantine.
        finishCancellationTrace()
        status.text = STATUS_WAITING_FOR_NATIVE
        val selectedOperation = operation
        val sampleContext = currentSampleContext(selectedOperation)
        beginSample(sampleContext)
        val selectedJobRunId = jobRunId
        val selectedCancelPhase = cancelPhase
        val selectedCancelOnLifecycle = cancelOnLifecycle
        val selectedExpectedStatus = expectedStatus
        val selectedPriorGameIds = if (
            selectedOperation == OP_ALL_ACTIVE_MEMBERSHIP ||
            selectedOperation == OP_EXECUTOR_CONTENTION ||
            selectedOperation in ORDINARY_MEASUREMENT_OPERATIONS ||
            selectedOperation == OP_RESOURCE_ADMISSION_BOUNDARIES
        ) {
            priorGameIds
        } else {
            emptyArray()
        }
        val sampler = MeasurementPssSampler(periodicPssSamplingEnabled)
        sampleCollector = sampler
        startPssSampling(
            sampler = sampler,
            selectedOperation = selectedOperation,
            selectedCancelPhase = selectedCancelPhase,
            selectedCancelOnLifecycle = selectedCancelOnLifecycle,
        )
        val requestIdentity = newRequestIdentity()
        worker.execute {
            var workerRemainsQuarantined = false
            var nativeRequestElapsedMs = 0L
            val nativeRequestStartedAt = SystemClock.elapsedRealtime()
            val response = try {
                traceObserverOperation(selectedOperation) {
                    ObserverMeasurementNative.nativeRun(
                        if (selectedOperation == OP_GET_JOB_MISSING) OP_GET_JOB else selectedOperation,
                        if (selectedOperation == OP_GET_JOB_MISSING) MISSING_JOB_RUN_ID else selectedJobRunId,
                        selectedPriorGameIds,
                        requestIdentity.requestId,
                        requestIdentity.connectionId,
                        requestIdentity.attemptId,
                    timeoutPolicy.nativeRequestBudgetMs.toInt(),
                        selectedCancelPhase ?: PHASE_NONE,
                    ).also {
                        workerRemainsQuarantined = it.startsWith("ERROR:MeasurementIncomplete")
                    }
                }
            } catch (error: Exception) {
                Log.e(TAG, "state=native_call_exception errorType=${error.javaClass.simpleName}")
                "ERROR:NativeCallException"
            } catch (error: LinkageError) {
                Log.e(TAG, "state=native_linkage_error errorType=${error.javaClass.simpleName}")
                "ERROR:NativeLinkageError"
            } finally {
                nativeRequestElapsedMs = SystemClock.elapsedRealtime() - nativeRequestStartedAt
                if (!workerRemainsQuarantined) finishCancellationTrace()
            }
            val terminalStatus = responseStatus(response, selectedOperation)
            val nativeOutcome = nativeOutcomeEvidence(response, nativeRequestElapsedMs)
            val nativeReport = if (terminalStatus == STATUS_MEASUREMENT_INCOMPLETE) {
                ""
            } else {
                ObserverMeasurementNative.nativeLastReport()
            }
            if (terminalStatus != STATUS_MEASUREMENT_INCOMPLETE) {
                recordReportCounters(nativeReport)
            }
            lastOperationStatus = terminalStatus
            finishPssSample(
                sampler = sampler,
                sampleContext = sampleContext,
                recordOperation = selectedOperation,
                terminalStatus = terminalStatus,
                nativeReport = nativeReport,
                selectedExpectedStatus = selectedExpectedStatus,
                requiredPhases = requiredObserverMeasurementPhases(
                    selectedOperation,
                    selectedCancelPhase,
                ),
                nativeOutcome = nativeOutcome,
            )
        }
    }

    private fun responseStatus(response: String, selectedOperation: String): String {
        if (response.startsWith("ERROR:MeasurementIncomplete")) {
            return STATUS_MEASUREMENT_INCOMPLETE
        }
        val outcome = try {
            JSONObject(response).optJSONObject("outcome")
        } catch (_: Exception) {
            null
        }
        if (outcome == null) return "Invalid ObserverV1 response"
        return when (outcome.optString("kind")) {
            "CompleteSuccess" -> {
                if (selectedOperation != OP_EXECUTOR_CONTENTION) {
                    STATUS_COMPLETE
                } else {
                    val report = parseReport(ObserverMeasurementNative.nativeLastReport())
                    if (
                        report["executorContentionProbeSucceeded"] == "true" &&
                        report["executorContentionOverlap"] == "true"
                    ) {
                        STATUS_EXECUTOR_CONTENTION_COMPLETE
                    } else {
                        STATUS_EXECUTOR_CONTENTION_INCOMPLETE
                    }
                }
            }
            "Failure" -> {
                val failureCode = outcome.optString("code", "InternalError")
                val failureStage = outcome.optString("stage", "")
                if (!isKnownObserverFailureCode(failureCode) ||
                    !isKnownObserverFailureStage(failureStage)
                ) {
                    return "Invalid ObserverV1 response"
                }
                when {
                    selectedOperation == OP_GET_JOB_MISSING && failureCode == "IncompleteHistory" ->
                        STATUS_TYPED_FAILURE_COMPLETE
                    failureCode == "Cancelled" -> {
                        val report = parseReport(ObserverMeasurementNative.nativeLastReport())
                        if (report["cancellationComplete"] == "true") {
                            STATUS_CANCELLED_REUSED
                        } else {
                            STATUS_CANCELLED
                        }
                    }
                    else -> "Failed: $failureCode"
                }
            }
            else -> "Invalid ObserverV1 response"
        }
    }

    /** Records the native terminal category without retaining the request or response payload. */
    private fun nativeOutcomeEvidence(response: String, elapsedMs: Long): JSONObject {
        if (response.startsWith("ERROR:MeasurementIncomplete")) {
            val quarantined = response == "ERROR:MeasurementIncomplete:QuarantineRetained"
            val activePhase = ObserverMeasurementNative.nativeActivePhase()
            return JSONObject()
                .put("kind", "native_cleanup_incomplete")
                .put("workerQuarantined", quarantined)
                .put("activePhaseAtCollection", phaseName(activePhase))
                .put("cancellationGateWaiting", ObserverMeasurementNative.nativePhaseGateWaiting())
                .put("configuredDeadlineMs", timeoutPolicy.nativeRequestBudgetMs)
                .put("elapsedMs", elapsedMs)
        }
        if (response.startsWith("ERROR:")) {
            val code = sanitizedObserverBridgeErrorCode(response.removePrefix("ERROR:"))
            return JSONObject()
                .put("kind", "native_bridge_error")
                .put("code", code)
        }
        val outcome = try {
            JSONObject(response).optJSONObject("outcome")
        } catch (_: Exception) {
            null
        } ?: return JSONObject().put("kind", "invalid_response")

        return when (outcome.optString("kind")) {
            "CompleteSuccess" -> JSONObject().put("kind", "complete_success")
            "Failure" -> {
                val code = outcome.optString("code", "")
                val stage = outcome.optString("stage", "")
                if (!isKnownObserverFailureCode(code) || !isKnownObserverFailureStage(stage)) {
                    return JSONObject().put("kind", "invalid_response")
                }
                val kind = observerMeasurementNativeOutcomeKind(code, stage)
                JSONObject()
                    .put("kind", kind)
                    .put("failureCode", code)
                    .put("failureStage", stage)
                    .also {
                        if (kind == "native_request_timeout") {
                            it.put("configuredDeadlineMs", timeoutPolicy.nativeRequestBudgetMs)
                                .put("elapsedMs", elapsedMs)
                        }
                    }
            }
            else -> JSONObject().put("kind", "invalid_response")
        }
    }

    /** Wraps a measured action in the trace section used by Macrobenchmark. */
    private inline fun <T> traceObserverOperation(operation: String, action: () -> T): T {
        Trace.beginSection(observerTraceSectionName(operation))
        return try {
            action()
        } finally {
            Trace.endSection()
        }
    }

    private fun runControlSample() {
        status.text = STATUS_WAITING_FOR_NATIVE
        val sampleContext = currentSampleContext(OP_CONTROL)
        beginSample(sampleContext)
        val sampler = MeasurementPssSampler()
        sampleCollector = sampler
        startPssSampling(sampler, selectedOperation = OP_CONTROL)
        worker.execute {
            val startedNs = SystemClock.elapsedRealtimeNanos()
            val windowNs = traceObserverOperation(OP_CONTROL) {
                Thread.sleep(CONTROL_WINDOW_MS)
                SystemClock.elapsedRealtimeNanos() - startedNs
            }
            finishPssSample(
                sampler = sampler,
                sampleContext = sampleContext,
                recordOperation = OP_CONTROL,
                terminalStatus = STATUS_CONTROL_COMPLETE,
                nativeReport = "",
                selectedExpectedStatus = expectedStatus,
                requiredPhases = emptySet(),
                extraHarness = JSONObject().put("controlWindowNs", windowNs),
                nativeOutcome = JSONObject()
                    .put("kind", "not_applicable")
                    .put("reason", "instrumentation_control"),
            )
        }
    }

    private fun runRuntimeTeardownSample() {
        status.text = STATUS_WAITING_FOR_NATIVE
        val sampleContext = currentSampleContext(OP_RUNTIME_TEARDOWN)
        beginSample(sampleContext)
        // Runtime shutdown is terminal for this process and does not replace Activity background handling.
        runtimeShutdownStarted = true
        val sampler = MeasurementPssSampler()
        sampleCollector = sampler
        startPssSampling(sampler, selectedOperation = OP_RUNTIME_TEARDOWN)
        worker.execute {
            val fdCountBefore = processFileDescriptorCount()
            val teardownStartedNs = SystemClock.elapsedRealtimeNanos()
            val shutdown = traceObserverOperation(OP_RUNTIME_TEARDOWN) {
                ObserverMeasurementNative.nativeGeneralShutdown()
            }
            val teardownDurationNs = SystemClock.elapsedRealtimeNanos() - teardownStartedNs
            val runtimeReadyAfter = ObserverMeasurementNative.nativeRuntimeReady()
            val fdCountAfter = processFileDescriptorCount()
            val report = parseReport(shutdown).toMutableMap().apply {
                put("runtimeReadyAfter", runtimeReadyAfter.toString())
                put("processFileDescriptorCountBefore", fdCountBefore.toString())
                put("processFileDescriptorCountAfter", fdCountAfter.toString())
            }
            val nativeReport = report.entries.joinToString("\n") { "${it.key}=${it.value}" }
            val complete = report["shutdownResult"] == "ok" &&
                report["shutdownWasIncomplete"] == "false" &&
                report["runtimeReadyAfter"] == "false"
            finishPssSample(
                sampler = sampler,
                sampleContext = sampleContext,
                recordOperation = OP_RUNTIME_TEARDOWN,
                terminalStatus = if (complete) {
                    STATUS_RUNTIME_TEARDOWN_COMPLETE
                } else {
                    STATUS_RUNTIME_TEARDOWN_INCOMPLETE
                },
                nativeReport = nativeReport,
                selectedExpectedStatus = expectedStatus,
                requiredPhases = emptySet(),
                extraHarness = JSONObject()
                    .put("runtimeTeardownDurationNs", teardownDurationNs)
                    .put("processFileDescriptorCountBefore", fdCountBefore)
                    .put("processFileDescriptorCountAfter", fdCountAfter),
                nativeOutcome = JSONObject()
                    .put("kind", "not_applicable")
                    .put("reason", "runtime_teardown"),
            )
        }
    }

    private fun startPssSampling(
        sampler: MeasurementPssSampler,
        selectedOperation: String,
        selectedCancelPhase: Int? = null,
        selectedCancelOnLifecycle: Boolean = false,
    ) {
        if (!activityWorkGate.isActive()) return
        if (!sampler.capture("baseline", runIfActiveAtomically = activityWorkGate::runIfActiveAtomically)) return
        var lastPhase = PHASE_NONE
        var lastPeriodicSampleNs = SystemClock.elapsedRealtimeNanos()
        var cancellationGateReported = false
        val scheduleAccepted = activityWorkGate.runIfActiveAtomically {
            sampleTask = phaseMonitor.scheduleAtFixedRate({
                if (!activityWorkGate.isActive()) return@scheduleAtFixedRate
                val pollStartedNs = SystemClock.elapsedRealtimeNanos()
                var phase = PHASE_NONE
                if (selectedOperation != OP_RUNTIME_TEARDOWN &&
                    !activityWorkGate.runIfActiveAtomically {
                        phase = ObserverMeasurementNative.nativeActivePhase()
                    }
                ) {
                    return@scheduleAtFixedRate
                }
                if (phase != PHASE_NONE && phase != lastPhase) {
                    if (!sampler.capture(
                            "phase:${phaseName(phase)}",
                            runIfActiveAtomically = activityWorkGate::runIfActiveAtomically,
                        )
                    ) {
                        return@scheduleAtFixedRate
                    }
                    lastPhase = phase
                }
                val nowNs = SystemClock.elapsedRealtimeNanos()
                if (sampler.periodicPssSamplingEnabled &&
                    nowNs - lastPeriodicSampleNs >= PERIODIC_PSS_INTERVAL_NS
                ) {
                    if (!sampler.capture(
                            "sampled:${phaseName(phase)}",
                            periodic = true,
                            runIfActiveAtomically = activityWorkGate::runIfActiveAtomically,
                        )
                    ) {
                        return@scheduleAtFixedRate
                    }
                    lastPeriodicSampleNs = nowNs
                }
                if (!cancellationGateReported && selectedCancelPhase != null &&
                    selectedOperation != OP_EXECUTOR_CONTENTION
                ) {
                    var phaseGateWaiting = false
                    if (!activityWorkGate.runIfActiveAtomically {
                            phaseGateWaiting = ObserverMeasurementNative.nativePhaseGateWaiting()
                        }
                    ) {
                        return@scheduleAtFixedRate
                    }
                    if (phaseGateWaiting) {
                        cancellationGateReported = true
                        runOnUiThreadWhileActive {
                            if (selectedCancelOnLifecycle) {
                                status.text = STATUS_PHASE_PAUSED
                            } else {
                                requestCancellation(TRACE_CANCEL)
                                status.text = STATUS_CANCEL_REQUESTED
                            }
                        }
                    }
                }
                val pollFinishedNs = SystemClock.elapsedRealtimeNanos()
                activityWorkGate.runIfActiveAtomically {
                    sampler.recordPhasePoll(pollFinishedNs - pollStartedNs)
                }
            }, 0L, PHASE_POLL_INTERVAL_MS, TimeUnit.MILLISECONDS)
        }
        if (!scheduleAccepted) return
    }

    private fun finishPssSample(
        sampler: MeasurementPssSampler,
        sampleContext: ObserverMeasurementSampleContext,
        recordOperation: String,
        terminalStatus: String,
        nativeReport: String,
        selectedExpectedStatus: String,
        requiredPhases: Set<String>,
        extraHarness: JSONObject = JSONObject(),
        nativeOutcome: JSONObject = JSONObject(),
    ) {
        sampleTask?.cancel(false)
        sampleTask = null
        sampler.stopPeriodicSampling()
        sampler.capture("terminal")
        phaseMonitor.schedule({
            sampler.capture("recovery")
            val reportValues = parseReport(nativeReport)
            val invalidationReasons = mutableListOf<String>()
            if (!sampleContext.fixtureVerified) invalidationReasons += "fixture_manifest_not_verified"
            if (selectedExpectedStatus.isNotEmpty() && terminalStatus != selectedExpectedStatus) {
                invalidationReasons += "unexpected_terminal_status"
            }
            if (terminalStatus == STATUS_MEASUREMENT_INCOMPLETE) {
                invalidationReasons += "native_operation_incomplete"
            }
            if (terminalStatus == STATUS_RUNTIME_TEARDOWN_INCOMPLETE) {
                invalidationReasons += "runtime_shutdown_or_resource_drain_incomplete"
            }
            if (nativeOutcome.optString("kind") in setOf("native_bridge_error", "invalid_response")) {
                invalidationReasons += "invalid_native_response"
            }
            if (recordOperation == OP_EXECUTOR_CONTENTION &&
                terminalStatus == STATUS_EXECUTOR_CONTENTION_INCOMPLETE
            ) {
                invalidationReasons += "executor_contention_not_confirmed"
            }
            if (recordOperation == OP_RUNTIME_TEARDOWN &&
                extraHarness.optLong("runtimeTeardownDurationNs", -1L) < 0L
            ) {
                invalidationReasons += "runtime_teardown_duration_missing"
            }
            if (recordOperation != OP_CONTROL && recordOperation != OP_RUNTIME_TEARDOWN) {
                listOf(
                    "requestSerializationNs",
                    "requestBodyBytes",
                    "requestFrameBytes",
                    "responseResultJsonSerializationNs",
                    "responseEnvelopeAndFrameSerializationNs",
                    "responseSerializationNs",
                    "responseBodyBytes",
                    "responseFrameBytes",
                ).filter { reportValues[it]?.toLongOrNull() == null }
                    .forEach { invalidationReasons += "serialization_measurement_missing:$it" }
                val requestBodyBytes = reportValues["requestBodyBytes"]?.toLongOrNull()
                val requestFrameBytes = reportValues["requestFrameBytes"]?.toLongOrNull()
                if (requestBodyBytes != null &&
                    requestFrameBytes != requestBodyBytes + OBSERVER_FRAME_HEADER_BYTES
                ) {
                    invalidationReasons += "request_frame_length_mismatch"
                }
                val responseBodyBytes = reportValues["responseBodyBytes"]?.toLongOrNull()
                val responseFrameBytes = reportValues["responseFrameBytes"]?.toLongOrNull()
                if (responseBodyBytes != null &&
                    responseFrameBytes != responseBodyBytes + OBSERVER_FRAME_HEADER_BYTES
                ) {
                    invalidationReasons += "response_frame_length_mismatch"
                }
            }
            val pssAssessment = assessObserverMeasurementPssCheckpoints(
                requiredPhases = requiredPhases,
                observedCheckpointNames = sampler.checkpointNames(),
            )
            pssAssessment.missingMandatoryCheckpoints.forEach { checkpoint ->
                invalidationReasons += "required_pss_checkpoint_missing:$checkpoint"
            }
            val phaseMemoryObservations = JSONArray().apply {
                pssAssessment.phaseObservations.forEach { observation ->
                    put(
                        JSONObject()
                            .put("phase", observation.phase)
                            .put("available", observation.available)
                            .put("unavailableReason", observation.unavailableReason ?: JSONObject.NULL)
                            .put(
                                "checkpoint",
                                sampler.checkpoint("phase:${observation.phase}") ?: JSONObject.NULL,
                            ),
                    )
                }
            }
            if (terminalStatus == STATUS_CANCELLED_REUSED) {
                listOf(
                    "queryDurationNs",
                    "queryDurationExcludingPhaseGateNs",
                    "phaseGateWaitNs",
                    "cancelInitiatedNs",
                    "operationTerminatedNs",
                    "snapshotReleasedNs",
                    "interruptRetiredNs",
                )
                    .filter { reportValues[it]?.toLongOrNull() == null }
                    .forEach { invalidationReasons += "cancellation_milestone_missing:$it" }
                if (reportValues["cancellationComplete"] != "true") {
                    invalidationReasons += "cancellation_completion_not_confirmed"
                }
                if (reportValues["ordinaryExecutorReuse"] != "true") {
                    invalidationReasons += "ordinary_executor_reuse_not_confirmed"
                }
                listOf("cancelRequestSerializationNs", "cancelRequestBodyBytes", "cancelRequestFrameBytes")
                    .filter { reportValues[it]?.toLongOrNull() == null }
                    .forEach { invalidationReasons += "cancel_request_measurement_missing:$it" }
                val cancelBodyBytes = reportValues["cancelRequestBodyBytes"]?.toLongOrNull()
                val cancelFrameBytes = reportValues["cancelRequestFrameBytes"]?.toLongOrNull()
                if (cancelBodyBytes != null &&
                    cancelFrameBytes != cancelBodyBytes + OBSERVER_FRAME_HEADER_BYTES
                ) {
                    invalidationReasons += "cancel_request_frame_length_mismatch"
                }
            }
            val artificialGateDelayNs = reportValues["phaseGateWaitNs"]?.toLongOrNull() ?: 0L
            if (recordOperation == OP_RUNTIME_TEARDOWN) {
                extraHarness.put("processFileDescriptorCountRecovery", processFileDescriptorCount())
                extraHarness.put(
                    "runtimeReadyAtRecovery",
                    ObserverMeasurementNative.nativeRuntimeReady(),
                )
            }
            val record = JSONObject()
                .put("schemaVersion", 1)
                .put("runId", sampleContext.runId)
                .put("processInstanceId", PROCESS_INSTANCE_ID)
                .put("profileId", sampleContext.profileId)
                .put("operation", recordOperation)
                .put("sampleMode", sampleContext.sampleMode)
                .put("fixtureMethodology", FIXTURE_METHODOLOGY)
                .put("cacheState", cacheStateForSampleMode(sampleContext.sampleMode))
                .put("fixtureManifestSha256", sampleFixtureFingerprint ?: JSONObject.NULL)
                .put("sampleIndex", sampleContext.sampleIndex)
                .put("valid", invalidationReasons.isEmpty())
                .put("invalidationReasons", JSONArray(invalidationReasons))
                .put("terminalStatus", terminalStatus)
                .put("checkpoints", sampler.checkpoints())
                .put("phaseMemoryObservations", phaseMemoryObservations)
                .put("nativeReport", nativeReportObject(nativeReport))
                .put("nativeOutcome", nativeOutcome)
                .put("harness", sampler.harness(artificialGateDelayNs, extraHarness))
            mainHandler.post {
                val targetActivity = activeActivity?.takeUnless { it.isFinishing || it.isDestroyed }
                if (targetActivity != null) {
                    targetActivity.sampleReport.contentDescription = "$SAMPLE_REPORT_PREFIX$record"
                    if (targetActivity.matchesSampleContext(sampleContext)) {
                        targetActivity.status.text = terminalStatus
                        targetActivity.runButton.isEnabled = true
                    }
                }
                if (sampleCollector === sampler) sampleCollector = null
                if (targetActivity != null && targetActivity !== this &&
                    targetActivity.sampleCollector === sampler
                ) {
                    targetActivity.sampleCollector = null
                }
                val completion = SAMPLE_HANDOFF.complete(sampleContext, record.toString())
                completion.deferredUpdate?.let { deferred ->
                    val destination = activeActivity?.takeUnless { it.isFinishing || it.isDestroyed }
                    if (destination == null) {
                        pendingActivityIntent = deferred
                    } else {
                        destination.activateIntent(deferred)
                    }
                }
                if (shutdownPhaseMonitorAfterSample) phaseMonitor.shutdown()
            }
        }, RECOVERY_DELAY_MS, TimeUnit.MILLISECONDS)
    }

    private fun currentSampleContext(selectedOperation: String) =
        ObserverMeasurementSampleContext(
            runId = runId,
            profileId = workloadProfile.id,
            operation = selectedOperation,
            sampleMode = sampleMode,
            sampleIndex = sampleIndex,
            fixtureVerified = fixtureVerified,
        )

    private fun beginSample(sampleContext: ObserverMeasurementSampleContext) {
        SAMPLE_HANDOFF.begin(sampleContext)
        sampleFixtureFingerprint = fixtureManifestFingerprint
        sampleReport.contentDescription = null
    }

    private fun matchesSampleContext(context: ObserverMeasurementSampleContext): Boolean =
        runId == context.runId &&
            workloadProfile.id == context.profileId &&
            operation == context.operation &&
            sampleMode == context.sampleMode &&
            sampleIndex == context.sampleIndex

    private fun nativeReportObject(text: String): JSONObject {
        val result = JSONObject()
        parseReport(text).forEach { (key, value) ->
            val jsonValue: Any = when (value) {
                "true" -> true
                "false" -> false
                "none" -> JSONObject.NULL
                else -> value.toLongOrNull() ?: value
            }
            result.put(key, jsonValue)
        }
        return result
    }

    private fun processFileDescriptorCount(): Int = File("/proc/self/fd").list()?.size ?: -1

    private fun phaseName(phase: Int): String = when (phase) {
        PHASE_SQL -> "sql"
        PHASE_ASSEMBLY -> "assembly"
        PHASE_SERIALIZATION -> "serialization"
        PHASE_COMPLETE -> "complete"
        else -> "idle"
    }

    /** Records named PSS checkpoints and a running peak without keeping a growing time series. */
    private class MeasurementPssSampler(
        val periodicPssSamplingEnabled: Boolean = true,
    ) {
        private val lock = Any()
        private val checkpointValues = JSONArray()
        private var baselinePssKb = -1L
        private var recoveryPssKb = -1L
        private var peakPssKb = -1L
        private var peakPhase = ""
        private var peakElapsedRealtimeNs = -1L
        private var pssSampleCount = 0
        private var periodicPssSampleCount = 0
        private var pssSamplingDurationNs = 0L
        private var phasePollingDurationNs = 0L
        private var phasePollingCount = 0
        @Volatile private var periodicSamplingEnabled = periodicPssSamplingEnabled

        /** Captures PSS and updates its checkpoint while holding the Activity lifecycle gate. */
        fun capture(
            phase: String,
            periodic: Boolean = false,
            runIfActiveAtomically: ((() -> Unit) -> Boolean)? = null,
        ): Boolean {
            if (periodic && (!periodicPssSamplingEnabled || !periodicSamplingEnabled)) return false
            var recorded = false
            val captureSample = {
                val startedNs = SystemClock.elapsedRealtimeNanos()
                val pssKb = Debug.getPss()
                val completedNs = SystemClock.elapsedRealtimeNanos()
                val durationNs = completedNs - startedNs
                synchronized(lock) {
                    if (periodic && !periodicSamplingEnabled) return@synchronized
                    pssSampleCount += 1
                    pssSamplingDurationNs += durationNs
                    if (periodic) periodicPssSampleCount += 1
                    if (peakPssKb < pssKb) {
                        peakPssKb = pssKb
                        peakPhase = phase
                        peakElapsedRealtimeNs = completedNs
                    }
                    if (phase == "baseline") baselinePssKb = pssKb
                    if (phase == "recovery") recoveryPssKb = pssKb
                    if (!periodic) {
                        checkpointValues.put(
                            JSONObject()
                                .put("phase", phase)
                                .put("elapsedRealtimeNs", completedNs)
                                .put("pssKb", pssKb)
                                .put("samplingDurationNs", durationNs),
                        )
                    }
                    recorded = true
                }
            }
            val captureAccepted = runIfActiveAtomically?.invoke(captureSample) ?: run {
                captureSample()
                true
            }
            return captureAccepted && recorded
        }

        fun stopPeriodicSampling() {
            synchronized(lock) { periodicSamplingEnabled = false }
        }

        fun recordPhasePoll(durationNs: Long) {
            synchronized(lock) {
                phasePollingCount += 1
                phasePollingDurationNs += durationNs
            }
        }

        fun checkpointNames(): Set<String> = synchronized(lock) {
            (0 until checkpointValues.length()).mapNotNull {
                checkpointValues.optJSONObject(it)?.optString("phase")?.takeIf(String::isNotEmpty)
            }.toSet()
        }

        fun checkpoint(phase: String): JSONObject? = synchronized(lock) {
            (0 until checkpointValues.length())
                .mapNotNull(checkpointValues::optJSONObject)
                .firstOrNull { it.optString("phase") == phase }
                ?.let { JSONObject(it.toString()) }
        }

        fun checkpoints(): JSONArray = synchronized(lock) {
            JSONArray().also { copy ->
                (0 until checkpointValues.length()).forEach { copy.put(checkpointValues.get(it)) }
            }
        }

        fun harness(artificialGateDelayNs: Long, extra: JSONObject): JSONObject = synchronized(lock) {
            val incrementalPssKb: Any = if (baselinePssKb >= 0 && peakPssKb >= 0) {
                peakPssKb - baselinePssKb
            } else {
                JSONObject.NULL
            }
            val result = JSONObject()
                .put("baselinePssKb", baselinePssKb.takeIf { it >= 0L } ?: JSONObject.NULL)
                .put("peakPssKb", peakPssKb.takeIf { it >= 0L } ?: JSONObject.NULL)
                .put("peakPhase", peakPhase)
                .put(
                    "peakElapsedRealtimeNs",
                    peakElapsedRealtimeNs.takeIf { it >= 0L } ?: JSONObject.NULL,
                )
                .put("incrementalPssKb", incrementalPssKb)
                .put("recoveryPssKb", recoveryPssKb.takeIf { it >= 0L } ?: JSONObject.NULL)
                .put("pssSampleCount", pssSampleCount)
                .put("periodicPssSampleCount", periodicPssSampleCount)
                .put("periodicPssSamplingEnabled", periodicPssSamplingEnabled)
                .put("pssSamplingDurationNs", pssSamplingDurationNs)
                .put("phasePollingCount", phasePollingCount)
                .put("phasePollingDurationNs", phasePollingDurationNs)
                .put("artificialGateDelayNs", artificialGateDelayNs)
            extra.keys().forEach { key -> result.put(key, extra.get(key)) }
            result
        }
    }

    private fun recordReportCounters(text: String) {
        val values = parseReport(text)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            values.forEach { (name, value) ->
                val counterValue = value.toLongOrNull() ?: when (value) {
                    "none" -> -1L
                    "true" -> 1L
                    "false" -> 0L
                    else -> null
                }
                counterValue?.let { Trace.setCounter("ObserverV1.$name", it) }
            }
        }
    }

    private fun parseReport(text: String): Map<String, String> = text.lineSequence()
        .filter { it.isNotEmpty() }
        .mapNotNull { line ->
            val separator = line.indexOf('=')
            if (separator <= 0) null else line.substring(0, separator) to line.substring(separator + 1)
        }
        .toMap()

    private fun requestCancellation(traceSection: String): Boolean {
        Trace.beginSection(traceSection)
        val (cookie, startedTrace) = synchronized(cancellationTraceLock) {
            val existing = cancellationTraceCookie
            if (existing != null) {
                existing to false
            } else {
                val created = nextCancellationTraceCookie++
                cancellationTraceCookie = created
                Trace.beginAsyncSection(TRACE_CANCELLATION_TO_COMPLETION, created)
                created to true
            }
        }
        val cancelled = ObserverMeasurementNative.nativeCancelActive()
        if (!cancelled && startedTrace) {
            val shouldEnd = synchronized(cancellationTraceLock) {
                if (cancellationTraceCookie == cookie) {
                    cancellationTraceCookie = null
                    true
                } else {
                    false
                }
            }
            if (shouldEnd) Trace.endAsyncSection(TRACE_CANCELLATION_TO_COMPLETION, cookie)
        }
        Trace.endSection()
        return cancelled
    }

    private fun finishCancellationTrace() {
        val cookie = synchronized(cancellationTraceLock) {
            cancellationTraceCookie.also { cancellationTraceCookie = null }
        }
        cookie?.let {
            Trace.endAsyncSection(TRACE_CANCELLATION_TO_COMPLETION, it)
        }
    }

    /** IDs echoed through one ObserverV1 request and its response envelope. */
    private data class MeasurementRequestIdentity(
        val requestId: String,
        val connectionId: String,
        val attemptId: String,
    )

    private fun newRequestIdentity(): MeasurementRequestIdentity {
        val ids = LinkedHashSet<String>()
        while (ids.size < 3) ids.add(UUID.randomUUID().toString().replace("-", ""))
        return MeasurementRequestIdentity(
            requestId = ids.elementAt(0),
            connectionId = ids.elementAt(1),
            attemptId = ids.elementAt(2),
        )
    }

    companion object {
        private val SAMPLE_HANDOFF = ObserverMeasurementSampleHandoff<android.content.Intent>()
        @Volatile private var activeActivity: ObserverMeasurementActivity? = null
        private var pendingActivityIntent: android.content.Intent? = null

        const val EXTRA_OPERATION = "observer.operation"
        const val EXTRA_VALIDATE_EXISTING = "observer.validateExistingFixture"
        const val EXTRA_CANCEL_PHASE = "observer.cancelPhase"
        const val EXTRA_CANCEL_ON_LIFECYCLE = "observer.cancelOnLifecycle"
        const val EXTRA_SAMPLE_MODE = "observer.sampleMode"
        const val EXTRA_SAMPLE_INDEX = "observer.sampleIndex"
        const val EXTRA_RUN_ID = "observer.runId"
        const val EXTRA_EXPECTED_STATUS = "observer.expectedStatus"
        const val EXTRA_PERIODIC_PSS_SAMPLING_ENABLED =
            "observer.periodicPssSamplingEnabled"
        const val STATUS_FIXTURE_READY = ObserverFixtureReadiness.FIXTURE_READY_LABEL
        const val STATUS_FIXTURE_READY_AFTER_CANCELLATION =
            ObserverFixtureReadiness.FIXTURE_READY_AFTER_CANCELLATION_LABEL
        const val STATUS_FIXTURE_FAILURE = "Fixture setup failed"
        const val STATUS_WAITING_FOR_NATIVE = "Starting measurement"
        const val STATUS_STORAGE_ACCESS_CHECKING = "Checking storage access"
        const val STATUS_STORAGE_ACCESS_VERIFIED = "Storage access verified"
        const val STATUS_STORAGE_ACCESS_MISSING = "Storage access missing"
        const val STATUS_CANCEL_REQUESTED = "Cancel requested"
        const val STATUS_CANCELLED = "Cancelled"
        const val STATUS_CANCELLED_REUSED = ObserverFixtureReadiness.CANCELLED_AND_REUSED_STATUS
        const val STATUS_PHASE_PAUSED = "Paused at cancellation phase"
        const val STATUS_TYPED_FAILURE_COMPLETE = "Typed failure complete"
        const val STATUS_COMPLETE = "Complete"
        const val STATUS_EXECUTOR_CONTENTION_COMPLETE = "Executor contention complete"
        const val STATUS_EXECUTOR_CONTENTION_INCOMPLETE = "Executor contention not confirmed"
        const val STATUS_MEASUREMENT_INCOMPLETE = "Measurement incomplete; native work remains quarantined"
        const val STATUS_INVALID_PROFILE = "Invalid measurement profile"
        const val STATUS_CONTROL_COMPLETE = "Instrumentation control complete"
        const val STATUS_RUNTIME_TEARDOWN_COMPLETE = "Runtime teardown complete"
        const val STATUS_RUNTIME_TEARDOWN_INCOMPLETE = "Runtime teardown incomplete"
        private const val FIXTURE_MANIFEST_PREFIX = "observer-fixture-manifest-sha256:"
        private const val FIXTURE_METHODOLOGY = "retained-verified-fixture-v1"
        private val FIXTURE_FINGERPRINT = Regex("[0-9a-f]{64}")
        private val CANCELLATION_MILESTONE_FIELDS = listOf(
            "cancelInitiatedNs",
            "operationTerminatedNs",
            "snapshotReleasedNs",
            "interruptRetiredNs",
        )
        const val TRACE_CANCEL = "ObserverV1.Cancel"
        const val TRACE_LIFECYCLE_CANCEL = "ObserverV1.LifecycleCancelRequest"
        const val TRACE_CANCELLATION_TO_COMPLETION = "ObserverV1.CancellationToCompletion"

        internal fun observerTraceSectionName(operation: String): String =
            "ObserverV1.$operation"

        internal fun isMeasurableOperation(operation: String): Boolean =
            operation in MEASURABLE_OPERATIONS

        /** Selects the fixture prompt that reflects the previous operation result. */
    internal fun fixtureReadyStatus(lastOperationStatus: String?): String =
        ObserverFixtureReadiness.labelFor(lastOperationStatus)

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
        private const val OP_RETAINED_HISTORY_SNAPSHOT_CANCEL = "RetainedHistorySnapshotCancellation"
        private const val OP_RESOURCE_ADMISSION_BOUNDARIES = "ResourceAdmissionBoundaries"
        private const val OP_ORDINARY_READ_BASELINE = "OrdinaryReadBaseline"
        private const val OP_ORDINARY_READ_OVERLAP = "OrdinaryReadMembershipOverlap"
        private const val OP_ORDINARY_WRITE_BASELINE = "OrdinaryWriteBaseline"
        private const val OP_ORDINARY_WRITE_OVERLAP = "OrdinaryWriteMembershipOverlap"
        private val ORDINARY_MEASUREMENT_OPERATIONS = setOf(
            OP_ORDINARY_READ_BASELINE,
            OP_ORDINARY_READ_OVERLAP,
            OP_ORDINARY_WRITE_BASELINE,
            OP_ORDINARY_WRITE_OVERLAP,
        )
        private const val MISSING_JOB_RUN_ID = "75000000000000000000000000000001"
        private const val RUNTIME_POLL_INTERVAL_MS = 50L
        private const val FIXTURE_PROGRESS_INTERVAL_MS = 30_000L
        private const val PHASE_POLL_INTERVAL_MS = 10L
        private const val PERIODIC_PSS_INTERVAL_NS = 100_000_000L
        private const val RECOVERY_DELAY_MS = 1_000L
        private const val CONTROL_WINDOW_MS = 1_000L
        private const val MAX_SAMPLE_INDEX = 60
        private const val FIXTURE_VERSION = 4
        private const val MAX_PRIOR_LOOKUP_COUNT = 256

        private fun cacheStateForSampleMode(sampleMode: String): String = when (sampleMode) {
            "warm" -> "warm-process-os-cache-uncontrolled"
            else -> "process-cold-os-cache-uncontrolled"
        }
        internal const val PHASE_SQL = 1
        internal const val PHASE_ASSEMBLY = 2
        internal const val PHASE_SERIALIZATION = 3
        private const val PHASE_COMPLETE = 4
        private const val PHASE_NONE = 0

        /** Returns checkpoints this operation can emit on the shared query path. */
        internal fun requiredObserverMeasurementPhases(
            operation: String,
            cancellationPhase: Int?,
        ): Set<String> {
            when (cancellationPhase) {
                PHASE_SQL -> return setOf("sql")
                PHASE_ASSEMBLY -> return setOf("sql", "assembly")
                PHASE_SERIALIZATION -> return setOf("sql", "assembly", "serialization")
            }
            if (operation == OP_RETAINED_HISTORY_DEADLINE_PROBE) {
                return setOf("sql")
            }
            if (operation in ORDINARY_MEASUREMENT_OPERATIONS ||
                operation == OP_RESOURCE_ADMISSION_BOUNDARIES ||
                operation == OP_RETAINED_HISTORY_WAL_PROBE ||
                operation == OP_RETAINED_HISTORY_SNAPSHOT_CANCEL
            ) {
                return setOf("sql", "assembly", "serialization")
            }
            return when (operation) {
                OP_READINESS -> setOf("serialization")
                OP_GET_JOB -> setOf("sql", "serialization")
                // Missing jobs stop after SQL; response serialization is recorded separately.
                OP_GET_JOB_MISSING -> setOf("sql")
                OP_RETAINED_HISTORY -> setOf("sql", "assembly", "serialization")
                else -> setOf("sql", "assembly", "serialization")
            }
        }

        private const val SAMPLE_REPORT_PREFIX = "observer-sample-json:"
        private const val TAG = "ArgusObserverMeasure"
        private const val OBSERVER_FRAME_HEADER_BYTES = 4L
        private val RUN_ID_PATTERN = Regex("[A-Za-z0-9._-]{1,64}")
        private val PROCESS_INSTANCE_ID = UUID.randomUUID().toString().replace("-", "")
        private val EXPECTED_MANIFEST_FIELDS = setOf(
            "manifest.profileId",
            "manifest.fixtureVersion",
            "manifest.relationshipsValid",
            "manifest.activeGameCount",
            "manifest.membershipCount",
            "manifest.identityCount",
            "manifest.identitiesPerGame",
            "manifest.gameTitleLength",
            "manifest.sourceLocationLength",
            "manifest.membershipIdentityBindingCount",
            "manifest.deterministicMembershipIdentityCount",
            "manifest.libraryRootCount",
            "manifest.retainedJobCount",
            "manifest.scanRunCount",
            "manifest.requestedTargetCount",
            "manifest.admittedTargetCount",
            "manifest.excludedTargetCount",
            "manifest.retryLinkCount",
            "manifest.priorLookupCount",
            "manifest.priorActiveCount",
            "manifest.priorRedirectCount",
            "manifest.priorAbsentCount",
        )
        private val EXPECTED_FIXTURE_OUTPUT_FIELDS = EXPECTED_MANIFEST_FIELDS +
            setOf("jobRunId", "priorGameIds")
        private val MEASURABLE_OPERATIONS = setOf(
            OP_READINESS,
            OP_GET_JOB,
            OP_GET_JOB_MISSING,
            OP_RETAINED_HISTORY,
            OP_ALL_ACTIVE_MEMBERSHIP,
            OP_EXECUTOR_CONTENTION,
            OP_CONTROL,
            OP_RUNTIME_TEARDOWN,
            OP_ORDINARY_READ_BASELINE,
            OP_ORDINARY_READ_OVERLAP,
            OP_ORDINARY_WRITE_BASELINE,
            OP_ORDINARY_WRITE_OVERLAP,
            OP_RETAINED_HISTORY_WAL_PROBE,
            OP_RETAINED_HISTORY_DEADLINE_PROBE,
            OP_RETAINED_HISTORY_SNAPSHOT_CANCEL,
            OP_RESOURCE_ADMISSION_BOUNDARIES,
        )
        private val GAME_ID_PATTERN = Regex("[0-9a-f]{32}")
    }
}
