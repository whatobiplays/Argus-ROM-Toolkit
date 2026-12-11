package com.argusromtoolkit.argus

/** Holds the parsed UID and package modes for the measurement storage AppOp. */
internal data class ObserverMeasurementAppOpsResult(
    val allowed: Boolean,
    val uidMode: String?,
    val packageMode: String?,
    val failureReason: String?,
    val noOperations: Boolean = false,
)

/** Stores the package mode and UID override observed before a measurement run. */
internal data class ObserverMeasurementAppOpsSnapshot(
    val uidMode: String?,
    val packageMode: String?,
) {
    fun packageModeForRestore(): String = packageMode ?: "default"

    fun hasSameModesAs(other: ObserverMeasurementAppOpsSnapshot): Boolean =
        uidMode == other.uidMode &&
            (packageMode ?: "default") == (other.packageMode ?: "default")
}

/** Parses Android AppOps output while keeping UID overrides ahead of package modes. */
internal fun parseObserverMeasurementAppOps(
    output: String,
): ObserverMeasurementAppOpsResult {
    if (output.length > MAX_APP_OPS_OUTPUT_CHARS) {
        return ObserverMeasurementAppOpsResult(
            allowed = false,
            uidMode = null,
            packageMode = null,
            failureReason = "output_too_large",
        )
    }

    var uidMode: String? = null
    var packageMode: String? = null
    var uidModeSeen = false
    var packageModeSeen = false
    var noOperationsSeen = false
    for (rawLine in output.lineSequence()) {
        val line = rawLine.trim()
        if (line.isEmpty() || DEFAULT_MODE_LINE.matches(line)) {
            continue
        }
        if (line.equals("No operations.", ignoreCase = true)) {
            if (noOperationsSeen || uidModeSeen || packageModeSeen) {
                return malformedAppOpsResult(uidMode, packageMode)
            }
            noOperationsSeen = true
            continue
        }
        if (noOperationsSeen) return malformedAppOpsResult(uidMode, packageMode)

        val match = when {
            line.startsWith("Uid mode:", ignoreCase = true) -> {
                if (uidModeSeen) return malformedAppOpsResult(uidMode, packageMode)
                uidModeSeen = true
                UID_MODE_LINE.matchEntire(line)?.also {
                    uidMode = it.groupValues[1].lowercase()
                } ?: return malformedAppOpsResult(uidMode, packageMode)
            }
            line.startsWith("MANAGE_EXTERNAL_STORAGE:", ignoreCase = true) -> {
                if (packageModeSeen) return malformedAppOpsResult(uidMode, packageMode)
                packageModeSeen = true
                PACKAGE_MODE_LINE.matchEntire(line)?.also {
                    packageMode = it.groupValues[1].lowercase()
                } ?: return malformedAppOpsResult(uidMode, packageMode)
            }
            else -> return malformedAppOpsResult(uidMode, packageMode)
        }

        if (match.groupValues[1].lowercase() !in APP_OPS_MODES) {
            return malformedAppOpsResult(uidMode, packageMode)
        }
    }

    if (!uidModeSeen && !packageModeSeen) {
        return ObserverMeasurementAppOpsResult(
            allowed = false,
            uidMode = null,
            packageMode = null,
            failureReason = "missing_operation",
            noOperations = noOperationsSeen,
        )
    }

    val allowed = when (uidMode) {
        "allow" -> true
        null, "default" -> packageMode == "allow"
        else -> false
    }
    return ObserverMeasurementAppOpsResult(
        allowed = allowed,
        uidMode = uidMode,
        packageMode = packageMode,
        failureReason = if (allowed) null else "mode_not_allowed",
    )
}

/** Parses a valid AppOps snapshot, including an unset operation. */
internal fun parseObserverMeasurementAppOpsSnapshot(
    output: String,
): ObserverMeasurementAppOpsSnapshot {
    val parsed = parseObserverMeasurementAppOps(output)
    val validState = when (parsed.failureReason) {
        null, "mode_not_allowed" -> true
        "missing_operation" -> parsed.noOperations
        else -> false
    }
    require(validState) { "AppOps output does not contain a valid operation state" }
    return ObserverMeasurementAppOpsSnapshot(
        uidMode = parsed.uidMode,
        packageMode = parsed.packageMode,
    )
}

/** Restores a captured AppOp mode after a measurement block returns or throws. */
internal inline fun <T> withObserverMeasurementAppOpsRestored(
    snapshot: ObserverMeasurementAppOpsSnapshot,
    restore: (ObserverMeasurementAppOpsSnapshot) -> Unit,
    block: () -> T,
): T = try {
    block()
} finally {
    restore(snapshot)
}

/** Keeps the measurement AppOp available through both post-run checks, then restores its saved state. */
internal inline fun withObserverMeasurementAppOpsVerifiedRun(
    snapshot: ObserverMeasurementAppOpsSnapshot,
    restore: (ObserverMeasurementAppOpsSnapshot) -> Unit,
    runBenchmark: () -> Unit,
    verifyCollectedSamples: () -> Unit,
    verifyFixtureAfterRun: () -> Unit,
) {
    withObserverMeasurementAppOpsRestored(snapshot, restore) {
        runBenchmark()
        verifyCollectedSamples()
        verifyFixtureAfterRun()
    }
}

private fun malformedAppOpsResult(
    uidMode: String?,
    packageMode: String?,
) = ObserverMeasurementAppOpsResult(
    allowed = false,
    uidMode = uidMode,
    packageMode = packageMode,
    failureReason = "malformed_output",
)

private val UID_MODE_LINE = Regex(
    "^Uid mode:\\s*MANAGE_EXTERNAL_STORAGE:\\s*([A-Za-z_]+)(?:\\s*;\\s*[^\\r\\n]+)?$",
    RegexOption.IGNORE_CASE,
)

private val PACKAGE_MODE_LINE = Regex(
    "^MANAGE_EXTERNAL_STORAGE:\\s*([A-Za-z_]+)(?:\\s*;\\s*[^\\r\\n]+)?$",
    RegexOption.IGNORE_CASE,
)

private val DEFAULT_MODE_LINE = Regex(
    "^Default mode:\\s*[A-Za-z_]+$",
    RegexOption.IGNORE_CASE,
)

private val APP_OPS_MODES = setOf(
    "allow",
    "ask",
    "default",
    "deny",
    "errored",
    "foreground",
    "ignore",
)

private const val MAX_APP_OPS_OUTPUT_CHARS = 4_096
