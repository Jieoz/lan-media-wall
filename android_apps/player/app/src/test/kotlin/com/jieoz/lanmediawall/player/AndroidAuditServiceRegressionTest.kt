package com.jieoz.lanmediawall.player

import android.content.Context
import android.content.ContextWrapper
import android.content.SharedPreferences
import com.jieoz.lanmediawall.player.cache.*
import com.jieoz.lanmediawall.player.media.*
import com.jieoz.lanmediawall.player.net.*
import com.jieoz.lanmediawall.player.sync.ClockSync
import kotlinx.coroutines.test.*
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.lang.reflect.Proxy
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.coroutines.suspendCoroutine
import kotlin.coroutines.intrinsics.COROUTINE_SUSPENDED

/** Executes existing private Service entrypoints, with only Android storage/link replaced.
 * Baseline-compatible: no source-text checks and no candidate-only symbol references. */
@OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
class AndroidAuditServiceRegressionTest {
    @get:Rule val temp = TemporaryFolder()
    private fun set(o: Any, name: String, value: Any?) = o.javaClass.getDeclaredField(name).let {
        it.isAccessible = true; it.set(o, value)
    }
    private fun get(o: Any, name: String): Any? = o.javaClass.getDeclaredField(name).let {
        it.isAccessible = true; it.get(o)
    }
    private fun call(o: Any, name: String, vararg args: Any?): Any? = o.javaClass.declaredMethods
        .single { it.name == name && it.parameterTypes.size == args.size }.let {
            it.isAccessible = true; it.invoke(o, *args)
        }
    private class Link : CoordinatorLink {
        override val isConnected = true
        override val authMode = AuthMode.REQUIRED
        val sent = mutableListOf<Pair<String, Json>>()
        var onStatus: (() -> Unit)? = null
        override fun start() {}
        override fun stop() {}
        override fun sendBinary(data: ByteArray) = true
        override fun send(type: String, payload: Json, to: String): String {
            sent.add(type to payload)
            if (type == "status") onStatus?.invoke()
            return "sent"
        }
    }
    private inner class Storage : ContextWrapper(null) {
        private val stores = mutableMapOf<String, SharedPreferences>()
        override fun getApplicationContext(): Context = this
        override fun getCacheDir(): File = File(temp.root, "cache").apply { mkdirs() }
        override fun getFilesDir(): File = File(temp.root, "files").apply { mkdirs() }
        override fun getSharedPreferences(name: String, mode: Int): SharedPreferences = stores.getOrPut(name) {
            val values = mutableMapOf<String, Any?>()
            lateinit var prefs: SharedPreferences
            lateinit var editor: SharedPreferences.Editor
            val edits = mutableMapOf<String, Any?>()
            editor = Proxy.newProxyInstance(javaClass.classLoader, arrayOf(SharedPreferences.Editor::class.java)) { _, m, a ->
                when {
                    m.name.startsWith("put") -> { edits[a!![0] as String] = a[1]; editor }
                    m.name == "remove" -> { edits[a!![0] as String] = null; editor }
                    m.name == "clear" -> { values.clear(); editor }
                    m.name == "commit" || m.name == "apply" -> { edits.forEach { (k,v) -> if (v == null) values.remove(k) else values[k] = v }; edits.clear(); true }
                    else -> null
                }
            } as SharedPreferences.Editor
            prefs = Proxy.newProxyInstance(javaClass.classLoader, arrayOf(SharedPreferences::class.java)) { _, m, a ->
                when {
                    m.name == "edit" -> editor
                    m.name == "contains" -> values.containsKey(a!![0])
                    m.name == "getAll" -> values.toMap()
                    m.name.startsWith("get") -> values[a!![0]] ?: a[1]
                    else -> null
                }
            } as SharedPreferences
            prefs
        }
    }
    private fun fixture(scope: TestScope): Triple<PlayerService, Settings, Link> {
        val context = Storage()
        val s = PlayerService()
        set(s, "scope", scope)
        // Candidate clock injection is optional; baseline still executes its real dwell callbacks.
        runCatching { set(s, "dwellNowMs", { scope.testScheduler.currentTime }) }
        set(s, "logDir\$delegate", lazy { File(temp.root, "logs").apply { mkdirs() } })
        val settings = Settings(context)
        set(s, "settings", settings)
        set(s, "clock", ClockSync())
        set(s, "mediaStore", MediaStore(context))
        set(s, "downloader", Downloader(File(context.cacheDir, "media")))
        val link = Link()
        set(s, "link", link)
        return Triple(s, settings, link)
    }
    private class Backend : VideoBackend {
        val sources = mutableListOf<String>()
        var error: String? = null
        override val backend = PlayerBackend.EXOPLAYER
        override val metrics = BackendMetrics()
        override val lastVideoDecoderName: String? = null
        override var logSink: ((String) -> Unit)? = null
        override var onError: ((String) -> Unit)? = null
        override var onEnded: (() -> Unit)? = null
        override var onFirstFrame: (() -> Unit)? = null
        override fun init() {}
        override fun attachSurface(view: android.view.SurfaceView) {}
        override fun detachSurface() {}
        override fun loadPaused(uri: String, seekMs: Long, loop: Boolean) { sources.add(uri); error = null }
        override fun loadAndPlay(uri: String, seekMs: Long, loop: Boolean) { sources.add(uri); error = null }
        override fun play() {}
        override fun pause() {}
        override fun stop() {}
        override fun seekTo(ms: Long) {}
        override fun setVolume(volume0to1: Float) {}
        override fun release() {}
        override fun snapshot() = VideoSnapshot(0, 1000, error == null, if (error == null) "ready" else "error", true, error)
        fun fail() { error = "decode-failed"; onError?.invoke(error!!) }
    }
    private fun controller(backend: Backend) {
        MainActivity::class.java.getDeclaredField("playerController").apply { isAccessible = true }
            .set(null, PlayerController(Storage(), backend))
    }
    private suspend fun invokeSuspend(o: Any, name: String, vararg args: Any?): Any? = suspendCoroutine { continuation ->
        try {
            val result = call(o, name, *args, continuation)
            if (result !== COROUTINE_SUSPENDED) continuation.resume(result)
        } catch (e: Exception) { continuation.resumeWithException(e) }
    }
    private fun music(revision: Int): MusicPlaylist = MusicPlaylist.fromJson(Json.parse("""{
        "playlist_id":"music","revision":$revision,"shuffle":true,"items":[{
        "item_id":"song","type":"audio","name":"song.mp3","url":"http://127.0.0.1:1/dead","size":4}]}"""))!!
    private fun close(s: PlayerService) {
        (get(s, "downloader") as Downloader).stopAndAwait(2000)
        MainActivity::class.java.getDeclaredField("playerController").apply { isAccessible = true }.set(null, null)
    }

    @Test fun AND04_firstMusicLoadAfterRestartUsesLocalBytes() = runTest {
        val (s, settings, _) = fixture(this)
        try {
            val pl = music(7)
            (get(s, "mediaStore") as MediaStore).storeMusicPlaylist(pl)
            // New store/downloader, same disk; no visual playlist and a dead remote URL.
            set(s, "musicPlaylist", (get(s, "mediaStore") as MediaStore).loadMusicPlaylist())
            (get(s, "runtimeModeState") as PlaybackModeState).setMode(PlaybackMode.MUSIC)
            val d = get(s, "downloader") as Downloader
            val file = d.localPath(pl.items.single()).apply { writeBytes(byteArrayOf(1,2,3,4)) }
            val backend = Backend()
            controller(backend)
            invokeSuspend(s, "resumeLast")
            assertEquals(file.absolutePath, backend.sources.first())
            assertEquals(emptySet<String>(), get(s, "musicFailures"))
            settings.volume = 20
        } finally { close(s) }
    }

    @Test fun AND04_musicOnlyRestartRestoresReadyBeforeSourceSelection() = runTest {
        val (s, _, _) = fixture(this)
        try {
            val pl = music(7)
            set(s, "musicPlaylist", pl)
            val d = get(s, "downloader") as Downloader
            d.localPath(pl.items.single()).writeBytes(byteArrayOf(1,2,3,4))
            call(s, "updateCacheProtection", null)
            assertNotNull("music-only restore must not fall back to dead URL", d.readyPath("song"))
        } finally { close(s) }
    }

    @Test fun AND09_revisionOnlyCommitsMemoryDiskAndRejectsOldRevision() = runTest {
        val (s, _, link) = fixture(this)
        try {
            set(s, "musicPlaylist", music(7))
            call(s, "hMusicPlaylist", music(8).raw)
            assertEquals(8L, (get(s, "musicPlaylist") as MusicPlaylist).revision)
            assertEquals(8L, (get(s, "mediaStore") as MediaStore).loadMusicPlaylist()!!.revision)
            assertEquals(0L, get(s, "musicPlayCount"))
            call(s, "sendStatus", false)
            assertEquals(8L, link.sent.last().second["music_playlist_revision"].asLongOrNull())
            call(s, "hMusicPlaylist", music(7).raw)
            assertEquals("stale_revision", link.sent.last().second["error"].asString())
        } finally { close(s) }
    }

    @Test fun AND06_safeRevisionCannotCancelMigrationRollback() = runTest {
        val (s, settings, link) = fixture(this)
        try {
            settings.commitTransport(TransportSelector.Intent.BROKER, "old.invalid", 8770, false)
            link.onStatus = {
                settings.deviceName = "renamed"
                settings.volume = 23
                settings.bumpConfigRevision()
                throw IllegalStateException("simulated old-link send failure")
            }
            call(s, "hTransportConfigure", jsonObj {
                put("device_id", settings.deviceId); put("broker_host", "new.invalid")
            })
            runCurrent()
            assertEquals("old.invalid", settings.brokerHost)
            assertEquals("renamed", settings.deviceName)
            assertEquals(23, settings.volume)
        } finally { close(s) }
    }

    @Test fun AND06_successorTransportCannotBeRolledBackByOldOwner() = runTest {
        val (s, settings, link) = fixture(this)
        try {
            settings.commitTransport(TransportSelector.Intent.BROKER, "old.invalid", 8770, false)
            link.onStatus = {
                settings.commitTransport(TransportSelector.Intent.BROKER, "successor.invalid", 8771, true)
                throw IllegalStateException("simulated old-link send failure")
            }
            call(s, "hTransportConfigure", jsonObj {
                put("device_id", settings.deviceId); put("broker_host", "new.invalid")
            })
            runCurrent()
            assertEquals("successor.invalid", settings.brokerHost)
        } finally { close(s) }
    }

    @Test fun AND06_transportSnapshotOwnerIgnoresSafeRevisionsButRejectsSuccessor() = runTest {
        val (s, settings, _) = fixture(this)
        try {
            settings.commitTransport(TransportSelector.Intent.BROKER, "old.invalid", 8770, false)
            val (previous, applied) = settings.beginTransport(TransportSelector.Intent.BROKER, "bad.invalid", 8771, true)
            settings.deviceName = "safe-name"; settings.volume = 17; settings.bumpConfigRevision()
            assertTrue(settings.ownsTransport(applied))
            assertTrue(settings.rollbackTransport(applied, previous))
            assertEquals("old.invalid", settings.brokerHost)
            assertEquals("safe-name", settings.deviceName)
            assertEquals(17, settings.volume)
            val (prior, owner) = settings.beginTransport(TransportSelector.Intent.BROKER, "bad.invalid", 8771, false)
            settings.beginTransport(TransportSelector.Intent.BROKER, "next.invalid", 8772, true)
            assertFalse(settings.rollbackTransport(owner, prior))
            assertEquals("next.invalid", settings.brokerHost)
        } finally { close(s) }
    }

    @Test fun AND08_serviceDestroyCancelsAllOwnedUpdatersBeforeStaging() = runTest {
        val (s, _, _) = fixture(this)
        val u = com.jieoz.lanmediawall.player.update.AppUpdater(temp.newFolder("update"))
        @Suppress("UNCHECKED_CAST")
        val owners = get(s, "activeUpdaters") as MutableSet<com.jieoz.lanmediawall.player.update.AppUpdater>
        owners.add(u)
        // onDestroy cancels its scope; use a separate Service-owned scope, not runTest itself.
        set(s, "scope", kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.SupervisorJob() + kotlinx.coroutines.Dispatchers.Default))
        try {
            s.onDestroy()
            val r = u.downloadVerifyInstall("com.jieoz.lanmediawall.player", "http://127.0.0.1:1/unused", "a".repeat(64))
            assertEquals("update-cancelled", (r as com.jieoz.lanmediawall.player.update.AppUpdater.Result.Failed).reason)
        } finally { close(s) }
    }

    @Test fun AND07_pausedImageKeepsRemainingDwellOnResume() = runTest {
        val (s, _, _) = fixture(this)
        try {
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","sync":false,"loop":true,"items":[
                {"item_id":"a","type":"image","url":"http://127.0.0.1/a","duration_ms":1000},
                {"item_id":"b","type":"image","url":"http://127.0.0.1/b","duration_ms":1000}]}"""))!!
            set(s, "playlist", pl)
            set(s, "playState", "playing")
            call(s, "armDwell", pl.items[0])
            runCurrent(); advanceTimeBy(400); runCurrent()
            call(s, "hPause", jsonObj {})
            advanceTimeBy(2000); runCurrent()
            assertEquals("paused", get(s, "playState"))
            assertEquals(0, get(s, "index"))
            call(s, "hResume", jsonObj {})
            advanceTimeBy(599); runCurrent()
            assertEquals(0, get(s, "index"))
            advanceTimeBy(1); runCurrent()
            assertEquals(1, get(s, "index"))
        } finally { (get(s, "dwellTimer") as java.util.concurrent.atomic.AtomicReference<*>).get().let { (it as? kotlinx.coroutines.Job)?.cancel() }; close(s) }
    }

    @Test fun AND07_syncedImageFreezesEpochAndResumesRemainingDwell() = runTest {
        val (s, _, _) = fixture(this)
        try {
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","sync":true,"loop_mode":"all","items":[
                {"item_id":"a","type":"image","url":"http://127.0.0.1/a","duration_ms":1000},
                {"item_id":"b","type":"image","url":"http://127.0.0.1/b","duration_ms":1000}]}"""))!!
            set(s, "playlist", pl)
            set(s, "playState", "playing")
            val at = System.currentTimeMillis()
            val cls = s.javaClass.declaredClasses.single { it.simpleName == "ActiveCarouselSync" }
            val ctor = cls.declaredConstructors.single().apply { isAccessible = true }
            val epoch = ctor.newInstance("session", "p", "", 0, "a", at)
            set(s, "activeCarousel", epoch)
            call(s, "armDwellSynced", pl.items[0], at)
            runCurrent(); advanceTimeBy(400); runCurrent()
            call(s, "hPause", jsonObj {})
            // Only the optional clock seam is new; actual arm/pause/resume entrypoints are unchanged.
            val remaining = runCatching { get(s, "pausedDwellMs") as Long }.getOrDefault(600L)
            assertTrue(remaining in 500L..600L)
            advanceTimeBy(2000); runCurrent()
            assertEquals(0, get(s, "index"))
            assertEquals("paused", get(s, "playState"))
            call(s, "hResume", jsonObj {})
            assertNotEquals(epoch, get(s, "activeCarousel"))
            advanceTimeBy(remaining - 1); runCurrent()
            assertEquals(0, get(s, "index"))
            advanceTimeBy(1); runCurrent()
            assertEquals(1, get(s, "index"))
            call(s, "hStop", jsonObj {})
        } finally { close(s) }
    }

    @Test fun AND10_statusHasExplicitPlaybackFailureWithoutChangingV1StateEnum() = runTest {
        val (s, _, link) = fixture(this)
        try {
            set(s, "playState", "error")
            call(s, "sendStatus", false)
            val payload = link.sent.last { it.first == "status" }.second
            assertEquals("error", payload["playback_state"].asString())
            assertEquals(true, payload["playback_error"].asBoolOrNull())
            assertTrue(payload["state"].asString() in setOf("playing","paused","idle","buffering","downloading"))
            set(s, "playState", "playing")
            call(s, "sendStatus", false)
            assertEquals(false, link.sent.last().second["playback_error"].asBoolOrNull())
        } finally { close(s) }
    }

    @Test fun AND10_backendErrorCallbackStatusAndWatchdogRecovery() = runTest {
        val (s, _, link) = fixture(this)
        val backend = Backend()
        try {
            controller(backend)
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"video","items":[
                {"item_id":"v","type":"video","url":"http://127.0.0.1:1/unused"}]}"""))!!
            (get(s, "mediaStore") as MediaStore).let {
                it.storePlaylist(pl); it.setLastTask(LastTask("video", 0, 0, 50, false))
            }
            set(s, "playState", "playing")
            call(s, "wireController")
            backend.fail()
            call(s, "sendStatus", false)
            val failed = link.sent.last().second
            assertEquals("error", failed["playback_state"].asString())
            assertEquals(true, failed["playback_error"].asBoolOrNull())
            assertTrue(failed["errors"].asArrayOrNull()!!.any { it.asString() == "player:decode-failed" })
            val watchdog = backgroundScope.launch { invokeSuspend(s, "watchdogLoop") }
            runCurrent(); advanceTimeBy(5000); runCurrent()
            assertEquals(1, backend.sources.size)
            call(s, "sendStatus", false)
            assertEquals("playing", link.sent.last().second["playback_state"].asString())
            assertEquals(false, link.sent.last().second["playback_error"].asBoolOrNull())
            watchdog.cancel()
        } finally { close(s) }
    }
}
