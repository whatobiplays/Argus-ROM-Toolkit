package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

class ObserverMeasurementActivityWorkGateTest {
    @Test
    fun skipsUiCallbackThatRunsAfterActivityDestruction() {
        val gate = ObserverMeasurementActivityWorkGate()
        var uiUpdateCount = 0
        val queuedCallback = gate.callbackIfActive { uiUpdateCount += 1 }

        assertTrue(queuedCallback != null)
        gate.markDestroyed()
        queuedCallback?.invoke()

        assertEquals(0, uiUpdateCount)
    }

    @Test
    fun rejectsReadinessPollingAfterActivityIsDestroyed() {
        val gate = ObserverMeasurementActivityWorkGate()
        var pollCount = 0

        assertTrue(gate.runIfActive { pollCount += 1 })
        gate.markDestroyed()

        assertFalse(gate.runIfActive { pollCount += 1 })
        assertEquals(1, pollCount)
    }

    @Test
    fun rejectsPssCommitWhenActivityIsDestroyedDuringPolling() {
        val gate = ObserverMeasurementActivityWorkGate()
        val pssCaptured = CountDownLatch(1)
        val allowCommit = CountDownLatch(1)
        var recordedSamples = 0
        var commitAccepted = true

        val poll = thread {
            assertTrue(gate.isActive())
            pssCaptured.countDown()
            assertTrue(allowCommit.await(2, TimeUnit.SECONDS))
            commitAccepted = gate.runIfActiveAtomically { recordedSamples += 1 }
        }

        assertTrue(pssCaptured.await(2, TimeUnit.SECONDS))
        gate.markDestroyed()
        allowCommit.countDown()
        poll.join(2_000)

        assertFalse(poll.isAlive)
        assertFalse(commitAccepted)
        assertEquals(0, recordedSamples)
    }

    @Test
    fun rejectsFixtureSetupAfterActivityIsDestroyed() {
        val gate = ObserverMeasurementActivityWorkGate()
        var fixtureSetupCount = 0

        gate.markDestroyed()

        assertFalse(gate.runIfActive { fixtureSetupCount += 1 })
        assertEquals(0, fixtureSetupCount)
    }
}
