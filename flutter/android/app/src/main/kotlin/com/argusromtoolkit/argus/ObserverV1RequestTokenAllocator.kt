package com.argusromtoolkit.argus

import java.util.concurrent.atomic.AtomicLong

/**
 * Assigns a private owner token to each accepted socket.
 *
 * Each connection carries one request. The native bridge checks this token
 * alongside the request's protocol IDs, so a different socket cannot cancel
 * the active request by repeating those IDs. The sequence also survives
 * endpoint replacement and stops at exhaustion instead of reusing a token.
 */
internal class ObserverV1RequestTokenAllocator(initialToken: Long = 0L) {
    private val lastIssued = AtomicLong(initialToken)

    init {
        require(initialToken >= 0L)
    }

    fun nextOrNull(): Long? {
        while (true) {
            val previous = lastIssued.get()
            if (previous == Long.MAX_VALUE) return null

            val next = previous + 1L
            if (lastIssued.compareAndSet(previous, next)) return next
        }
    }
}
