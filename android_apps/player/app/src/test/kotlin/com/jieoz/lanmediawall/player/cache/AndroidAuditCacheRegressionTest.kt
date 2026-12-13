package com.jieoz.lanmediawall.player.cache

import com.jieoz.lanmediawall.player.net.Json
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Baseline-compatible behaviour tests: no candidate-only API or source-text assertions. */
class AndroidAuditCacheRegressionTest {
    @get:Rule val temp = TemporaryFolder()
    private val bytes = "verified-audio-content".toByteArray()
    private fun sha(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b)
        .joinToString("") { "%02x".format(it) }
    private fun item(id: String, url: String = "http://127.0.0.1:1/unreachable", hash: String? = sha(bytes), name: String = "$id.mp3") =
        MediaItem(id, "audio", name, url, bytes.size.toLong(), hash, null, false, Json.Obj(emptyMap()))
    private fun waitFor(check: () -> Boolean): Boolean {
        val until = System.nanoTime() + TimeUnit.SECONDS.toNanos(5)
        while (System.nanoTime() < until) { if (check()) return true; Thread.sleep(10) }
        return check()
    }

    @Test fun wallR2_completeHttpBodyCannotOverrideDeclaredSizeWithoutSha() =
        rejectWrongSize(resume = false)

    @Test fun wallR2_resumedBodyCannotPublishMoreThanDeclaredSize() =
        rejectWrongSize(resume = true)

    private fun rejectWrongSize(resume: Boolean) {
        val server = MockWebServer()
        server.start()
        val d = Downloader(temp.newFolder("media"), maxRetryAttempts = 0)
        try {
            val song = item("song", server.url("/file").toString(), hash = null)
            val target = d.localPath(song)
            val part = File(target.path + ".part")
            // HTTP is internally consistent. Only the playlist says these bytes are wrong.
            val wrong = if (resume) bytes + byteArrayOf(0) else bytes.copyOf(bytes.size - 1)
            val prefix = if (resume) 3 else 0
            if (resume) part.writeBytes(wrong.copyOf(prefix)) else target.writeText("old")
            server.enqueue(MockResponse().apply {
                if (resume) {
                    setResponseCode(206)
                    setHeader("Content-Range", "bytes $prefix-${wrong.lastIndex}/${wrong.size}")
                }
                setBody(okio.Buffer().write(wrong.copyOfRange(prefix, wrong.size)))
                setHeader("Content-Length", (wrong.size - prefix).toString())
            })
            d.prefetch(listOf(song))
            assertTrue("worker did not finish", waitFor {
                d.isReady("song") || d.cacheStatus()["song"]?.startsWith("error:") == true
            })
            val request = checkNotNull(server.takeRequest(1, TimeUnit.SECONDS))
            assertEquals(if (resume) "bytes=$prefix-" else null, request.getHeader("Range"))
            assertNull("wrong-length object was published", d.readyPath("song"))
            assertEquals("error:size-mismatch", d.cacheStatus()["song"])
            if (resume) assertFalse(target.exists()) else assertEquals("old", target.readText())
            assertFalse("invalid content must not seed a Range request", part.exists())

            server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
            d.prefetchForeground(song)
            assertTrue("corrected transfer could not recover", waitFor { d.isReady("song") })
            assertNull(checkNotNull(server.takeRequest(1, TimeUnit.SECONDS)).getHeader("Range"))
            assertArrayEquals(bytes, target.readBytes())
            assertFalse(part.exists())
        } finally { d.stop(); server.shutdown() }
    }

    @Test fun wallOpt_repeatedPrefetchPromotesRealDeferredWorker() {
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val d = Downloader(temp.newFolder("media"))
        val pool = d.javaClass.getDeclaredField("pool").let {
            it.isAccessible = true; it.get(d) as BoundedDownloadExecutor
        }
        val entered = CountDownLatch(2)
        val advance = CountDownLatch(1)
        val nextPair = CountDownLatch(2)
        val release = CountDownLatch(1)
        try {
            repeat(2) { pool.submit("first-$it", DownloadPriority.BACKGROUND) {
                entered.countDown(); advance.await(10, TimeUnit.SECONDS)
            } }
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            repeat(64) { assertEquals(SubmitResult.ACCEPTED, pool.submit("queued-$it", DownloadPriority.BACKGROUND) {
                nextPair.countDown(); release.await(10, TimeUnit.SECONDS)
            }) }
            val song = item("song", server.url("/song").toString())
            d.prefetch(listOf(song)) // full bounded executor → real backlog entry
            assertEquals("pending", d.cacheStatus()["song"])
            advance.countDown()
            assertTrue(nextPair.await(2, TimeUnit.SECONDS))
            // Repeat before refill. Keep both workers parked until the real task is admitted.
            d.prefetchForeground(song)
            d.prefetch(listOf(song))
            d.javaClass.getDeclaredMethod("pumpBacklog").apply { isAccessible = true }.invoke(d)
            release.countDown()
            assertTrue("promoted task lost, status=${d.cacheStatus()}", waitFor { d.isReady("song") })
            assertArrayEquals(bytes, d.readyPath("song")!!.readBytes())
            assertEquals(1, server.requestCount)
            assertTrue(d.inflightPaths().isEmpty())
        } finally { advance.countDown(); release.countDown(); d.stop(); server.shutdown() }
    }

    @Test fun wallOpt_retiredQueuedTokenCannotSwallowItsReplacement() {
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val d = Downloader(temp.newFolder("media"))
        val pool = d.javaClass.getDeclaredField("pool").let {
            it.isAccessible = true; it.get(d) as BoundedDownloadExecutor
        }
        val entered = CountDownLatch(2)
        val release = CountDownLatch(1)
        try {
            repeat(2) { pool.submit("first-$it", DownloadPriority.BACKGROUND) {
                entered.countDown(); release.await(10, TimeUnit.SECONDS)
            } }
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            d.prefetch(listOf(item("song", server.url("/old").toString())))
            d.pruneEntries(listOf("song"))
            d.prefetchForeground(item("song", server.url("/new").toString()))
            release.countDown()
            assertTrue("replacement must reach ready", waitFor { d.isReady("song") })
            assertEquals("/new", server.takeRequest(1, TimeUnit.SECONDS)?.path)
            assertEquals(1, server.requestCount)
        } finally { release.countDown(); d.stop(); server.shutdown() }
    }

    @Test fun wallOpt_retryFromErrorNotificationQueuesRealSuccessor() {
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setResponseCode(404))
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val retried = java.util.concurrent.atomic.AtomicBoolean()
        val song = item("song", server.url("/song").toString())
        lateinit var d: Downloader
        d = Downloader(temp.newFolder("media"), onChange = {
            // The previous worker is still on the stack and active in the executor.
            if (d.cacheStatus()["song"] == "error:http-404" && retried.compareAndSet(false, true)) {
                d.prefetchForeground(song)
            }
        })
        try {
            d.prefetch(listOf(song))
            assertTrue("terminal error swallowed the retry", waitFor { d.isReady("song") })
            assertTrue(retried.get())
            assertEquals(2, server.requestCount)
            assertArrayEquals(bytes, d.readyPath("song")!!.readBytes())
        } finally { d.stop(); server.shutdown() }
    }

    @Test fun AND01_traversalNeverResolvesOutsideRoot() {
        val d = Downloader(temp.newFolder("media"))
        try {
            val unsafe = item("../../files/logs/player", hash = null, name = "x.log")
            val result = runCatching { d.localPath(unsafe) }
            assertTrue("reject or contain traversal", result.isFailure || d.ownsPath(result.getOrThrow()))
        } finally { d.stop() }
    }

    @Test fun AND01_symlinkCannotRestoreOutsideFile() {
        val root = temp.newFolder("media")
        val outside = temp.newFile("outside").apply { writeBytes(bytes) }
        val d = Downloader(root)
        try {
            val song = item("song")
            Files.createSymbolicLink(d.localPath(song).toPath(), outside.toPath())
            assertEquals(0, d.restoreReadyFromDisk(listOf(song)))
            assertNull(d.readyPath("song"))
            assertArrayEquals(bytes, outside.readBytes())
        } finally { d.stop() }
    }

    @Test fun AND01_invalidShaAndExtensionCannotBecomePaths() {
        val d = Downloader(temp.newFolder("media"))
        try {
            for (bad in listOf("", "../outside", "z".repeat(64), "a".repeat(63))) {
                assertTrue(runCatching { d.localPath(item("song", hash = bad)) }.isFailure)
            }
            val odd = d.localPath(item("../../song", hash = null, name = "image.x/../../outside"))
            assertTrue(d.ownsPath(odd))
            assertEquals("bin", odd.extension)
            assertEquals("song.mp3", d.localPath(item("song", hash = null)).name)
        } finally { d.stop() }
    }

    @Test fun AND01_symlinkPartCannotWriteOutsideFile() {
        val root = temp.newFolder("media")
        val outside = temp.newFile("outside-part").apply { writeBytes(bytes) }
        val d = Downloader(root)
        try {
            val song = item("song")
            Files.createSymbolicLink(File(d.localPath(song).path + ".part").toPath(), outside.toPath())
            d.prefetch(listOf(song))
            assertTrue(waitFor { d.cacheStatus()["song"]?.startsWith("error") == true })
            assertNull(d.readyPath("song"))
            assertArrayEquals(bytes, outside.readBytes())
        } finally { d.stop() }
    }

    @Test fun AND03_recoveryInvalidatesLiveReadyWithoutPrune() {
        val d = Downloader(temp.newFolder("media"))
        try {
            val song = item("song")
            val target = d.localPath(song).apply { writeBytes(bytes) }
            assertEquals(1, d.restoreReadyFromDisk(listOf(song)))
            target.writeBytes(byteArrayOf(0))
            assertEquals(0, d.restoreReadyFromDisk(listOf(song)))
            assertFalse(d.isReady("song"))
            assertNull(d.readyPath("song"))
        } finally { d.stop() }
    }

    @Test fun AND03_liveReadyCorruptionRefetchesWithoutPrune() = repairLiveReady { f ->
        f.writeBytes(bytes.copyOf().also { it[0] = 0 })
        assertTrue(f.setLastModified(System.currentTimeMillis() - 60000))
    }
    @Test fun AND03_liveReadyDeletionRefetchesWithoutPrune() = repairLiveReady { assertTrue(it.delete()) }
    @Test fun AND03_liveReadySizeChangeRefetchesWithoutPrune() = repairLiveReady { it.writeBytes(byteArrayOf(1)) }

    private fun repairLiveReady(damage: (File) -> Unit) {
        val server = MockWebServer()
        server.start()
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val d = Downloader(temp.newFolder("media"), retryBaseDelayMs = 1, retryJitterMs = 0)
        try {
            val song = item("song", server.url("/song").toString())
            val disk = d.localPath(song).apply { writeBytes(bytes) }
            assertEquals(1, d.restoreReadyFromDisk(listOf(song)))
            damage(disk)
            d.prefetch(listOf(song))
            assertTrue("live ready must be invalidated and downloaded again", waitFor {
                d.readyPath("song")?.let { it.isFile && sha(it.readBytes()) == song.sha256 } == true
            })
            assertEquals(1, server.requestCount)
        } finally { d.stop(); server.shutdown() }
    }

    @Test fun AND02_sameShaAliasesUseOnePhysicalDownload() {
        val server = MockWebServer()
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        server.setDispatcher(object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                entered.countDown()
                release.await(3, TimeUnit.SECONDS)
                return MockResponse().setBody(okio.Buffer().write(bytes))
            }
        })
        server.start()
        val d = Downloader(temp.newFolder("media"), retryBaseDelayMs = 1, retryJitterMs = 0)
        try {
            val a = item("alias-a", server.url("/a").toString())
            val b = item("alias-b", server.url("/b").toString())
            d.prefetch(listOf(a, b))
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            Thread.sleep(200) // first response remains latched; no second physical request is allowed
            val during = server.requestCount
            release.countDown()
            assertTrue(waitFor { d.isReady(a.itemId) && d.isReady(b.itemId) })
            assertEquals("same blob single flight", 1, during)
            assertEquals(1, server.requestCount)
            assertArrayEquals(bytes, d.readyPath(b.itemId)!!.readBytes())
            assertFalse(File(d.localPath(a).path + ".part").exists())
        } finally { release.countDown(); d.stop(); server.shutdown() }
    }
}
