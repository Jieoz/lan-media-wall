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
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.job
import kotlinx.coroutines.joinAll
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
        var stops = 0
        override fun start() {}
        override fun stop() { stops++ }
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
        var decoderState = "ready"
        var playing = true
        var plays = 0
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
        override fun loadPaused(uri: String, seekMs: Long, loop: Boolean) { sources.add(uri); error = null; playing = false }
        override fun loadAndPlay(uri: String, seekMs: Long, loop: Boolean) { sources.add(uri); error = null; playing = true }
        var onArm: (() -> Unit)? = null
        override fun armSyncStart(localTargetWallMs: Long, baseSeekMs: Long, loop: Boolean) { onArm?.invoke() }
        override fun play() { plays++; playing = true }
        override fun pause() {}
        override fun stop() {}
        override fun seekTo(ms: Long) {}
        var gain = 1f
        override fun setVolume(volume0to1: Float) { gain = volume0to1 }
        override fun release() {}
        override fun snapshot() = VideoSnapshot(0, 1000, playing && error == null, if (error == null) decoderState else "error", true, error)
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

    @Test fun wallOpt_dwellExpiryCannotDeadlockPlaylistClear() = runTest {
        val (s, _, _) = fixture(this)
        try {
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","push_id":"push","loop_mode":"all","items":[
                {"item_id":"a","type":"image","url":"unused","duration_ms":500},
                {"item_id":"b","type":"image","url":"unused","duration_ms":500}]}"""))!!
            set(s, "playlist", pl)
            set(s, "playState", "playing")
            val cls = s.javaClass.declaredClasses.single { it.simpleName == "ActiveCarouselSync" }
            val epoch = cls.declaredConstructors.single().apply { isAccessible = true }
                .newInstance("session", "p", "push", 0, "a", 1L)
            set(s, "activeCarousel", epoch)
            val expiry = java.util.concurrent.FutureTask<Unit> {
                call(s, "advanceSyncedCarousel", epoch, pl, 501L)
                Unit
            }
            val timer = Thread(expiry, "test-dwell").apply { isDaemon = true }
            val clear = java.util.concurrent.FutureTask<Unit> {
                // Force contention exactly where the timer needs to publish its next index.
                synchronized(get(s, "cacheGenerationLock")!!) {
                    timer.start()
                    val deadline = System.nanoTime() + 2_000_000_000L
                    fun contending() = timer.state == Thread.State.BLOCKED &&
                        timer.stackTrace.firstOrNull()?.methodName == "advanceSyncedCarousel"
                    while (!contending() && !expiry.isDone && System.nanoTime() < deadline) {
                        Thread.yield()
                    }
                    check(contending()) { "timer did not contend for generation" }
                    call(s, "hPlaylist", jsonObj { put("playlist_id", "p"); put("items", Json.Arr(emptyList())) })
                }
                Unit
            }
            val writer = Thread(clear, "test-clear").apply { isDaemon = true; start() }
            writer.join(4000)
            assertTrue("playlist clear deadlocked against dwell commit", clear.isDone)
            clear.get()
            expiry.get(2, java.util.concurrent.TimeUnit.SECONDS)
            assertEquals("idle", s.debugPlayState())
            assertNull(s.currentItemForDebug())
            assertNull((get(s, "mediaStore") as MediaStore).getLastTask())
        } finally { close(s) }
    }

    private fun prepareVideo(s: PlayerService, id: String = "sync", cached: Boolean = true,
                             url: String = "unused", type: String = "video"): Json.Obj {
        val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","push_id":"push","loop_mode":"none","items":[
            {"item_id":"v","type":"$type","url":"$url","size":4}]}"""))!!
        set(s, "playlist", pl)
        if (cached) (get(s, "downloader") as Downloader).localPath(pl.items.single()).writeBytes(byteArrayOf(1,2,3,4))
        val payload = jsonObj {
            put("playlist_id", "p"); put("push_id", "push"); put("prepare_id", id); put("group_id", "g")
            put("prefetch", !cached); put("barrier_timeout_ms", 3000L)
        }
        val env = Envelope.Parsed(1, "prepare", "msg-$id", 1L, "broker", "player", "", payload, payload)
        call(s, "onBrokerMessage", "prepare", payload, env, 0L)
        return payload
    }

    // Round 2 exercises the same service dispatcher, media store, cache and scheduler on both trees.
    private fun withPlayer(check: suspend TestScope.(PlayerService, Backend, Link) -> Unit) = runTest {
        val (s, settings, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            settings.cacheMaxBytes = 0L
            settings.groupId = "g"
            val backend = Backend()
            controller(backend)
            check(s, backend, link)
        } finally { Dispatchers.resetMain(); close(s) }
    }

    private fun PlayerService.receive(type: String, payload: Json.Obj = jsonObj {},
                                      generation: Long = get(this, "transportGeneration") as Long) {
        val id = "msg-$type-${payload["prepare_id"].asString()}"
        val env = Envelope.Parsed(1, type, id, 1L, "broker", "player", "", payload, payload)
        call(this, "onBrokerMessage", type, payload, env, generation)
    }

    private fun PlayerService.store() = get(this, "mediaStore") as MediaStore
    private fun PlayerService.downloads() = get(this, "downloader") as Downloader

    private fun PlayerService.adopt(pid: String = "p", sync: Boolean = true) {
        val payload = jsonObj {
            put("playlist_id", pid); put("push_id", "push-$pid"); put("sync", sync); put("loop_mode", "none")
            put("items", jsonArr(listOf("first", "second").map { name -> jsonObj {
                put("item_id", "$pid-$name"); put("type", "video"); put("size", 4); put("url", "unused")
            } }))
        }
        Playlist.fromJson(payload)!!.items.forEach { downloads().localPath(it).writeText("data") }
        receive("playlist", payload)
    }

    private fun command(session: String? = "s", prepare: Boolean = false, pid: String = "p",
                        index: Int = 0, at: Long = 0L, barrier: Boolean = false) = jsonObj {
        put("playlist_id", pid); put("push_id", "push-$pid"); put("group_id", "g")
        put("start_index", index); put("seek_ms", 321L)
        if (session != null) put("sync_session_id", session)
        if (prepare) {
            if (session != null) put("prepare_id", session)
            put("prefetch", barrier); put("barrier_timeout_ms", 3000L)
        } else put("play_at", at)
    }

    private fun TestScope.prepare(s: PlayerService, session: String = "s") {
        s.receive("prepare", command(session, prepare = true))
        runCurrent()
        val reply = (get(s, "link") as Link).sent.last { it.first == "ready" }.second
        assertEquals(session, reply["prepare_id"].asString())
        assertEquals(true, reply["ready"].asBoolOrNull())
    }

    private suspend fun PlayerService.reconnect(): Link {
        val replacement = Link()
        val select: suspend (Long) -> Unit = { set(this, "link", replacement) }
        set(this, "startTransport", select)
        invokeSuspend(this, "rebuildTransport")
        assertSame(replacement, get(this, "link"))
        return replacement
    }

    @Test fun wallR5_groupChangeRetiresAlreadyQueuedPlayAt() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("play_at", command())
        val settings = get(s, "settings") as Settings
        s.receive("assign_group", jsonObj { put("device_id", settings.deviceId); put("group_id", "other") })
        runCurrent()
        assertEquals("other", settings.groupId)
        assertEquals("old group started after reassignment", 0, backend.plays)
        assertEquals(0L, s.store().getLastTask()!!.seekMs)
    }

    @Test fun wallR5_retiredPrepareCannotReadoptHistory() = withPlayer { s, backend, link ->
        s.adopt(); prepare(s); s.adopt("new"); runCurrent()
        assertNotNull(s.store().loadPlaylist("p"))
        link.sent.clear()
        s.receive("prepare", command(prepare = true)); runCurrent()
        s.receive("play_at", command()); runCurrent()
        assertEquals("new-first", s.currentItemForDebug()?.itemId)
        assertFalse(link.sent.any { it.first == "ready" && it.second["ready"].asBoolOrNull() == true })
        assertEquals(0, backend.plays)
    }

    @Test fun wallR5_independentBarrierAllowsNextFreshDirectStart() = withPlayer { s, backend, _ ->
        s.adopt(sync = false)
        s.receive("prepare", command(prepare = true, barrier = true)); runCurrent()
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        val next = Json.Obj(command("next-session", index = 1).entries + ("direct" to Json.Bool(true)))
        s.receive("play_at", next); runCurrent()
        assertEquals("p-second", s.currentItemForDebug()?.itemId)
        assertEquals(2, backend.plays)
        s.receive("play_at", next); runCurrent()
        assertEquals(2, backend.plays)
    }

    @Test fun wallR5_resumeCannotBypassReadyBarrier() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("resume", jsonObj { put("group_id", "g") }); runCurrent()
        assertEquals("resume released a primed decoder before play_at", 0, backend.plays)
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
    }

    @Test fun wallR5_pauseCancelsQueuedStartWithoutReleasingPrime() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("play_at", command()) // Enqueued on the test dispatcher, not fired yet.
        s.receive("pause", jsonObj { put("group_id", "g") })
        runCurrent()
        assertEquals("queued start survived pause", 0, backend.plays)
        s.receive("resume"); runCurrent()
        assertEquals("resume bypassed a cancelled prime", 0, backend.plays)
        prepare(s, "fresh"); s.receive("play_at", command("fresh")); runCurrent()
        assertEquals(1, backend.plays)
    }

    @Test fun wallR5_pauseCancelsScheduledResume() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        s.receive("pause"); runCurrent()
        s.receive("resume", jsonObj { put("play_at", System.currentTimeMillis() + 5000L) })
        runCurrent()
        assertEquals("paused", get(s, "playState"))
        s.receive("pause"); advanceTimeBy(6000); runCurrent()
        assertEquals("scheduled resume survived second pause", 1, backend.plays)
        s.receive("resume"); runCurrent()
        assertEquals(2, backend.plays)
    }

    @Test fun wallR5_pendingCompletionCannotSkipReplacementHead() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.receive("play_at", command()); runCurrent()
        backend.onEnded!!.invoke() // advance is queued, but the replacement arrives first
        s.adopt("new"); runCurrent()
        assertEquals("new-first", s.currentItemForDebug()?.itemId)
        assertEquals(0, s.store().getLastTask()!!.index)
    }

    @Test fun wallR5_imageResumeLeavesPreviousDecoderPaused() = withPlayer { s, backend, _ ->
        val frame = Json.parse("""{"playlist_id":"p","push_id":"push-p","sync":false,"items":[
            {"item_id":"clip","type":"video","url":"unused","size":4},
            {"item_id":"still","type":"image","url":"unused","size":4,"duration_ms":5000}]}""") as Json.Obj
        Playlist.fromJson(frame)!!.items.forEach { s.downloads().localPath(it).writeText("data") }
        s.receive("playlist", frame); s.receive("resume_last"); runCurrent()
        assertEquals(1, backend.sources.size)
        s.receive("next"); runCurrent()
        assertEquals("still", s.currentItemForDebug()?.itemId)
        s.receive("pause"); s.receive("resume")
        assertEquals("playing", s.debugPlayState())
        s.receive("stop")
        assertEquals("image dwell must not restart the hidden video", 0, backend.plays)
    }

    @Test fun wallR5_standbyIgnoresGroupResume() = withPlayer { s, backend, _ ->
        s.receive("set_runtime_mode", jsonObj { put("mode", "standby"); put("request_id", "sleep") })
        s.receive("resume", jsonObj { put("group_id", "g") }); runCurrent()
        assertEquals("idle", s.debugPlayState())
        assertEquals(0, backend.plays)
    }

    @Test fun wallR5_activityFirstServiceBootWiresDecoderErrors() = withPlayer { s, backend, _ ->
        val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","items":[
            {"item_id":"v","type":"video","size":4,"url":"unused"}]}"""))!!
        s.downloads().localPath(pl.items.single()).writeText("data")
        s.store().storePlaylist(pl); s.store().setLastTask(LastTask("p", 0, 0, 50, false))
        // Controller exists before service startup; no second UI event. Keep both I/O seams inert.
        val offline: suspend (Long) -> Unit = { set(s, "link", Link()) }
        set(s, "startTransport", offline)
        set(s, "startupDaemonReconciler\$delegate", lazy {
            com.jieoz.lanmediawall.player.update.StartupDaemonReconciler({ true }, {})
        })
        set(s, "scope", backgroundScope)
        call(s, "startSubsystems"); runCurrent()
        assertEquals(1, backend.sources.size)
        backend.fail()
        assertEquals("error", s.debugPlayState())
    }

    @Test fun wallR5_lateVisualErrorCannotUndoStop() = withPlayer { s, backend, _ ->
        s.adopt(); s.onPlayerUiReady(); runCurrent()
        assertEquals("playing", s.debugPlayState())
        val lateError = backend.onError!!
        s.receive("stop"); lateError("retired-decoder")
        assertEquals("idle", s.debugPlayState())
        assertNull(s.store().getLastTask())
    }

    @Test fun wallR5_volumeChangeDoesNotUnmuteNonMaster() = withPlayer { s, backend, _ ->
        val id = (get(s, "settings") as Settings).deviceId
        s.receive("set_audio_master", jsonObj { put("group_id", "g"); put("device_ids", jsonStrArr(listOf("other"))) })
        assertFalse(s.debugAudioMaster())
        assertEquals(0f, backend.gain, 0f)
        s.receive("set_volume", jsonObj { put("group_id", "g"); put("volume", 40) })
        assertEquals(0f, backend.gain, 0f)
        s.receive("set_audio_master", jsonObj { put("group_id", "g"); put("device_ids", jsonStrArr(listOf(id))) })
        assertEquals(0.4f, backend.gain, 0.001f)
    }

    @Test fun wallR5_restoreDoesNotRevertNewerAudioSettings() = withPlayer { s, backend, _ ->
        s.adopt(); runCurrent()
        s.receive("set_volume", jsonObj { put("volume", 23) })
        s.receive("set_mute", jsonObj { put("muted", true) })
        s.receive("resume_last"); runCurrent()
        assertEquals(1, backend.sources.size)
        val settings = get(s, "settings") as Settings
        assertEquals(23, settings.volume)
        assertTrue(settings.muted)
        assertEquals(0f, backend.gain, 0f)
    }

    private suspend fun TestScope.startCachedMusic(s: PlayerService) {
        val song = jsonObj {
            put("item_id", "song"); put("type", "audio"); put("url", "unused"); put("size", 4)
        }
        s.downloads().localPath(MediaItem.fromJson(song)!!).writeText("data")
        val id = (get(s, "settings") as Settings).deviceId
        s.receive("music_playlist", jsonObj {
            put("device_id", id); put("request_id", "songs")
            put("playlist_id", "m"); put("revision", 1); put("items", jsonArr(listOf(song)))
        })
        s.receive("set_runtime_mode", jsonObj { put("mode", "music"); put("request_id", "listen") })
        coroutineContext.job.children.toList().joinAll()
        assertEquals("song", s.currentItemForDebug()?.itemId)
        assertEquals("playing", s.debugPlayState())
    }

    @Test fun wallR5_clearVisualPreservesMusicState() = withPlayer { s, _, _ ->
        s.adopt(); runCurrent(); startCachedMusic(s)
        s.receive("playlist", jsonObj { put("playlist_id", "p"); put("items", Json.Arr(emptyList())) })
        assertNull(s.store().loadPlaylist("p"))
        assertEquals("song", s.currentItemForDebug()?.itemId)
        assertEquals("playing", s.debugPlayState())
    }

    @Test fun wallR5_musicStopKeepsVisualRestoreTask() = withPlayer { s, backend, _ ->
        s.adopt(); runCurrent(); startCachedMusic(s)
        s.receive("stop")
        assertEquals("idle", s.debugPlayState())
        s.receive("set_runtime_mode", jsonObj { put("mode", "visual"); put("request_id", "watch") })
        runCurrent()
        assertEquals(s.downloads().readyPath("p-first")!!.absolutePath, backend.sources.last())
        assertEquals("playing", s.debugPlayState())
    }

    @Test fun wallR5_sameMusicRevisionIgnoresRequestId() = withPlayer { s, _, link ->
        val id = (get(s, "settings") as Settings).deviceId
        fun submit(request: String, shuffle: Boolean) {
            s.receive("music_playlist", jsonObj {
                put("device_id", id); put("request_id", request)
                put("playlist_id", "m"); put("revision", 7); put("shuffle", shuffle); put("items", Json.Arr(emptyList()))
            })
        }
        submit("first", true); submit("retry", true); submit("conflict", false)
        val results = link.sent.filter { it.first == "music_playlist_result" }.map { it.second }
        assertEquals(listOf(true, true, false), results.map { it["ok"].asBoolOrNull() })
        assertEquals("retry", results[1]["request_id"].asString())
        assertEquals("revision_conflict", results.last()["error"].asString())
    }

    @Test fun wallR5_cacheStatusCannotClaimMissingFileReady() = withPlayer { s, _, _ ->
        s.adopt(); runCurrent()
        assertTrue(s.downloads().readyPath("p-first")!!.delete())
        val cache = call(s, "cacheJson") as Json
        assertEquals("ready", cache["p-second"].asString())
        assertNotEquals("ready", cache["p-first"].asString())
    }

    @Test fun wallR5_summaryCountsSharedBytesOnlyOnce() = withPlayer { s, _, _ ->
        val bytes = "data".toByteArray()
        val sha = java.security.MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
        val frame = jsonObj {
            put("playlist_id", "p"); put("push_id", "push-p")
            put("items", jsonArr(listOf("a", "b").map { id -> jsonObj {
                put("item_id", id); put("type", "video"); put("url", "unused"); put("sha256", sha)
            } }))
        }
        s.downloads().localPath(Playlist.fromJson(frame)!!.items.first()).writeBytes(bytes)
        s.receive("playlist", frame); runCurrent()
        val summary = call(s, "cacheSummaryJson") as Json
        assertEquals(2, summary["ready_items"].asIntOrNull())
        assertEquals(bytes.size.toLong(), summary["total_bytes"].asLongOrNull())
    }

    @Test fun wallR2_barrierFetchesBothSidesAndPrimesOnlyStartIndex() = withPlayer { s, backend, link ->
        val server = okhttp3.mockwebserver.MockWebServer()
        // Downloader stripes blob locks. Only one request must enter before we release the server.
        val requested = java.util.concurrent.CountDownLatch(1)
        val release = java.util.concurrent.CountDownLatch(1)
        server.setDispatcher(object : okhttp3.mockwebserver.Dispatcher() {
            override fun dispatch(request: okhttp3.mockwebserver.RecordedRequest): okhttp3.mockwebserver.MockResponse {
                requested.countDown()
                release.await(10, java.util.concurrent.TimeUnit.SECONDS)
                return okhttp3.mockwebserver.MockResponse().setBody("data")
            }
        })
        server.start()
        try {
            val sha = java.security.MessageDigest.getInstance("SHA-256").digest("data".toByteArray())
                .joinToString("") { "%02x".format(it) }
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","push_id":"push-p","items":[
                {"item_id":"head","type":"video","url":"${server.url("/head")}","size":4},
                {"item_id":"start","type":"video","url":"unused","size":4},
                {"item_id":"tail","type":"video","url":"${server.url("/tail")}","size":4,"sha256":"$sha"}]}"""))!!
            // Restore via the real persisted definition. No earlier playlist push can warm this batch.
            s.store().storePlaylist(pl)
            val d = s.downloads()
            val start = d.localPath(pl.items[1]).apply { writeText("data") }
            d.localPath(pl.items.last()).apply {
                writeText("oops") // correct length, wrong sha
                assertTrue(setLastModified(System.currentTimeMillis() - 60000L))
            }
            s.receive("prepare", command(prepare = true, index = 1, barrier = true))
            runCurrent()
            assertTrue("ready escaped before other items were verified", link.sent.isEmpty())
            assertTrue("no prefetch started", requested.await(5, java.util.concurrent.TimeUnit.SECONDS))
            release.countDown()
            val deadline = System.nanoTime() + 5_000_000_000L
            while (pl.items.any { !d.isReady(it.itemId) } && System.nanoTime() < deadline) Thread.sleep(5)
            assertTrue("incomplete cache ${d.cacheStatus()}", pl.items.all { d.isReady(it.itemId) })
            assertEquals("data", d.readyPath("head")!!.readText())
            assertEquals("data", d.readyPath("tail")!!.readText())
            assertEquals(2, server.requestCount)
            advanceUntilIdle()
            assertEquals(true, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(true, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
            assertEquals(listOf(start.absolutePath), backend.sources)
        } finally { release.countDown(); server.shutdown() }
    }

    @Test fun wallR2_imageBarrierRejectsUnavailableLaterItem() = withPlayer { s, backend, link ->
        val server = okhttp3.mockwebserver.MockWebServer()
        server.start()
        try {
            server.enqueue(okhttp3.mockwebserver.MockResponse().setResponseCode(404))
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","push_id":"push-p","items":[
                {"item_id":"start","type":"image","url":"unused","size":4},
                {"item_id":"tail","type":"video","url":"${server.url("/missing")}","size":4}]}"""))!!
            s.store().storePlaylist(pl)
            s.downloads().localPath(pl.items.first()).writeText("data")
            s.receive("prepare", command(prepare = true, barrier = true))
            advanceUntilIdle()
            assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(false, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
            assertTrue(backend.sources.isEmpty())
            prepare(s, "without-barrier") // ordinary image prepare still needs only the start item
        } finally { server.shutdown() }
    }

    @Test fun wallR2_barrierRechecksTailAfterDecoderWait() = withPlayer { s, backend, link ->
        backend.decoderState = "preparing"
        s.adopt(); runCurrent(); link.sent.clear()
        s.receive("prepare", command(prepare = true, barrier = true)); runCurrent()
        assertTrue(link.sent.isEmpty())
        assertEquals(1, backend.sources.size)
        s.downloads().readyPath("p-second")!!.writeText("x")
        backend.decoderState = "ready"
        advanceUntilIdle()
        assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
        assertEquals(false, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
        s.receive("play_at", command()); runCurrent()
        assertEquals(0, backend.plays)
    }

    @Test fun wallR2_earlyPlayCannotCancelDecoderWait() = withPlayer { s, backend, link ->
        backend.decoderState = "preparing"
        s.adopt(); runCurrent(); link.sent.clear()
        s.receive("prepare", command(prepare = true)); runCurrent()
        assertEquals(1, backend.sources.size)
        assertTrue(link.sent.isEmpty())
        s.receive("play_at", command()); runCurrent()
        assertEquals("play_at bypassed readiness", 0, backend.plays)
        backend.decoderState = "ready"; advanceUntilIdle()
        assertEquals(true, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        assertEquals(1, backend.sources.size)
    }

    @Test fun wallR2_repeatedPlayCannotReuseConsumedSession() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        s.receive("play_at", command()); runCurrent()
        assertEquals("one prepare allowed two starts", 1, backend.plays)
        assertEquals(1, backend.sources.size)
    }

    @Test fun wallR2_sameTransportNewWelcomeRetiresPriorHandshake() = withPlayer { s, backend, link ->
        s.receive("welcome"); s.adopt(); prepare(s)
        // BrokerClient reopens its socket in place, without a settings rebuild.
        s.receive("welcome"); s.receive("play_at", command()); runCurrent()
        assertSame(link, get(s, "link"))
        assertEquals("reconnected link kept stale prepare", 0, backend.plays)
        prepare(s, "fresh")
        s.receive("play_at", command("fresh")); runCurrent()
        assertEquals(1, backend.plays)
    }

    @Test fun wallR2_oldSessionCannotConsumeNewPrimeOrMoveLastTask() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s, "old"); prepare(s, "new")
        val before = s.store().getLastTask()
        s.receive("play_at", command("old")); runCurrent()
        assertEquals("old session consumed the new prime", 0, backend.plays)
        assertEquals(before, s.store().getLastTask())
        s.receive("play_at", command("new")); runCurrent()
        assertEquals(1, backend.plays)
        assertEquals(2, backend.sources.size)
        assertEquals(321L, s.store().getLastTask()!!.seekMs)
    }

    @Test fun wallR2_prepareOnlyP2pIdentityRejectsWrongSession() = withPlayer { s, backend, _ ->
        s.adopt()
        s.receive("prepare", Json.Obj(command(prepare = true).entries - "sync_session_id")); runCurrent()
        s.receive("play_at", command("wrong")); runCurrent()
        assertEquals(0, backend.plays)
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        assertEquals(1, backend.sources.size)
    }

    @Test fun wallR2_wrongPushOrIndexLeavesAcceptedStartIntact() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        val before = s.store().getLastTask()
        s.receive("play_at", Json.Obj(command().entries + ("push_id" to Json.Str("old-push")))); runCurrent()
        s.receive("play_at", command(index = 1)); runCurrent()
        assertEquals(0, backend.plays)
        assertEquals(before, s.store().getLastTask())
        s.receive("play_at", command()); runCurrent()
        assertEquals(1, backend.plays)
        assertEquals(1, backend.sources.size)
    }

    @Test fun wallR2_legacyPrepareIdAcceptsOneUnlabelledPlay() = withPlayer { s, backend, _ ->
        s.adopt()
        s.receive("prepare", Json.Obj(command(prepare = true).entries - "sync_session_id")); runCurrent()
        s.receive("play_at", command(null)); runCurrent()
        assertEquals("pre-session-id protocol must still start", 1, backend.plays)
        s.receive("play_at", command(null)); runCurrent()
        assertEquals("legacy prepare already consumed", 1, backend.plays)
    }

    @Test fun wallR2_legacyPlayRequiresLiveLegacyPrepare() = withPlayer { s, backend, _ ->
        s.adopt()
        s.receive("prepare", command(null, prepare = true)); runCurrent()
        s.receive("play_at", command(null)); runCurrent()
        assertEquals(1, backend.plays)
        s.receive("stop"); s.receive("play_at", command(null)); runCurrent()
        assertEquals("legacy frame outlived stop", 1, backend.plays)
        assertNull(s.store().getLastTask())
        assertEquals("idle", s.debugPlayState())
    }

    @Test fun wallR2_directIndependentPlayWorksButCannotReplayAfterStop() = withPlayer { s, backend, _ ->
        s.adopt(sync = false); runCurrent()
        s.receive("play_at", command("direct")); runCurrent()
        assertEquals("sync=false needs no prepare", 1, backend.plays)
        s.receive("stop"); s.receive("play_at", command("direct")); runCurrent()
        assertEquals(1, backend.plays)
        assertNull(s.store().getLastTask())
        s.adopt("fresh", sync = false); runCurrent()
        s.receive("play_at", command(null, pid = "fresh")); runCurrent()
        assertEquals("legacy direct start on fresh push", 2, backend.plays)
    }

    @Test fun wallR2_stopRetiresUnconsumedReady() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("stop"); s.receive("play_at", command()); runCurrent()
        assertNull("stale play_at restored stopped task", s.store().getLastTask())
        assertEquals(0, backend.plays)
        assertEquals("idle", s.debugPlayState())
        prepare(s, "fresh")
        s.receive("play_at", command("fresh")); runCurrent()
        assertEquals(1, backend.plays)
    }

    @Test fun wallR2_replacementCannotBeUndoneFromRecentPlaylists() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.adopt("replacement"); runCurrent()
        assertNotNull(s.store().loadPlaylist("p"))
        val before = s.store().getLastTask()
        s.receive("play_at", command()); runCurrent()
        assertEquals(before, s.store().getLastTask())
        assertEquals("replacement-first", s.currentItemForDebug()?.itemId)
        assertEquals(0, backend.plays)
    }

    @Test fun wallR2_clearRetiresHistoricalPlayAt() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.adopt("replacement"); runCurrent()
        s.receive("playlist", jsonObj { put("playlist_id", "replacement"); put("items", Json.Arr(emptyList())) })
        assertNotNull(s.store().loadPlaylist("p"))
        assertNull(s.currentItemForDebug())
        s.receive("play_at", command()); runCurrent()
        assertNull("cleared wall was resurrected from disk", s.store().getLastTask())
        assertNull(s.currentItemForDebug())
        assertEquals(0, backend.plays)
    }

    @Test fun wallR2_nextRetiresUnconsumedReady() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.receive("next"); runCurrent()
        assertEquals("p-second", s.currentItemForDebug()?.itemId)
        val afterNext = s.store().getLastTask()
        s.receive("play_at", command()); runCurrent()
        assertEquals(afterNext, s.store().getLastTask())
        assertEquals("p-second", s.currentItemForDebug()?.itemId)
        assertEquals(0, backend.plays)
    }

    @Test fun wallR2_nextCancelsQueuedStart() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        s.receive("play_at", command()); s.receive("next"); runCurrent()
        assertEquals(0, backend.plays)
        assertEquals("p-second", s.currentItemForDebug()?.itemId)
        assertEquals(1, s.store().getLastTask()!!.index)
        assertEquals(s.downloads().readyPath("p-second")!!.absolutePath, backend.sources.last())
    }

    @Test fun wallR2_stopAtFinalWaitCannotRestartDecoder() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        var armed = false
        // The actual scheduled job is running. Cancel synchronously at the last backend call
        // before awaitLocal, with no delay/suspension left to deliver cancellation.
        backend.onArm = { armed = true; s.receive("stop") }
        s.receive("play_at", command(at = System.currentTimeMillis() + 40)); runCurrent()
        assertTrue("scheduled job was never armed", armed)
        assertEquals("cancelled job started the decoder", 0, backend.plays)
        assertEquals("idle", s.debugPlayState())
        assertNull(s.store().getLastTask())
    }

    @Test fun wallR2_reconnectRetiresReadyAndRejectsOldCallback() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s); s.reconnect()
        val before = s.store().getLastTask()
        s.receive("play_at", command()); runCurrent()
        assertEquals("successor accepted old ready", 0, backend.plays)
        assertEquals(before, s.store().getLastTask())
        prepare(s, "fresh")
        s.receive("play_at", command("fresh"), generation = 0L); runCurrent()
        assertEquals("old callback entered a replacement transport", 0, backend.plays)
        s.receive("play_at", command("fresh")); runCurrent()
        assertEquals(1, backend.plays)
    }

    @Test fun wallR2_reconnectCancelsArmedStartBeforePersistence() = withPlayer { s, backend, _ ->
        s.adopt(); prepare(s)
        val before = s.store().getLastTask()
        var armed = false
        backend.onArm = { armed = true }
        s.receive("play_at", command(at = System.currentTimeMillis() + 60000)); runCurrent()
        assertTrue(armed)
        val job = (get(s, "scheduledStart") as java.util.concurrent.atomic.AtomicReference<*>).get() as kotlinx.coroutines.Job
        try {
            s.reconnect()
            assertEquals("cancelled start overwrote the resumable task", before, s.store().getLastTask())
            assertTrue("rebuild left a start pending", job.isCancelled)
            assertEquals(0, backend.plays)
        } finally { job.cancel() } // Bound even the broken baseline, whose target clock is real.
    }

    @Test fun wallR2_rebuildCannotRoutePendingReplyToSuccessor() = withPlayer { s, backend, old ->
        backend.decoderState = "preparing"
        s.adopt(); runCurrent(); old.sent.clear()
        s.receive("prepare", command(prepare = true)); runCurrent()
        assertEquals(1, backend.sources.size)
        assertTrue(old.sent.isEmpty())
        val replacement = s.reconnect()
        backend.decoderState = "ready"; advanceUntilIdle()
        assertTrue("late ready or ack leaked across rebuild", replacement.sent.isEmpty())
        assertTrue(old.sent.isEmpty())
        prepare(s, "fresh")
        assertEquals("msg-prepare-fresh", replacement.sent.single { it.first == "ack" }.second["ack_of"].asString())
    }

    @Test fun wallR2_reconnectDiscardsParkedPrepare() = withPlayer { s, backend, _ ->
        s.receive("prepare", command(prepare = true)); runCurrent()
        val replacement = s.reconnect()
        s.adopt(); advanceUntilIdle()
        assertTrue("old prepare was adopted by the new connection", backend.sources.isEmpty())
        assertFalse(replacement.sent.any { it.first == "ready" || it.second["ack_of"].asString() == "msg-prepare-s" })
    }

    @Test fun wallOpt_cachedVideoWaitsForDecoderAndPlayAtReusesPrime() = runTest {
        val (s, _, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            val backend = Backend().apply { decoderState = "buffering" }
            controller(backend)
            val payload = prepareVideo(s)
            runCurrent()
            assertEquals(1, backend.sources.size)
            assertTrue("prepare replied while decoder was buffering", link.sent.isEmpty())
            backend.decoderState = "ready"
            advanceTimeBy(250); runCurrent()
            val ready = link.sent.single { it.first == "ready" }.second
            assertEquals("sync", ready["prepare_id"].asString())
            assertEquals("g", ready["group_id"].asString())
            assertEquals(true, ready["ready"].asBoolOrNull())
            val ack = link.sent.single { it.first == "ack" }.second
            assertEquals("msg-sync", ack["ack_of"].asString())
            assertEquals(true, ack["ok"].asBoolOrNull())
            call(s, "hPlayAt", payload)
            runCurrent()
            assertEquals(1, backend.plays)
            assertEquals("play_at discarded the primed decoder", 1, backend.sources.size)
        } finally { Dispatchers.resetMain(); close(s) }
    }

    @Test fun wallOpt_unfinishedSeekTimesOutOnce() = runTest {
        val (s, _, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            val backend = Backend().apply { decoderState = "seeking" }
            controller(backend)
            prepareVideo(s)
            advanceTimeBy(2999); runCurrent()
            assertTrue("a pending seek is not ready", link.sent.isEmpty())
            advanceTimeBy(1); runCurrent()
            backend.decoderState = "prepared"
            advanceUntilIdle()
            assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(false, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
        } finally { Dispatchers.resetMain(); close(s) }
    }

    @Test fun wallOpt_replacedControllerCannotCertifyItsOwnSuccessor() = runTest {
        val (s, _, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            val old = Backend().apply { decoderState = "preparing" }
            controller(old)
            prepareVideo(s); runCurrent()
            assertEquals(1, old.sources.size)
            val replacement = Backend()
            controller(replacement)
            old.decoderState = "prepared"
            advanceUntilIdle()
            assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertTrue(replacement.sources.isEmpty())
        } finally { Dispatchers.resetMain(); close(s) }
    }

    @Test fun wallOpt_missingControllerCannotAckCachedVideo() = runTest {
        val (s, _, link) = fixture(this)
        try {
            prepareVideo(s)
            advanceUntilIdle()
            assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(false, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
        } finally { close(s) }
    }

    @Test fun wallOpt_cacheBarrierRequiresDecoderAndReportsFailure() = runTest {
        val (s, settings, link) = fixture(this)
        val server = okhttp3.mockwebserver.MockWebServer()
        server.start()
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            settings.cacheMaxBytes = 0L
            server.enqueue(okhttp3.mockwebserver.MockResponse().setBody("data"))
            val backend = Backend().apply { decoderState = "preparing" }
            controller(backend)
            prepareVideo(s, cached = false, url = server.url("/v").toString())
            val downloader = get(s, "downloader") as Downloader
            val deadline = System.nanoTime() + 5_000_000_000L
            while (!downloader.isReady("v") && System.nanoTime() < deadline) Thread.sleep(5)
            assertTrue("fixture download did not finish", downloader.isReady("v"))
            runCurrent()
            assertEquals(1, backend.sources.size)
            assertTrue("cache completion is too early", link.sent.isEmpty())
            backend.fail()
            advanceUntilIdle()
            assertEquals(false, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(false, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
        } finally { Dispatchers.resetMain(); close(s); server.shutdown() }
    }

    @Test fun wallOpt_supersededAndStoppedPrepareCannotReplyLate() = runTest {
        val (s, _, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            val backend = Backend().apply { decoderState = "preparing" }
            controller(backend)
            prepareVideo(s, "old"); runCurrent()
            prepareVideo(s, "new"); runCurrent()
            assertEquals(2, backend.sources.size)
            call(s, "hStop", jsonObj {})
            backend.decoderState = "prepared"
            advanceUntilIdle()
            assertTrue("cancelled prepare acknowledged", link.sent.isEmpty())
            assertEquals("idle", s.debugPlayState())
        } finally { Dispatchers.resetMain(); close(s) }
    }

    @Test fun wallOpt_parkedPrepareAcknowledgesOriginalMessageOnlyAfterAdoption() = runTest {
        val (s, settings, link) = fixture(this)
        Dispatchers.setMain(StandardTestDispatcher(testScheduler))
        try {
            settings.cacheMaxBytes = 0L
            val backend = Backend().apply { decoderState = "preparing" }
            controller(backend)
            val payload = jsonObj {
                put("playlist_id", "p"); put("push_id", "push"); put("prepare_id", "delayed")
            }
            val env = Envelope.Parsed(1, "prepare", "original", 1L, "broker", "player", "", payload, payload)
            call(s, "onBrokerMessage", "prepare", payload, env, 0L)
            runCurrent()
            assertTrue("parked command acknowledged before playlist", link.sent.isEmpty())
            val pl = Playlist.fromJson(Json.parse("""{"playlist_id":"p","push_id":"push","items":[
                {"item_id":"v","type":"video","url":"unused","size":4}]}"""))!!
            (get(s, "downloader") as Downloader).localPath(pl.items.single()).writeBytes(byteArrayOf(1,2,3,4))
            call(s, "hPlaylist", pl.raw); runCurrent()
            assertTrue(link.sent.isEmpty())
            assertEquals(1, backend.sources.size)
            backend.decoderState = "prepared"
            advanceUntilIdle()
            assertEquals("original", link.sent.single { it.first == "ack" }.second["ack_of"].asString())
            val ready = link.sent.single { it.first == "ready" }.second
            assertEquals("delayed", ready["prepare_id"].asString())
            assertEquals(true, ready["ready"].asBoolOrNull())
        } finally { Dispatchers.resetMain(); close(s) }
    }

    @Test fun wallOpt_imagePrepareKeepsCacheOnlyPath() = runTest {
        val (s, _, link) = fixture(this)
        try {
            prepareVideo(s, type = "image"); runCurrent()
            assertEquals(true, link.sent.single { it.first == "ready" }.second["ready"].asBoolOrNull())
            assertEquals(true, link.sent.single { it.first == "ack" }.second["ok"].asBoolOrNull())
        } finally { close(s) }
    }

    @Test fun wallOpt_localResetRetiresMatchingMigrationOwner() {
        val storage = Storage()
        val service = Settings(storage)
        val activity = Settings(storage)
        service.commitTransport(TransportSelector.Intent.BROKER, "old.invalid", 8770, false)
        val (previous, owner) = service.beginTransport(TransportSelector.Intent.AUTO, "", 8770, false)
        activity.resetConnection() // same endpoint and mode, new operator decision
        assertFalse(service.rollbackTransport(owner, previous))
        assertEquals(TransportSelector.Intent.AUTO, service.transportIntent)
        assertFalse(service.isConfigured)
        assertFalse(service.hasBroker)
    }

    @Test fun wallOpt_settingsRestartReplacesOnlyTheLiveTransport() = runTest {
        val (s, settings, old) = fixture(this)
        try {
            set(s, "started", true)
            set(s, "transportLoopsStarted", true)
            set(s, "playState", "playing")
            val next = Link()
            val starts = mutableListOf<Pair<Long, String>>()
            val select: suspend (Long) -> Unit = { generation ->
                starts.add(generation to settings.brokerHost)
                set(s, "link", next)
            }
            // Only replace the network edge. The released service returns before it gets there.
            if (s.javaClass.declaredFields.any { it.name == "startTransport" }) set(s, "startTransport", select)
            settings.commitTransport(TransportSelector.Intent.BROKER, "new.invalid", 8770, false)
            call(s, "startSubsystems")
            runCurrent()
            assertEquals("settings request left old route connected", 1, old.stops)
            assertEquals(listOf(1L to "new.invalid"), starts)
            assertSame(next, get(s, "link"))
            assertEquals("playing", s.debugPlayState())
            assertTrue(coroutineContext.job.children.none())
            settings.resetConnection()
            call(s, "startSubsystems"); runCurrent()
            assertEquals(1, next.stops)
            assertEquals(2L to "", starts.last())
            assertEquals(TransportSelector.Intent.AUTO, settings.transportIntent)
        } finally { close(s) }
    }

    @Test fun wallOpt_stopSilencesLateMusicErrorAndCompletion() = runTest {
        val (s, settings, _) = fixture(this)
        try {
            val pl = music(8)
            settings.cacheMaxBytes = 0L
            set(s, "musicPlaylist", pl)
            (get(s, "runtimeModeState") as PlaybackModeState).setMode(PlaybackMode.MUSIC)
            (get(s, "downloader") as Downloader).localPath(pl.items.single()).writeBytes(byteArrayOf(1,2,3,4))
            val backend = Backend()
            controller(backend)
            call(s, "wireController")
            invokeSuspend(s, "resumeLast")
            val lateEnd = backend.onEnded!!
            call(s, "hStop", jsonObj {})
            backend.fail()
            lateEnd()
            coroutineContext.job.children.toList().joinAll()
            assertEquals("idle", s.debugPlayState())
            assertEquals(1, backend.sources.size)
            assertEquals(emptySet<String>(), get(s, "musicFailures"))
        } finally { close(s) }
    }

    @Test fun wallOpt_stopRevokesQueuedMusicAndUiRestore() = runTest {
        val (s, settings, _) = fixture(this)
        try {
            val pl = music(8)
            settings.cacheMaxBytes = 0L
            set(s, "musicPlaylist", pl)
            (get(s, "runtimeModeState") as PlaybackModeState).setMode(PlaybackMode.MUSIC)
            (get(s, "downloader") as Downloader).localPath(pl.items.single()).writeBytes(byteArrayOf(1,2,3,4))
            val backend = Backend()
            controller(backend)
            s.onPlayerUiReady()
            call(s, "hAdvance", jsonObj {}, 1)
            call(s, "hStop", jsonObj {})
            coroutineContext.job.children.toList().joinAll()
            assertEquals("stop must win over both queued loads", emptyList<String>(), backend.sources)
            assertEquals("idle", s.debugPlayState())
            assertEquals(0L, get(s, "musicPlayCount"))
            call(s, "hAdvance", jsonObj {}, 1)
            coroutineContext.job.children.toList().joinAll()
            assertEquals("explicit next must still work", 1, backend.sources.size)
            val lateEnd = backend.onEnded!!
            call(s, "hStop", jsonObj {})
            lateEnd()
            coroutineContext.job.children.toList().joinAll()
            assertEquals(1, backend.sources.size)
            assertEquals("idle", s.debugPlayState())
        } finally { close(s) }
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
