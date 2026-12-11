package com.argusromtoolkit.argus

/** Holds the bounded exploratory deadlines shared by the runner and measurement Activity. */
class ObserverMeasurementTimeoutPolicy private constructor(
    val runtimeInitializationTimeoutMs: Long,
    val fixturePreparationTimeoutMs: Long,
    val fixtureValidationTimeoutMs: Long,
    val permissionConfirmationTimeoutMs: Long,
    val phaseWaitTimeoutMs: Long,
    val nativeRequestBudgetMs: Long,
    val terminalReportMarginMs: Long,
    val lifecyclePhaseGateTimeoutMs: Long,
) {
    val cleanupGraceMs: Long = NATIVE_CLEANUP_GRACE_MS
    val pssRecoveryMs: Long = PSS_RECOVERY_MS
    val terminalOutcomeTimeoutMs: Long = observerTerminalOutcomeTimeoutMs(
        nativeRequestBudgetMs,
        cleanupGraceMs,
        pssRecoveryMs,
        terminalReportMarginMs,
    )

    companion object {
        const val ARG_RUNTIME_INITIALIZATION_SECONDS = "runtimeInitializationTimeoutSeconds"
        const val ARG_FIXTURE_PREPARATION_SECONDS = "fixturePreparationTimeoutSeconds"
        const val ARG_FIXTURE_VALIDATION_SECONDS = "fixtureValidationTimeoutSeconds"
        const val ARG_PERMISSION_CONFIRMATION_SECONDS = "permissionConfirmationTimeoutSeconds"
        const val ARG_PHASE_WAIT_SECONDS = "phaseWaitTimeoutSeconds"
        const val ARG_NATIVE_REQUEST_BUDGET_SECONDS = "nativeRequestBudgetSeconds"
        const val ARG_TERMINAL_REPORT_MARGIN_SECONDS = "terminalReportMarginSeconds"
        const val ARG_LIFECYCLE_PHASE_GATE_SECONDS = "lifecyclePhaseGateTimeoutSeconds"

        const val EXTRA_RUNTIME_INITIALIZATION_MS = "observer.runtimeInitializationTimeoutMs"
        const val EXTRA_FIXTURE_PREPARATION_MS = "observer.fixturePreparationTimeoutMs"
        const val EXTRA_FIXTURE_VALIDATION_MS = "observer.fixtureValidationTimeoutMs"
        const val EXTRA_PERMISSION_CONFIRMATION_MS = "observer.permissionConfirmationTimeoutMs"
        const val EXTRA_PHASE_WAIT_MS = "observer.phaseWaitTimeoutMs"
        const val EXTRA_NATIVE_REQUEST_BUDGET_MS = "observer.nativeRequestBudgetMs"
        const val EXTRA_TERMINAL_REPORT_MARGIN_MS = "observer.terminalReportMarginMs"
        const val EXTRA_LIFECYCLE_PHASE_GATE_MS = "observer.lifecyclePhaseGateTimeoutMs"

        const val DEFAULT_RUNTIME_INITIALIZATION_SECONDS = 300
        const val DEFAULT_FIXTURE_PREPARATION_SECONDS = 3 * 60 * 60
        const val DEFAULT_FIXTURE_VALIDATION_SECONDS = 15 * 60
        const val DEFAULT_PERMISSION_CONFIRMATION_SECONDS = 120
        const val DEFAULT_PHASE_WAIT_SECONDS = 600
        const val DEFAULT_NATIVE_REQUEST_BUDGET_SECONDS = 30 * 60
        const val DEFAULT_TERMINAL_REPORT_MARGIN_SECONDS = 60
        const val DEFAULT_LIFECYCLE_PHASE_GATE_SECONDS = 30 * 60

        const val MIN_RUNTIME_INITIALIZATION_SECONDS = 10
        const val MAX_RUNTIME_INITIALIZATION_SECONDS = 3_600
        const val MIN_FIXTURE_PREPARATION_SECONDS = 60
        const val MAX_FIXTURE_PREPARATION_SECONDS = 8 * 60 * 60
        const val MIN_FIXTURE_VALIDATION_SECONDS = 10
        const val MAX_FIXTURE_VALIDATION_SECONDS = 2 * 60 * 60
        const val MIN_PERMISSION_CONFIRMATION_SECONDS = 1
        const val MAX_PERMISSION_CONFIRMATION_SECONDS = 15 * 60
        const val MIN_PHASE_WAIT_SECONDS = 10
        const val MAX_PHASE_WAIT_SECONDS = 6 * 60 * 60
        const val MIN_NATIVE_REQUEST_BUDGET_SECONDS = 1
        const val MAX_NATIVE_REQUEST_BUDGET_SECONDS = 30 * 60
        const val MIN_TERMINAL_REPORT_MARGIN_SECONDS = 1
        const val MAX_TERMINAL_REPORT_MARGIN_SECONDS = 10 * 60
        const val MIN_LIFECYCLE_PHASE_GATE_SECONDS = 1
        const val MAX_LIFECYCLE_PHASE_GATE_SECONDS = 2 * 60 * 60

        const val NATIVE_CLEANUP_GRACE_MS = 5_000L
        const val PSS_RECOVERY_MS = 1_000L

        fun fromArguments(argument: (String) -> String?): ObserverMeasurementTimeoutPolicy {
            fun duration(name: String, default: Int, minimum: Int, maximum: Int): Long =
                parseObserverMeasurementTimeoutArgument(
                    name,
                    argument(name),
                    default,
                    minimum,
                    maximum,
                ) * 1_000L

            return ObserverMeasurementTimeoutPolicy(
                runtimeInitializationTimeoutMs = duration(
                    ARG_RUNTIME_INITIALIZATION_SECONDS,
                    DEFAULT_RUNTIME_INITIALIZATION_SECONDS,
                    MIN_RUNTIME_INITIALIZATION_SECONDS,
                    MAX_RUNTIME_INITIALIZATION_SECONDS,
                ),
                fixturePreparationTimeoutMs = duration(
                    ARG_FIXTURE_PREPARATION_SECONDS,
                    DEFAULT_FIXTURE_PREPARATION_SECONDS,
                    MIN_FIXTURE_PREPARATION_SECONDS,
                    MAX_FIXTURE_PREPARATION_SECONDS,
                ),
                fixtureValidationTimeoutMs = duration(
                    ARG_FIXTURE_VALIDATION_SECONDS,
                    DEFAULT_FIXTURE_VALIDATION_SECONDS,
                    MIN_FIXTURE_VALIDATION_SECONDS,
                    MAX_FIXTURE_VALIDATION_SECONDS,
                ),
                permissionConfirmationTimeoutMs = duration(
                    ARG_PERMISSION_CONFIRMATION_SECONDS,
                    DEFAULT_PERMISSION_CONFIRMATION_SECONDS,
                    MIN_PERMISSION_CONFIRMATION_SECONDS,
                    MAX_PERMISSION_CONFIRMATION_SECONDS,
                ),
                phaseWaitTimeoutMs = duration(
                    ARG_PHASE_WAIT_SECONDS,
                    DEFAULT_PHASE_WAIT_SECONDS,
                    MIN_PHASE_WAIT_SECONDS,
                    MAX_PHASE_WAIT_SECONDS,
                ),
                nativeRequestBudgetMs = duration(
                    ARG_NATIVE_REQUEST_BUDGET_SECONDS,
                    DEFAULT_NATIVE_REQUEST_BUDGET_SECONDS,
                    MIN_NATIVE_REQUEST_BUDGET_SECONDS,
                    MAX_NATIVE_REQUEST_BUDGET_SECONDS,
                ),
                terminalReportMarginMs = duration(
                    ARG_TERMINAL_REPORT_MARGIN_SECONDS,
                    DEFAULT_TERMINAL_REPORT_MARGIN_SECONDS,
                    MIN_TERMINAL_REPORT_MARGIN_SECONDS,
                    MAX_TERMINAL_REPORT_MARGIN_SECONDS,
                ),
                lifecyclePhaseGateTimeoutMs = duration(
                    ARG_LIFECYCLE_PHASE_GATE_SECONDS,
                    DEFAULT_LIFECYCLE_PHASE_GATE_SECONDS,
                    MIN_LIFECYCLE_PHASE_GATE_SECONDS,
                    MAX_LIFECYCLE_PHASE_GATE_SECONDS,
                ),
            )
        }

        fun validateTimeoutMs(
            name: String,
            valueMs: Long,
            minimumSeconds: Int,
            maximumSeconds: Int,
        ): Long {
            require(valueMs in minimumSeconds * 1_000L..maximumSeconds * 1_000L) {
                "$name is outside its permitted timeout range"
            }
            return valueMs
        }
    }
}

/** Parses a positive timeout argument and rejects malformed or out-of-range values. */
fun parseObserverMeasurementTimeoutArgument(
    name: String,
    suppliedValue: String?,
    default: Int,
    minimum: Int,
    maximum: Int,
): Int {
    val value = if (suppliedValue == null) {
        default
    } else {
        suppliedValue.toIntOrNull() ?: throw IllegalArgumentException("$name must be an integer")
    }
    require(value in minimum..maximum) { "$name must be between $minimum and $maximum seconds" }
    return value
}
