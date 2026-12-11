package com.argusromtoolkit.argus

/** Prevents queued Activity work from starting after the Activity is destroyed. */
internal class ObserverMeasurementActivityWorkGate {
    private val stateLock = Any()

    @Volatile
    private var destroyed = false

    fun markDestroyed() {
        synchronized(stateLock) { destroyed = true }
    }

    fun isActive(): Boolean = !destroyed

    /** Wraps queued work so it is skipped if destruction happens before execution. */
    fun callbackIfActive(action: () -> Unit): (() -> Unit)? {
        if (destroyed) return null
        return {
            runIfActive(action)
            Unit
        }
    }

    fun runIfActive(action: () -> Unit): Boolean {
        if (destroyed) return false
        action()
        return true
    }

    /** Runs a synchronous measurement step while holding the Activity lifecycle gate. */
    fun runIfActiveAtomically(action: () -> Unit): Boolean = synchronized(stateLock) {
        if (destroyed) {
            false
        } else {
            action()
            true
        }
    }
}
