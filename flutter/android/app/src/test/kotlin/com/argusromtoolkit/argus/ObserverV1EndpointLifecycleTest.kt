package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CompletableFuture
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class ObserverV1EndpointLifecycleTest {
    @Test
    fun readyRuntimeReplacementRetiresOldEndpointBeforeStartingNewOne() {
        val factory = RecordingFactory()
        val lifecycle = lifecycle(factory)

        lifecycle.reconcile(1, true, true, RUNTIME_A)
        val first = factory.endpoints.single()
        assertTrue(lifecycle.accepts(RUNTIME_A))

        lifecycle.reconcile(2, true, true, RUNTIME_B)

        assertTrue(first.retired)
        assertEquals(2, factory.endpoints.size)
        assertEquals(RUNTIME_B, factory.endpoints.last().runtimeInstanceId)
        assertEquals(listOf("start:1", "retire:1", "start:2"), factory.events)
        assertFalse(lifecycle.accepts(RUNTIME_A))
        assertTrue(lifecycle.accepts(RUNTIME_B))
    }

    @Test
    fun incompleteRetirementKeepsOldEndpointAndPreventsReplacement() {
        val factory = RecordingFactory()
        val lifecycle = lifecycle(factory)
        lifecycle.reconcile(1, true, true, RUNTIME_A)
        val first = factory.endpoints.single()
        first.retirementCompletes = false

        val blocked = lifecycle.reconcile(2, true, true, RUNTIME_B)

        assertEquals("retirement_failed", blocked["listenerState"])
        assertEquals(1, factory.endpoints.size)
        assertEquals(listOf("start:1", "retire:1"), factory.events)
        assertFalse(lifecycle.accepts(RUNTIME_A))
        assertFalse(lifecycle.accepts(RUNTIME_B))

        first.retirementCompletes = true
        lifecycle.reconcile(3, true, true, RUNTIME_B)

        assertEquals(2, factory.endpoints.size)
        assertTrue(lifecycle.accepts(RUNTIME_B))
    }

    @Test
    fun invalidRuntimeIdentityNeverStartsAnEndpoint() {
        val factory = RecordingFactory()
        val lifecycle = lifecycle(factory)

        val status = lifecycle.reconcile(1, true, true, "00000000000000000000000000000000")

        assertEquals("runtime_not_ready", status["listenerState"])
        assertTrue(factory.endpoints.isEmpty())
        assertFalse(lifecycle.accepts(RUNTIME_A))
    }

    @Test
    fun endpointFailureRetiresItsGenerationAndDoesNotRestartAutomatically() {
        val factory = RecordingFactory()
        val lifecycle = lifecycle(factory)
        lifecycle.reconcile(1, true, true, RUNTIME_A)
        val endpoint = factory.endpoints.single()

        lifecycle.onEndpointFailure(endpoint.generation)
        val failed = lifecycle.reconcile(2, true, true, RUNTIME_A)

        assertTrue(endpoint.retired)
        assertEquals("failed", failed["listenerState"])
        assertEquals(1, factory.endpoints.size)
        assertFalse(lifecycle.accepts(RUNTIME_A))
    }

    @Test
    fun closeReportsWhetherEndpointRetirementCompleted() {
        val successfulFactory = RecordingFactory()
        val successfulLifecycle = lifecycle(successfulFactory)
        successfulLifecycle.reconcile(1, true, true, RUNTIME_A)

        assertTrue(successfulLifecycle.close())
        assertEquals("stopped", successfulLifecycle.snapshot()["listenerState"])

        val blockedFactory = RecordingFactory()
        val blockedLifecycle = lifecycle(blockedFactory)
        blockedLifecycle.reconcile(1, true, true, RUNTIME_A)
        blockedFactory.endpoints.single().retirementCompletes = false

        assertFalse(blockedLifecycle.close())
        assertEquals("retirement_failed", blockedLifecycle.snapshot()["listenerState"])
        assertFalse(blockedLifecycle.accepts(RUNTIME_A))
    }

    @Test
    fun endpointRetirementWaitsForCompletionAndReturnsItsResult() {
        val executor = Executors.newSingleThreadExecutor()
        val started = CountDownLatch(1)
        val release = CountDownLatch(1)
        val result = CompletableFuture<Boolean>()
        val caller = Thread {
            result.complete(
                awaitObserverEndpointRetirement(executor, 1_000) {
                    started.countDown()
                    release.await()
                    false
                },
            )
        }

        caller.start()
        try {
            assertTrue(started.await(1, TimeUnit.SECONDS))
            assertFalse(result.isDone)
        } finally {
            release.countDown()
        }
        assertFalse(result.get(1, TimeUnit.SECONDS))
        assertTrue(executor.awaitTermination(1, TimeUnit.SECONDS))

        val successfulExecutor = Executors.newSingleThreadExecutor()
        assertTrue(
            awaitObserverEndpointRetirement(successfulExecutor, 1_000) { true },
        )
        assertTrue(successfulExecutor.awaitTermination(1, TimeUnit.SECONDS))
    }

    @Test
    fun endpointRetirementReportsFalseWhenItsBoundedWaitExpires() {
        val executor = Executors.newSingleThreadExecutor()
        val started = CountDownLatch(1)
        val release = CountDownLatch(1)
        val result = CompletableFuture<Boolean>()
        val caller = Thread {
            result.complete(
                awaitObserverEndpointRetirement(executor, 50) {
                    started.countDown()
                    release.await()
                    true
                },
            )
        }

        caller.start()
        try {
            assertTrue(started.await(1, TimeUnit.SECONDS))
            assertFalse(result.get(1, TimeUnit.SECONDS))
        } finally {
            release.countDown()
        }
        assertTrue(executor.awaitTermination(1, TimeUnit.SECONDS))
    }

    private fun lifecycle(factory: RecordingFactory) = ObserverV1EndpointLifecycle(
        policyAvailable = true,
        policySha256 = "a".repeat(64),
        policyReasonCode = null,
        peerUid = 1000,
        factory = factory,
        onFailure = {},
    )

    private class RecordingFactory : ObserverV1EndpointFactory {
        val endpoints = mutableListOf<FakeEndpoint>()
        val events = mutableListOf<String>()

        override fun create(
            generation: Long,
            runtimeInstanceId: String,
            peerUid: Int,
            onFailure: (Long) -> Unit,
        ): ObserverV1ManagedEndpoint = FakeEndpoint(generation, runtimeInstanceId, events).also(endpoints::add)
    }

    private class FakeEndpoint(
        override val generation: Long,
        override val runtimeInstanceId: String,
        private val events: MutableList<String>,
    ) : ObserverV1ManagedEndpoint {
        var started = false
        var retirementCompletes = true
        var retired = false

        override fun start() {
            started = true
            events += "start:$generation"
        }

        override fun retire(): Boolean {
            retired = retirementCompletes
            events += "retire:$generation"
            return retirementCompletes
        }
    }

    private companion object {
        const val RUNTIME_A = "00000000000000000000000000000001"
        const val RUNTIME_B = "00000000000000000000000000000002"
    }
}
