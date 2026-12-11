package com.argusromtoolkit.argus

/** Parses a bounded sample-count argument for the observer measurement build. */
fun parseObserverMeasurementSampleCountArgument(
    name: String,
    suppliedValue: String?,
    default: Int,
    minimum: Int,
    maximum: Int,
): Int {
    val value = when {
        suppliedValue == null -> default
        else -> suppliedValue.toIntOrNull()
            ?: throw IllegalArgumentException("$name must be an integer")
    }
    require(value in minimum..maximum) { "$name must be in $minimum..$maximum" }
    return value
}

/** Retains the process warmed before the recorded iterations of one Macrobenchmark run. */
internal class ObserverMeasurementWarmupSession {
    private var processInstanceId: String? = null

    /** Runs each distinct operation once and requires all warm-ups to use one target process. */
    fun <T> prepareOnce(operations: List<T>, prepare: (T) -> String): String {
        processInstanceId?.let { return it }
        require(operations.isNotEmpty()) { "At least one warm-up operation is required" }
        var preparedProcessId: String? = null
        operations.distinct().forEach { operation ->
            val operationProcessId = prepare(operation)
            require(operationProcessId.isNotBlank()) {
                "Warm-up process instance ID is missing"
            }
            if (preparedProcessId == null) {
                preparedProcessId = operationProcessId
            } else {
                require(operationProcessId == preparedProcessId) {
                    "Warm-up operations changed the target process instance"
                }
            }
        }
        return checkNotNull(preparedProcessId).also { processInstanceId = it }
    }
}

/** Returns whether a recorded warm sample came from the process prepared before measurement. */
internal fun isObserverMeasurementWarmProcess(
    preparedProcessId: String?,
    observedProcessId: String,
): Boolean = !preparedProcessId.isNullOrBlank() && preparedProcessId == observedProcessId

internal data class ObserverMeasurementPhasePssObservation(
    val phase: String,
    val available: Boolean,
    val unavailableReason: String?,
)

internal data class ObserverMeasurementPssCheckpointAssessment(
    val missingMandatoryCheckpoints: List<String>,
    val phaseObservations: List<ObserverMeasurementPhasePssObservation>,
)

/** Reports missed asynchronous phase samples without invalidating operation timings. */
internal fun assessObserverMeasurementPssCheckpoints(
    requiredPhases: Set<String>,
    observedCheckpointNames: Set<String>,
): ObserverMeasurementPssCheckpointAssessment {
    val mandatoryCheckpoints = listOf("baseline", "terminal", "recovery")
    val phaseObservations = requiredPhases.sorted().map { phase ->
        val available = "phase:$phase" in observedCheckpointNames
        ObserverMeasurementPhasePssObservation(
            phase = phase,
            available = available,
            unavailableReason = if (available) null else "not_observed_by_async_pss_sampler",
        )
    }
    return ObserverMeasurementPssCheckpointAssessment(
        missingMandatoryCheckpoints = mandatoryCheckpoints.filterNot(observedCheckpointNames::contains),
        phaseObservations = phaseObservations,
    )
}
