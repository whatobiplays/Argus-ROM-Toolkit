package com.argusromtoolkit.argus

import java.util.concurrent.AbstractExecutorService
import java.util.concurrent.CompletableFuture
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.ThreadFactory
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ObserverV1EndpointRetirementTest {
    @Test
    fun productionRetirementBudgetRemains250Milliseconds() {
        assertEquals(
            TimeUnit.MILLISECONDS.toNanos(250),
            ObserverV1EndpointRetirement.RETIREMENT_BUDGET_NANOS,
        )
    }

    @Test
    fun blockingCleanupStagesShareOneDeadlineAndOneTrackedWorker() {
        listOf(
            CleanupStage.NativeCancellation,
            CleanupStage.ListenerShutdown,
            CleanupStage.ListenerClose,
            CleanupStage.ClientShutdown,
            CleanupStage.ClientClose,
            CleanupStage.ExecutorShutdown,
        ).forEach(::assertBlockingCleanupStage)
    }

    @Test
    fun concurrentRetirementCallsShareTheSameCleanupOperation() {
        val blocked = CountDownLatch(1)
        val release = CountDownLatch(1)
        val ready = CountDownLatch(2)
        val start = CountDownLatch(1)
        val workerCreations = AtomicInteger()
        val markCount = AtomicInteger()
        val cleanupWorkerStopped = CountDownLatch(1)
        val workerExitGate = CountDownLatch(1)
        val workerReference = AtomicReference<Thread?>()
        val retirement = retirement(
            cancelActive = { _ ->
                blocked.countDown()
                release.await()
            },
            workerCreations = workerCreations,
            workerReference = workerReference,
            cleanupWorkerStopped = cleanupWorkerStopped,
            workerExitGate = workerExitGate,
        )
        val results = listOf(CompletableFuture<Boolean>(), CompletableFuture<Boolean>())

        val callerThreads = results.map { result ->
            Thread({
                ready.countDown()
                start.await()
                result.complete(retirement.retire { markCount.incrementAndGet() })
            }, "observer-v1-retirement-caller-test").apply {
                isDaemon = true
            }
        }

        val cleanupWorker: Thread
        try {
            callerThreads.forEach(Thread::start)
            assertTrue(ready.await(1, TimeUnit.SECONDS))
            start.countDown()
            assertTrue(blocked.await(1, TimeUnit.SECONDS))
            assertFalse(results[0].get(1, TimeUnit.SECONDS))
            assertFalse(results[1].get(1, TimeUnit.SECONDS))
            assertEquals(1, workerCreations.get())
            assertEquals(1, markCount.get())

            release.countDown()
            assertTrue(cleanupWorkerStopped.await(1, TimeUnit.SECONDS))
            cleanupWorker = checkNotNull(workerReference.get()) {
                "cleanup worker was not captured"
            }
            // The completion latch fires before the thread exits; hold it to test that boundary.
            assertTrue("cleanup worker must remain alive behind the exit gate", cleanupWorker.isAlive)
            assertFalse(
                "late retirement must wait for cleanup thread termination",
                retirement.retire { markCount.incrementAndGet() },
            )
            assertEquals(1, workerCreations.get())
            assertEquals(1, markCount.get())
        } finally {
            start.countDown()
            release.countDown()
            workerExitGate.countDown()
            callerThreads.forEach { caller ->
                caller.join(1_000)
                assertFalse("retirement caller did not terminate", caller.isAlive)
            }
        }

        cleanupWorker.join(1_000)
        assertFalse("cleanup worker did not terminate", cleanupWorker.isAlive)
        assertTrue("verified late cleanup must be recognized", retirement.retire {
            markCount.incrementAndGet()
        })
        assertEquals(1, workerCreations.get())
        assertEquals(1, markCount.get())
    }

    @Test
    fun cleanupFailureDoesNotSkipLaterCleanupOrReportSuccess() {
        val events = java.util.Collections.synchronizedList(mutableListOf<String>())
        val cleanupWorkerStopped = CountDownLatch(1)
        val retirement = retirement(
            closeListener = {
                events += "listener_close"
                throw java.io.IOException("listener close failed")
            },
            closeClients = { events += "clients_close" },
            cleanupWorkerStopped = cleanupWorkerStopped,
        )

        assertFalse(retirement.retire {})
        assertTrue(cleanupWorkerStopped.await(1, TimeUnit.SECONDS))
        assertFalse(retirement.retirementTimedOut)
        assertEquals(listOf("listener_close", "clients_close"), events)
    }

    @Test
    fun lifecycleRetainsTimedOutEndpointUntilTheSameCleanupCompletes() {
        val cleanupEntered = CountDownLatch(1)
        val releaseCleanup = CountDownLatch(1)
        val cleanupWorkerStopped = CountDownLatch(1)
        val workerCreations = AtomicInteger()
        val retired = AtomicBoolean(false)
        val cancelledRuntimeIds = java.util.Collections.synchronizedList(mutableListOf<String>())
        val cleanedRuntimeIds = java.util.Collections.synchronizedList(mutableListOf<String>())
        val endpoints = mutableListOf<ObserverV1ManagedEndpoint>()
        val retirements = mutableListOf<ObserverV1EndpointRetirement>()
        val factory = ObserverV1EndpointFactory { endpointGeneration, runtimeId, _, _ ->
            val retirement = retirement(
                runtimeInstanceId = runtimeId,
                cancelActive = { cancelledRuntimeIds += it },
                closeListener = {
                    if (runtimeId == RUNTIME_A) {
                        cleanupEntered.countDown()
                        releaseCleanup.await()
                    }
                },
                closeClients = { cleanedRuntimeIds += runtimeId },
                workerCreations = workerCreations,
                cleanupWorkerStopped =
                    if (runtimeId == RUNTIME_A) cleanupWorkerStopped else CountDownLatch(1),
            )
            retirements += retirement
            object : ObserverV1ManagedEndpoint {
                override val generation = endpointGeneration
                override val runtimeInstanceId = runtimeId

                override fun start() = Unit

                override fun retire(): Boolean = retirement.retire { retired.set(true) }
            }.also(endpoints::add)
        }
        val lifecycle = lifecycle(factory)
        lifecycle.reconcile(1, true, true, RUNTIME_A)
        val oldGeneration = endpoints.single().generation

        val timedOut = lifecycle.reconcile(2, true, true, RUNTIME_B)

        assertTrue(cleanupEntered.await(1, TimeUnit.SECONDS))
        assertTrue(retired.get())
        assertEquals("retirement_failed", timedOut["listenerState"])
        assertEquals(1, endpoints.size)
        assertEquals(listOf(RUNTIME_A), cancelledRuntimeIds)
        assertFalse(lifecycle.accepts(RUNTIME_A))
        assertFalse(lifecycle.accepts(RUNTIME_B))
        assertTrue(retirements.single().retirementTimedOut)

        releaseCleanup.countDown()
        assertTrue(cleanupWorkerStopped.await(1, TimeUnit.SECONDS))
        assertEquals(listOf(RUNTIME_A), cleanedRuntimeIds)
        assertEquals(1, endpoints.size)

        lifecycle.reconcile(3, true, true, RUNTIME_B)

        assertEquals(2, endpoints.size)
        assertTrue(lifecycle.accepts(RUNTIME_B))
        assertTrue(retirements.first().retirementTimedOut)
        lifecycle.onEndpointFailure(oldGeneration)
        assertTrue(lifecycle.accepts(RUNTIME_B))
        assertEquals(1, workerCreations.get())
    }

    @Test
    fun normalRetirementWaitsForTheListenerAndExecutorToStop() {
        val listener = java.net.ServerSocket(0)
        val listenerStopped = CountDownLatch(1)
        val acceptThread = Thread {
            try {
                listener.accept().close()
            } catch (_: java.net.SocketException) {
                // Closing the listener ends the blocking accept.
            } finally {
                listenerStopped.countDown()
            }
        }.apply { start() }
        val clientServer = java.net.ServerSocket(0)
        val client = java.net.Socket("127.0.0.1", clientServer.localPort)
        val ownedClient = clientServer.accept()
        clientServer.close()
        val workers = java.util.concurrent.Executors.newSingleThreadExecutor()
        val controlReaders = java.util.concurrent.Executors.newSingleThreadExecutor()
        val deadlines = java.util.concurrent.Executors.newSingleThreadScheduledExecutor()
        val workerStarted = CountDownLatch(3)
        val releaseWorkers = CountDownLatch(1)
        listOf(workers, controlReaders, deadlines).forEach { executor ->
            executor.execute {
                workerStarted.countDown()
                try {
                    if (executor === workers) ownedClient.getInputStream().read()
                    else releaseWorkers.await()
                } catch (_: Exception) {
                    // Socket close or executor interruption ends owned work.
                }
            }
        }
        assertTrue(workerStarted.await(1, TimeUnit.SECONDS))
        val clientsDrained = AtomicBoolean(false)
        val events = java.util.Collections.synchronizedList(mutableListOf<String>())
        val workerCreations = AtomicInteger()
        val retirement = retirement(
            shutdownListener = { events += "listener_shutdown" },
            closeListener = { events += "listener_close"; listener.close() },
            shutdownClients = {
                events += "clients_shutdown"
                ownedClient.shutdownInput()
                client.shutdownInput()
            },
            closeClients = {
                events += "clients_close"
                ownedClient.close()
                client.close()
                clientsDrained.set(true)
                releaseWorkers.countDown()
            },
            executors = listOf(workers, controlReaders, deadlines),
            acceptThread = { acceptThread },
            clientsEmpty = { clientsDrained.get() && client.isClosed && ownedClient.isClosed },
            workerCreations = workerCreations,
            budgetNanos = TimeUnit.SECONDS.toNanos(1),
        )

        try {
            assertTrue(retirement.retire {})
            assertTrue(listenerStopped.await(1, TimeUnit.SECONDS))
            assertTrue(workers.isTerminated)
            assertTrue(controlReaders.isTerminated)
            assertTrue(deadlines.isTerminated)
            assertTrue(client.isClosed)
            assertTrue(ownedClient.isClosed)
            assertEquals(1, workerCreations.get())
            assertEquals(
                listOf("listener_shutdown", "listener_close", "clients_shutdown", "clients_close"),
                events,
            )
        } finally {
            releaseWorkers.countDown()
            runCatching { ownedClient.close() }
            runCatching { client.close() }
            runCatching { clientServer.close() }
            runCatching { listener.close() }
            listOf(workers, controlReaders, deadlines).forEach { it.shutdownNow() }
        }
    }

    private fun assertBlockingCleanupStage(stage: CleanupStage) {
        val blocked = CountDownLatch(1)
        val release = CountDownLatch(1)
        val clock = ControlledDeadlineClock()
        val cleanupWorkerStopped = CountDownLatch(1)
        val workerReference = AtomicReference<Thread?>()
        val workerCreations = AtomicInteger()
        val markedRetired = AtomicBoolean(false)
        val markCount = AtomicInteger()
        val events = java.util.Collections.synchronizedList(mutableListOf<String>())
        val clientsDrained = AtomicBoolean(stage != CleanupStage.ClientClose)
        val shutdownExecutor = if (stage == CleanupStage.ExecutorShutdown) {
            BlockingShutdownExecutor(blocked, release, events)
        } else {
            null
        }
        val retirement = retirement(
            cancelActive = { _ ->
                cleanupAction("native_cancel", stage, blocked, release, events).invoke()
            },
            shutdownListener = cleanupAction("listener_shutdown", stage, blocked, release, events),
            closeListener = cleanupAction("listener_close", stage, blocked, release, events),
            shutdownClients = cleanupAction("clients_shutdown", stage, blocked, release, events),
            closeClients = {
                cleanupAction("clients_close", stage, blocked, release, events).invoke()
                clientsDrained.set(true)
            },
            executors = listOfNotNull(shutdownExecutor),
            clientsEmpty = clientsDrained::get,
            workerCreations = workerCreations,
            workerReference = workerReference,
            cleanupWorkerStopped = cleanupWorkerStopped,
            nanoTime = clock::read,
        )

        val firstResult = CompletableFuture<Boolean>()
        Thread {
            firstResult.complete(retirement.retire {
                markCount.incrementAndGet()
                markedRetired.set(true)
            })
        }.start()

        try {
            assertTrue("$stage did not start", blocked.await(1, TimeUnit.SECONDS))
            assertTrue("admission must close before $stage", markedRetired.get())
            assertTrue(clock.deadlineRead.await(1, TimeUnit.SECONDS))
            clock.expire()
            assertFalse(
                "$stage must exceed the shared retirement budget",
                firstResult.get(100, TimeUnit.MILLISECONDS),
            )
            assertTrue(retirement.retirementTimedOut)

            val secondResult = CompletableFuture<Boolean>()
            Thread {
                secondResult.complete(retirement.retire {
                    markCount.incrementAndGet()
                })
            }.start()
            assertFalse("a later call must not reset the original deadline", secondResult.get(100, TimeUnit.MILLISECONDS))
            assertEquals(1, workerCreations.get())
            assertEquals(1, markCount.get())

            release.countDown()
            assertTrue("cleanup worker did not finish", cleanupWorkerStopped.await(1, TimeUnit.SECONDS))
            workerReference.get()?.join(1_000)
            assertTrue("verified late cleanup must be recognized", retirement.retire {
                markCount.incrementAndGet()
            })
            assertTrue("the original timeout remains recorded", retirement.retirementTimedOut)
            assertEquals(1, workerCreations.get())
            assertEquals(1, markCount.get())
            val expectedEvents = mutableListOf(
                "native_cancel",
                "listener_shutdown",
                "listener_close",
                "clients_shutdown",
                "clients_close",
            ).apply {
                if (stage == CleanupStage.ExecutorShutdown) add("executor_shutdown")
            }
            assertEquals(expectedEvents, events)
        } finally {
            release.countDown()
            shutdownExecutor?.shutdownNow()
        }
    }

    private fun cleanupAction(
        name: String,
        blockedStage: CleanupStage,
        blocked: CountDownLatch,
        release: CountDownLatch,
        events: MutableList<String>,
    ): () -> Unit = {
        if (name == blockedStage.actionName) {
            blocked.countDown()
            release.await()
        }
        events += name
    }

    private fun retirement(
        runtimeInstanceId: String = RUNTIME_A,
        cancelActive: (String) -> Unit = {},
        shutdownListener: () -> Unit = {},
        closeListener: () -> Unit = {},
        shutdownClients: () -> Unit = {},
        closeClients: () -> Unit = {},
        executors: List<ExecutorService> = emptyList(),
        acceptThread: () -> Thread? = { null },
        clientsEmpty: () -> Boolean = { true },
        workerCreations: AtomicInteger = AtomicInteger(),
        workerReference: AtomicReference<Thread?> = AtomicReference(),
        cleanupWorkerStopped: CountDownLatch = CountDownLatch(1),
        workerExitGate: CountDownLatch = CountDownLatch(0),
        budgetNanos: Long = ObserverV1EndpointRetirement.RETIREMENT_BUDGET_NANOS,
        nanoTime: () -> Long = System::nanoTime,
    ) = createObserverV1EndpointRetirement(
        runtimeInstanceId = runtimeInstanceId,
        cancelActive = cancelActive,
        shutdownListener = shutdownListener,
        closeListener = closeListener,
        shutdownClients = shutdownClients,
        closeClients = closeClients,
        executors = executors,
        acceptThread = acceptThread,
        clientsEmpty = clientsEmpty,
        cleanupThreadFactory = ThreadFactory { action ->
            workerCreations.incrementAndGet()
            Thread({
                try {
                    action.run()
                } finally {
                    cleanupWorkerStopped.countDown()
                    workerExitGate.await()
                }
            }, "observer-v1-retirement-test").apply {
                isDaemon = true
                workerReference.set(this)
            }
        },
        budgetNanos = budgetNanos,
        nanoTime = nanoTime,
    )

    private class ControlledDeadlineClock {
        private val now = AtomicLong(0)
        private val reads = AtomicInteger()
        val deadlineRead = CountDownLatch(1)
        private val allowDeadlineRead = CountDownLatch(1)

        fun read(): Long {
            if (reads.getAndIncrement() == 1) {
                deadlineRead.countDown()
                allowDeadlineRead.await()
            }
            return now.get()
        }

        fun expire() {
            now.set(ObserverV1EndpointRetirement.RETIREMENT_BUDGET_NANOS)
            allowDeadlineRead.countDown()
        }
    }

    private fun lifecycle(factory: ObserverV1EndpointFactory) = ObserverV1EndpointLifecycle(
        policyAvailable = true,
        policySha256 = "a".repeat(64),
        policyReasonCode = null,
        peerUid = 1000,
        factory = factory,
        onFailure = {},
    )

    private enum class CleanupStage(val actionName: String) {
        NativeCancellation("native_cancel"),
        ListenerShutdown("listener_shutdown"),
        ListenerClose("listener_close"),
        ClientShutdown("clients_shutdown"),
        ClientClose("clients_close"),
        ExecutorShutdown("executor_shutdown"),
    }

    private class BlockingShutdownExecutor(
        private val blocked: CountDownLatch,
        private val release: CountDownLatch,
        private val events: MutableList<String>,
    ) : AbstractExecutorService() {
        private val delegate = java.util.concurrent.Executors.newSingleThreadExecutor()

        override fun shutdown() = delegate.shutdown()

        override fun shutdownNow(): MutableList<Runnable> {
            blocked.countDown()
            release.await()
            events += "executor_shutdown"
            return delegate.shutdownNow()
        }

        override fun isShutdown(): Boolean = delegate.isShutdown

        override fun isTerminated(): Boolean = delegate.isTerminated

        override fun awaitTermination(timeout: Long, unit: TimeUnit): Boolean =
            delegate.awaitTermination(timeout, unit)

        override fun execute(command: Runnable) = delegate.execute(command)
    }

    private companion object {
        const val RUNTIME_A = "00000000000000000000000000000001"
        const val RUNTIME_B = "00000000000000000000000000000002"
    }
}
