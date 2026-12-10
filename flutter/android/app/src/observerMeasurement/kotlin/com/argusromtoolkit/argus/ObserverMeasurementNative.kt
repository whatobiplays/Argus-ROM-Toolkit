package com.argusromtoolkit.argus

/** Native measurement calls available only in the observer measurement APK. */
object ObserverMeasurementNative {
    init {
        System.loadLibrary("argus_bridge")
    }

    @JvmStatic external fun nativeRuntimeReady(): Boolean

    /** Uses the application's process-wide shutdown path and returns its cleanup status. */
    @JvmStatic external fun nativeGeneralShutdown(): String

    @JvmStatic external fun nativePrepareFixture(profileId: String): String

    @JvmStatic external fun nativeValidateFixture(profileId: String): String

    @JvmStatic external fun nativeDrainFixtureProgress(): String
    @JvmStatic external fun nativeClearFixtureProgress()

    @JvmStatic external fun nativeRun(
        operation: String,
        jobRunId: String,
        priorGameIds: Array<String>,
        requestId: String,
        connectionId: String,
        attemptId: String,
        remainingBudgetMs: Int,
        cancelPhase: Int,
    ): String

    /** Reserves the next measurement run before its worker task is queued. */
    @JvmStatic external fun nativeQueueRun(): Boolean

    @JvmStatic external fun nativeCancelActive(): Boolean

    @JvmStatic external fun nativeRunActive(): Boolean

    @JvmStatic external fun nativeActivePhase(): Int

    @JvmStatic external fun nativePhaseGateWaiting(): Boolean

    @JvmStatic external fun nativeLastReport(): String
}
