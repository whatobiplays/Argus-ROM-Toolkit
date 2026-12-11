package com.argusromtoolkit.argus

import java.util.concurrent.ExecutorService
import java.util.concurrent.ThreadFactory
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/** Retires an endpoint on one worker. Keeps the original deadline for later completion checks. */
internal class ObserverV1EndpointRetirement(
    private val cancelActive: () -> Unit,
    private val shutdownListener: () -> Unit,
    private val closeListener: () -> Unit,
    private val shutdownClients: () -> Unit,
    private val closeClients: () -> Unit,
    private val executors: List<ExecutorService>,
    private val acceptThread: () -> Thread?,
    private val clientsEmpty: () -> Boolean,
    private val cleanupThreadFactory: ThreadFactory = ThreadFactory { action ->
        Thread(action, "observer-v1-retirement").apply { isDaemon = true }
    },
    private val budgetNanos: Long = RETIREMENT_BUDGET_NANOS,
    private val nanoTime: () -> Long = System::nanoTime,
) {
    private val lock = Any()
    private val cleanupFailed = AtomicBoolean(false)
    @Volatile
    private var timeoutRecorded = false
    private var retirementStarted = false
    private var retirementDeadlineNanos = 0L
    private var cleanupWorker: Thread? = null
    private var workerStartFailed = false

    val retirementTimedOut: Boolean
        get() = timeoutRecorded

    fun retire(markRetired: () -> Unit): Boolean {
        val worker = synchronized(lock) {
            if (!retirementStarted) {
                startRetirement(markRetired)
            }
            cleanupWorker
        } ?: return false

        if (workerStartFailed) return false

        val deadline = synchronized(lock) { retirementDeadlineNanos }
        val previouslyTimedOut = timeoutRecorded
        if (!awaitThread(worker, deadline)) return recordTimeoutIfExpired(deadline)
        if (cleanupFailed.get()) return false

        val listenerStopped = awaitThread(acceptThread(), deadline)
        val executorsStopped = executors.all { executor ->
            val remaining = deadline - nanoTime()
            if (remaining <= 0L) {
                executor.isTerminated
            } else {
                try {
                    executor.awaitTermination(remaining, TimeUnit.NANOSECONDS)
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    false
                }
            }
        }
        val noClientsRemain = try {
            clientsEmpty()
        } catch (_: Exception) {
            false
        }
        if (!listenerStopped || !executorsStopped || !noClientsRemain) {
            return recordTimeoutIfExpired(deadline)
        }

        if (!previouslyTimedOut && nanoTime() - deadline > 0L) {
            timeoutRecorded = true
            return false
        }
        return true
    }

    private fun startRetirement(markRetired: () -> Unit) {
        retirementStarted = true
        retirementDeadlineNanos = nanoTime() + budgetNanos
        try {
            markRetired()
        } catch (_: Exception) {
            cleanupFailed.set(true)
        }

        val worker = try {
            cleanupThreadFactory.newThread(::runCleanup)
        } catch (_: Exception) {
            null
        }
        if (worker == null) {
            workerStartFailed = true
            return
        }
        cleanupWorker = worker
        try {
            worker.start()
        } catch (_: Exception) {
            workerStartFailed = true
        }
    }

    private fun runCleanup() {
        try {
            runCleanupStep(cancelActive, ignoreLinkageError = true)
            runCleanupStep(shutdownListener)
            runCleanupStep(closeListener)
            runCleanupStep(shutdownClients)
            runCleanupStep(closeClients)
            executors.forEach { executor -> runCleanupStep(action = { executor.shutdownNow() }) }
        } catch (failure: Throwable) {
            cleanupFailed.set(true)
            throw failure
        }
    }

    private inline fun runCleanupStep(
        action: () -> Unit,
        ignoreLinkageError: Boolean = false,
    ) {
        try {
            action()
        } catch (_: Exception) {
            cleanupFailed.set(true)
        } catch (_: LinkageError) {
            if (!ignoreLinkageError) cleanupFailed.set(true)
        }
    }

    private fun awaitThread(thread: Thread?, deadline: Long): Boolean {
        if (thread == null) return true
        if (thread === Thread.currentThread()) return false
        val remaining = deadline - nanoTime()
        if (thread.isAlive && remaining > 0L) {
            val millis = TimeUnit.NANOSECONDS.toMillis(remaining)
            val nanos = (remaining - TimeUnit.MILLISECONDS.toNanos(millis)).toInt()
            try {
                thread.join(millis, nanos)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                return false
            }
        }
        return !thread.isAlive
    }

    private fun recordTimeoutIfExpired(deadline: Long): Boolean {
        if (deadline - nanoTime() <= 0L) timeoutRecorded = true
        return false
    }

    internal companion object {
        const val RETIREMENT_BUDGET_NANOS = 250_000_000L
    }
}

/** Binds cleanup callbacks to one runtime instance and its endpoint resources. */
internal fun createObserverV1EndpointRetirement(
    runtimeInstanceId: String,
    cancelActive: (String) -> Unit,
    shutdownListener: () -> Unit,
    closeListener: () -> Unit,
    shutdownClients: () -> Unit,
    closeClients: () -> Unit,
    executors: List<ExecutorService>,
    acceptThread: () -> Thread?,
    clientsEmpty: () -> Boolean,
    cleanupThreadFactory: ThreadFactory,
    budgetNanos: Long = ObserverV1EndpointRetirement.RETIREMENT_BUDGET_NANOS,
    nanoTime: () -> Long = System::nanoTime,
): ObserverV1EndpointRetirement = ObserverV1EndpointRetirement(
    cancelActive = { cancelActive(runtimeInstanceId) },
    shutdownListener = shutdownListener,
    closeListener = closeListener,
    shutdownClients = shutdownClients,
    closeClients = closeClients,
    executors = executors,
    acceptThread = acceptThread,
    clientsEmpty = clientsEmpty,
    cleanupThreadFactory = cleanupThreadFactory,
    budgetNanos = budgetNanos,
    nanoTime = nanoTime,
)
