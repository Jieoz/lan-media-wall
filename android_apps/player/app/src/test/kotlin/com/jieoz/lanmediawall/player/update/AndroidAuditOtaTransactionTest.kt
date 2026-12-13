package com.jieoz.lanmediawall.player.update

import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.MockResponse
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/** Real AppUpdater HTTP/hash/staging flow; daemon seam is a pure in-memory endpoint.
 * No Android LocalSocket/root/restart/PackageManager calls are made by this fixture. */
class AndroidAuditOtaTransactionTest {
    @get:Rule val temp = TemporaryFolder()
    private val pkg = "com.jieoz.lanmediawall.player"
    private val bytes = "apk-fixture-byte-stream-not-an-installable-apk".toByteArray()
    private fun sha(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }
    private fun resetReceipt() {
        // Test isolation only, represents process replacement; production never clears an unknown install.
        for (name in listOf("settledIdentity", "settledResult")) AppUpdater::class.java.getDeclaredField(name)
            .apply { isAccessible = true }.set(null, null)
    }
    private fun updater(dir: File, install: (String, File, (String) -> Unit) -> RootInstaller.InstallResult) =
        AppUpdater(dir, probeDaemon = { RootInstaller.Probe(true, "fake-only") }, installApk = install)

    @Test fun AND08_verifiedCandidateCannotBeReplacedBeforeFakeDaemonRead() {
        resetReceipt()
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val installs = AtomicInteger()
        val seen = AtomicReference<ByteArray>()
        val result = AtomicReference<AppUpdater.Result>()
        val dir = temp.newFolder()
        val first = updater(dir) { _, apk, _ ->
            installs.incrementAndGet(); entered.countDown(); release.await(3, TimeUnit.SECONDS)
            seen.set(apk.readBytes())
            RootInstaller.InstallResult(true, "fake pm success")
        }
        val second = updater(dir) { _, _, _ -> installs.incrementAndGet(); error("must not install") }
        val t = Thread { result.set(first.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), targetVersionCode = 900)) }
        try {
            t.start(); assertTrue(entered.await(3, TimeUnit.SECONDS))
            val r = second.downloadVerifyInstall(pkg, server.url("/two").toString(), sha("other".toByteArray()), targetVersionCode = 901)
            assertEquals("update-in-progress", (r as AppUpdater.Result.Failed).reason)
            assertEquals(1, server.requestCount)
            release.countDown(); t.join(4000)
            assertFalse(t.isAlive)
            assertTrue(result.get() is AppUpdater.Result.Installing)
            assertArrayEquals(bytes, seen.get())
            assertEquals(1, installs.get())
            // Duplicate after success returns the recorded transaction result; no new HTTP/install.
            assertTrue(second.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), targetVersionCode = 900) is AppUpdater.Result.Installing)
            assertEquals(1, server.requestCount)
            assertEquals(1, installs.get())
        } finally { release.countDown(); t.join(4000); resetReceipt(); server.shutdown() }
    }

    @Test fun AND08_unknownInstallRetainsCanonicalBytesAndDuplicateReceipt() {
        resetReceipt()
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val dir = temp.newFolder()
        val calls = AtomicInteger()
        val u = updater(dir) { _, _, _ ->
            calls.incrementAndGet()
            RootInstaller.InstallResult(false, "daemon-no-reply:timeout", RootDaemonProtocol.InstallState.UNKNOWN)
        }
        try {
            val first = u.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), targetVersionCode = 900)
            assertEquals("daemon-no-reply:timeout", (first as AppUpdater.Result.Failed).reason)
            val second = u.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), targetVersionCode = 900)
            assertEquals(first, second)
            val other = u.downloadVerifyInstall(pkg, server.url("/two").toString(), sha("other".toByteArray()), targetVersionCode = 901)
            assertEquals("update-awaiting-activation", (other as AppUpdater.Result.Failed).reason)
            assertArrayEquals(bytes, File(dir, "update/$pkg-update.apk").readBytes())
            assertEquals(1, server.requestCount)
            assertEquals(1, calls.get())
        } finally { resetReceipt(); server.shutdown() }
    }

    @Test fun AND08_cancelledServiceWorkCannotPublishOrInstallAndNextOwnerCanRetry() {
        resetReceipt()
        val server = MockWebServer()
        server.start()
        repeat(2) { server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes))) }
        val dir = temp.newFolder()
        val calls = AtomicInteger()
        val u = updater(dir) { _, _, _ -> calls.incrementAndGet(); RootInstaller.InstallResult(false, "fake-failed") }
        try {
            val r = u.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), log = {
                if (it.startsWith("update_verify_ok")) u.cancel()
            }, targetVersionCode = 900)
            assertEquals("update-cancelled", (r as AppUpdater.Result.Failed).reason)
            assertEquals(0, calls.get())
            assertFalse(File(dir, "update/$pkg-update.apk").exists())
            val next = updater(dir) { _, _, _ -> calls.incrementAndGet(); RootInstaller.InstallResult(false, "fake-failed") }
            assertEquals("fake-failed", (next.downloadVerifyInstall(pkg, server.url("/two").toString(), sha(bytes), targetVersionCode = 900) as AppUpdater.Result.Failed).reason)
            assertEquals(1, calls.get())
        } finally { resetReceipt(); server.shutdown() }
    }

    @Test fun AND08_differentShaCannotResumeAnotherRequestsPart() {
        resetReceipt()
        val server = MockWebServer()
        server.start(); server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val dir = temp.newFolder()
        val update = File(dir, "update").apply { mkdirs() }
        val other = File(update, "$pkg-899-${"b".repeat(64)}.apk.part").apply { writeText("other-part") }
        val u = updater(dir) { _, apk, _ ->
            assertArrayEquals(bytes, apk.readBytes())
            RootInstaller.InstallResult(false, "fake-failed")
        }
        try {
            u.downloadVerifyInstall(pkg, server.url("/one").toString(), sha(bytes), targetVersionCode = 900)
            assertNull(server.takeRequest(2, TimeUnit.SECONDS)!!.getHeader("Range"))
            assertEquals("other-part", other.readText())
        } finally { resetReceipt(); server.shutdown() }
    }

    @Test fun AND08_startupDaemonReconcileSharesWholeTransactionGate() {
        resetReceipt()
        val dir = temp.newFolder()
        var secondResult: AppUpdater.Result? = null
        val peer = updater(dir) { _, _, _ -> error("not reached") }
        val first = AppUpdater(dir, probeDaemon = {
            secondResult = peer.reconcileDaemon()
            RootInstaller.Probe(false, "fake-not-ready")
        })
        try {
            first.downloadVerifyInstall(pkg, "http://127.0.0.1:1/unused", sha(bytes))
            assertEquals("update-in-progress", (secondResult as AppUpdater.Result.Failed).reason)
        } finally { resetReceipt() }
    }
}
