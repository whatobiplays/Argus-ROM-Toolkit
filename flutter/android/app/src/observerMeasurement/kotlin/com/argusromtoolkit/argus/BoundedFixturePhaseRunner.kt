package com.argusromtoolkit.argus

import java.util.concurrent.Callable
import java.util.concurrent.ExecutionException
import java.util.concurrent.ExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

/**
 * Bounds how long the Activity waits for fixture setup work.
 *
 * Timeout interrupts the worker. Native calls may ignore that interrupt, so the measurement runner
 * must stop the isolated app process during cleanup.
 */
internal class BoundedFixturePhaseRunner(private val executor: ExecutorService) {
    /** Runs one fixture phase and interrupts its worker when the deadline expires. */
    fun <T> run(phase: String, timeoutMs: Long, action: () -> T): T {
        require(phase.isNotBlank()) { "Fixture phase name is required" }
        require(timeoutMs > 0) { "Fixture phase timeout must be positive" }

        val future = executor.submit(Callable(action))
        try {
            return future.get(timeoutMs, TimeUnit.MILLISECONDS)
        } catch (error: TimeoutException) {
            future.cancel(true)
            throw FixturePhaseTimeoutException(phase, timeoutMs)
        } catch (error: InterruptedException) {
            future.cancel(true)
            Thread.currentThread().interrupt()
            throw IllegalStateException("Interrupted while waiting for fixture phase '$phase'", error)
        } catch (error: ExecutionException) {
            val cause = error.cause ?: error
            when (cause) {
                is RuntimeException -> throw cause
                is Error -> throw cause
                else -> throw IllegalStateException("Fixture phase '$phase' failed", cause)
            }
        }
    }
}

/** Identifies a fixture action whose Activity wait reached its configured deadline. */
internal class FixturePhaseTimeoutException(
    val phase: String,
    val timeoutMs: Long,
) : RuntimeException("Fixture phase '$phase' exceeded its $timeoutMs ms deadline")
