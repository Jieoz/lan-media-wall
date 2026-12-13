package com.jieoz.lanmediawall.player.update

import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Default Android stubs return no daemon: never connects to a real endpoint or installs.
 * Existing entrypoint/log hook provides a lock-step whole-transaction contention fixture. */
class AndroidAuditOtaRegressionTest {
    @Test fun AND08_twoUpdaterInstancesCannotEnterTheSameTransaction() {
        val dir = createTempDir(prefix = "ota-audit-")
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val secondEntered = CountDownLatch(1)
        val first = AppUpdater(dir)
        val second = AppUpdater(dir)
        val t = Thread {
            first.downloadVerifyInstall("com.jieoz.lanmediawall.player", "http://127.0.0.1:1/never", "a".repeat(64), log = {
                if (it.startsWith("UPDATE_STAGE=daemon_probe")) {
                    entered.countDown(); release.await(3, TimeUnit.SECONDS)
                }
            })
        }
        try {
            t.start()
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            val r = second.downloadVerifyInstall("com.jieoz.lanmediawall.player", "http://127.0.0.1:1/never", "b".repeat(64), log = {
                if (it.startsWith("UPDATE_STAGE=daemon_probe")) secondEntered.countDown()
            })
            assertEquals("concurrent transaction must reject before daemon/download/staging", 1L, secondEntered.count)
            assertTrue(r is AppUpdater.Result.Failed)
            assertEquals("update-in-progress", (r as AppUpdater.Result.Failed).reason)
        } finally { release.countDown(); t.join(4000); dir.deleteRecursively() }
    }
}
