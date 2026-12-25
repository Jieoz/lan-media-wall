package com.jieoz.lanmediawall.player.cache

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Call
import android.util.Log
import java.io.File
import java.security.MessageDigest
import java.util.ArrayDeque
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.min
import kotlin.random.Random

/**
 * Pure Range-resume math (protocol_spec §6) — extracted so it is unit-testable
 * without any network. Mirrors windows_player/downloader.py exactly.
 */
object RangeMath {
    /** Header to resume from [existingBytes]; null when starting fresh. */
    fun rangeHeader(existingBytes: Long): String? =
        if (existingBytes <= 0) null else "bytes=$existingBytes-"

    /** Integer 0–100 progress. Unknown total → 0 until done is signalled. */
    fun percent(downloaded: Long, total: Long?): Int {
        if (total == null || total <= 0) return 0
        return (downloaded * 100 / total).toInt().coerceIn(0, 100)
    }

    /**
     * Resolve full object size from a (possibly partial) response.
     *  - 206 + Content-Range "bytes a-b/TOTAL" → TOTAL authoritative
     *  - 206 + only Content-Length L → existing + L
     *  - 200 (server ignored Range) → Content-Length is the whole object
     */
    fun expectedTotal(
        existingBytes: Long, status: Int,
        contentLength: Long?, contentRangeTotal: Long?,
    ): Long? {
        if (status == 206) {
            if (contentRangeTotal != null) return contentRangeTotal
            if (contentLength != null) return existingBytes + contentLength
            return null
        }
        return contentLength
    }

    /** Parse TOTAL out of a Content-Range header: 'bytes 0-99/12345'. */
    fun parseContentRangeTotal(value: String?): Long? {
        if (value.isNullOrEmpty()) return null
        return try {
            val tail = value.substringAfterLast('/').trim()
            if (tail == "*") null else tail.toLong()
        } catch (e: Exception) {
            null
        }
    }
}

/** One cached item's state, rendered to the §5.1 status.cache string form. */
class CacheEntry(val itemId: String) {
    @Volatile var state: String = "pending" // pending|downloading|verifying|ready|error
    @Volatile var progress: Int = 0
    @Volatile var error: String = ""
    @Volatile var path: File? = null

    fun statusValue(): String = when (state) {
        "ready" -> "ready"
        // §6.4 truthfulness (E0001): the last chunk makes progress hit 100 while
        // still downloading (verify + atomic publish come after), so the
        // DOWNLOADING projection is capped at 99. 100 appears only as "ready",
        // after sha256 verify + atomic rename — never before completion.
        "downloading" -> "downloading:${if (progress >= 100) 99 else maxOf(0, progress)}%"
        "verifying" -> "verifying"
        "retrying" -> "retrying"
        "error" -> if (error.isNotEmpty()) "error:$error" else "error"
        else -> state
    }
}

/**
 * Background, resumable media downloader + sha256 verifier + cache map
 * (protocol_spec §6). Mirrors windows_player/downloader.py:
 *
 *   - partial downloads land in `<name>.part`, resumed via `Range: bytes=N-`;
 *   - on completion sha256 is verified (when the item provides it) and the file
 *     is atomically renamed into place;
 *   - cache state is exposed in the exact shape status.cache wants.
 *
 * Files are content-addressed by sha256 when available (identical media
 * de-dupes), else by item_id + extension.
 */
class Downloader(
    private val cacheDir: File,
    private val onChange: (() -> Unit)? = null,
    private val chunkSize: Int = 256 * 1024,
    timeoutSeconds: Long = 30,
    private val retryBaseDelayMs: Long = 1_000L,
    private val retryMaxDelayMs: Long = 30_000L,
    private val retryJitterMs: Long = 250L,
    private val maxRetryAttempts: Int = 5,
    /** Injectable real Call factory used by deterministic concurrency fixtures. */
    private val callFactory: Call.Factory? = null,
    /**
     * Diagnostic sink → PlayerService.logEvent so cache-path decisions land in
     * the **exported** player.log, not logcat. The last black-screen regression
     * was undiagnosable because download/verify/restore events only went to
     * `Log.w/i` (logcat), which the 4.4 boxes truncate. Prefixed `dl ` service-side.
     */
    private val logSink: ((String) -> Unit)? = null,
) {
    private val entries = ConcurrentHashMap<String, CacheEntry>()
    private val inFlight = ConcurrentHashMap<String, Long>()
    private val activeCalls = ConcurrentHashMap<Long, Call>()
    private val generation = AtomicLong(0L)

    private fun log(msg: String) { logSink?.invoke(msg) }

    /** §6 cache quota. 0 = unlimited (never evict). Set by the service from
     *  Settings.cacheMaxBytes. The *effective* cap also factors free disk. */
    @Volatile private var quotaMaxBytes: Long = 0L

    /** Absolute paths that back the current playlist — NEVER evicted (§11). */
    @Volatile private var protectedPaths: Set<String> = emptySet()
    private val protectionLock = Any()

    /**
     * §6.5 SHA 复算备忘录。键是**文件身份**(绝对路径 + 长度 + mtime),值是已校验通过
     * 的 sha256。
     *
     * 为什么需要它:`ensureEntryAndStart` / `restoreReadyFromDisk` 都必须在把磁盘上的
     * 文件标成 ready 之前校验 sha256(B2 黑屏根因:只比 size 会把截断文件当可播)。这个
     * 校验本身是对的,不能去掉。但它此前**每次都重算** —— 保存一次 96 首的音乐列表就要把
     * 96 个文件整体读一遍算哈希,在接收线程上同步跑,控制端因此卡十几秒。
     *
     * 文件身份变了(长度或 mtime 变化)备忘录自动失效,所以"文件在背后被改坏"这一情形
     * 仍会被重新校验 —— 安全性不靠信任,靠身份。备忘录有界,防长期运行膨胀。
     */
    private val shaVerified = object : LinkedHashMap<String, String>(16, 0.75f, true) {
        override fun removeEldestEntry(
            eldest: MutableMap.MutableEntry<String, String>?
        ): Boolean = size > SHA_MEMO_MAX
    }

    /** 文件身份:内容变了 mtime/length 必变,备忘录随之失效。 */
    private fun fileIdentity(f: File): String? = try {
        if (!f.exists()) null else "${f.absolutePath}|${f.length()}|${f.lastModified()}"
    } catch (_: Exception) { null }

    /**
     * 校验磁盘文件的 sha256,命中备忘录时不重算。
     *
     * **绝不能在持有 [this] 监视器时调用** —— 哈希是整文件 IO,把它放在锁里会让
     * 所有 cacheStatus/prefetch 调用方一起阻塞。
     */
    private fun sha256Verified(target: File, expectedSha: String): Boolean? {
        val identity = fileIdentity(target) ?: return null
        synchronized(shaVerified) {
            shaVerified[identity]?.let { return it.equals(expectedSha, ignoreCase = true) }
        }
        val actual = try { sha256File(target) } catch (_: Exception) { return null }
        synchronized(shaVerified) { shaVerified[identity] = actual }
        return actual.equals(expectedSha, ignoreCase = true)
    }
    /** 下载路径刚校验过的文件直接登记,省掉后续列表变更时的重算。 */
    private fun rememberVerified(target: File, sha: String) {
        val identity = fileIdentity(target) ?: return
        synchronized(shaVerified) { shaVerified[identity] = sha }
    }
    private val pool = BoundedDownloadExecutor(
        maxConcurrent = MAX_CONCURRENT_DOWNLOADS,
        maxQueued = MAX_QUEUED_DOWNLOADS,
    )

    /** §6.2 池子塞不下时的待办清单(纯数据,不持有闭包)——见 [enqueue]。 */
    private class BacklogItem(
        val item: MediaItem,
        val token: Long,
        val priority: DownloadPriority,
    )
    private val backlog = ArrayDeque<BacklogItem>()

    @Volatile private var stopped = false

    private val client = OkHttpClient.Builder()
        .callTimeout(0, TimeUnit.SECONDS) // long downloads; rely on read timeout
        .connectTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .readTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .build()

    init {
        cacheDir.mkdirs()
    }

    /** Keep existing safe cache names; encode unsafe legacy IDs without using them as paths. */
    fun localPath(item: MediaItem): File {
        val name = item.name ?: item.itemId
        val suffix = name.substringAfterLast('.', "")
        val ext = suffix.takeIf { it.matches(Regex("[A-Za-z0-9]{1,16}")) } ?: "bin"
        val sha = item.sha256
        require(sha == null || sha.matches(Regex("[A-Fa-f0-9]{64}"))) { "invalid media sha256" }
        val stem = sha ?: item.itemId.takeIf {
            it.matches(Regex("[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}")) && it != "." && it != ".."
        } ?: ("id-" + MessageDigest.getInstance("SHA-256").digest(item.itemId.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) })
        return File(cacheDir, "$stem.$ext").also { require(ownsPath(it)) { "unsafe media path" } }
    }

    // Bounded path locks: aliases share the entire validation/write/publication transaction.
    // tryLock on the admission path keeps prefetch nonblocking while a worker owns a blob.
    private val blobLocks = Array(64) { java.util.concurrent.locks.ReentrantLock() }
    private fun blobLock(target: File) = blobLocks[(target.canonicalPath.hashCode() and Int.MAX_VALUE) % blobLocks.size]
    private fun checkedPart(target: File): File = File(target.parentFile, target.name + ".part").also {
        require(ownsPath(target) && ownsPath(it)) { "unsafe media path" }
    }

    fun cacheStatus(): Map<String, String> =
        entries.mapValues { (id, entry) ->
            val status = entry.statusValue()
            // Cache storage can be reclaimed independently of our in-memory index.
            // Use the same cheap path check as playback; never hash on a heartbeat.
            if (status == "ready" && readyPath(id) == null) "error:missing-file" else status
        }

    fun isReady(itemId: String): Boolean = readyPath(itemId) != null

    fun readyPath(itemId: String): File? {
        val e = entries[itemId]
        return if (e?.state == "ready") e.path?.takeIf { ownsPath(it) && it.isFile } else null
    }

    /** A ready row alone doesn't prove this version of the item is still on disk. */
    internal fun verifiedPath(item: MediaItem): File? {
        val file = readyPath(item.itemId) ?: return null
        if (file != localPath(item) || !quickOk(file, item)) return null
        val sha = item.sha256
        if (sha != null && sha256Verified(file, sha) != true) return null
        return file.takeIf { readyPath(item.itemId) == it }
    }

    /**
     * §27/§28 cache inventory: item_id -> on-disk path for every READY entry.
     * Mirrors windows_player/downloader.py `ready_paths()`. Pure read of the
     * in-memory index; the LiveCacheBackend uses it to enumerate what is
     * physically present so cleanup plans against the REAL cache, not metadata.
     */
    fun readyPaths(): Map<String, File> {
        val out = LinkedHashMap<String, File>()
        for ((id, e) in entries) {
            val p = e.path
            if (e.state == "ready" && p != null && ownsPath(p) && p.isFile) out[id] = p
        }
        return out
    }

    /** True only for paths canonically contained by this downloader's cache root. */
    fun ownsPath(path: File): Boolean = try {
        val root = cacheDir.canonicalFile
        val candidate = path.canonicalFile
        candidate.path == root.path || candidate.path.startsWith(root.path + File.separator)
    } catch (_: Exception) {
        false
    }

    /** Atomically reject live download targets and remove a READY blob. */
    @Synchronized
    fun deleteReadyPathIfIdle(path: File): Boolean {
        if (!ownsPath(path)) return false
        val target = try { path.canonicalPath } catch (_: Exception) { path.absolutePath }
        for (e in entries.values) {
            val ep = e.path ?: continue
            val same = try { ep.canonicalPath == target } catch (_: Exception) {
                ep.absolutePath == target
            }
            if (same && e.state in setOf("pending", "downloading", "verifying", "retrying")) {
                return false
            }
        }
        return try { path.exists() && deleteUnprotected(path) && !path.exists() } catch (_: Exception) { false }
    }

    /**
     * §27 inflight protection: item_id -> partial path (or null) for entries
     * still being fetched/verified. Their `.part` must never be reclaimed under
     * a delete window (protection reason `inflight`). Mirrors Windows
     * `inflight_paths()`.
     */
    fun inflightPaths(): Map<String, File?> {
        val out = LinkedHashMap<String, File?>()
        for ((id, e) in entries) {
            if (e.state in setOf("pending", "downloading", "verifying", "retrying")) {
                out[id] = e.path
            }
        }
        return out
    }

    /**
     * §27/§28 index prune after a blob is physically deleted, so no cache row
     * keeps pointing at a removed file (dangling-alias bug). Mirrors Windows
     * `prune_entries()`. Delete of the file itself stays with the backend; this
     * only drops the in-memory rows for the given ids.
     */
    fun pruneEntries(itemIds: List<String>) {
        var changed = false
        synchronized(this) {
            for (id in itemIds) {
                if (entries.remove(id) != null) changed = true
                inFlight.remove(id)
            }
        }
        if (changed) notifyChange()
    }

    /**
     * §10/§11 重启恢复:进程重来后 [entries] 是空的(纯内存索引),但媒体文件仍在
     * [cacheDir]。对给定 playlist 的每个 item,按 [localPath] 算出期望文件路径,
     * 若文件已存在且(有 size 时)大小匹配、且没有对应的 `.part` 未完成文件,就在
     * [entries] 里登记为 ready —— 使 [readyPath] 重启后仍能命中磁盘缓存,而不是回退到
     * 早已失效的 `item.url`(黑屏根因)。
     *
     * 纯**读**操作:只 stat 文件、写内存索引,不碰磁盘内容(不违反假闪存防过度写红线)。
     * 活 ready 重新核对文件身份;已在下载中的 item 不动。返回本次新登记的条数。
     */
    fun restoreReadyFromDisk(items: List<MediaItem>): Int {
        var restored = 0
        for (item in items) {
            val itemId = item.itemId
            if (inFlight.containsKey(itemId)) continue
            val target = runCatching { localPath(item) }.getOrNull() ?: continue
            val lock = blobLock(target)
            if (!lock.tryLock()) continue
            try {
            val observed = entries[itemId]
            val part = runCatching { checkedPart(target) }.getOrNull() ?: continue
            synchronized(this) {
                if (!inFlight.containsKey(itemId) && entries[itemId] === observed && observed?.state == "ready") {
                    entries.remove(itemId, observed)
                }
            }
            // 完整文件必须存在、无对应 .part、且大小匹配(有 size 时)才算 ready。
            if (!target.exists() || part.exists()) continue
            val size = item.size
            if (size != null && target.length() != size) {
                log("restore skip=$itemId reason=size-mismatch disk=${target.length()} expect=$size")
                continue
            }
            // B2 根因修复:重启恢复捷径过去只比 size 就标 ready,一个被截断/损坏但
            // 长度恰好相符(或 item 未带 size)的文件会被当作可播 —— ExoPlayer 拿到坏
            // 码流吐 OMX_ErrorStreamCorrupt → 黑屏。带 sha256 的 item 恢复前必须校验;
            // 不符则失效索引回退完整下载,绝不标 ready。size-only 的旧行为仅在 item 没有
            // sha256(无法校验)时保留,并显式记 unverified 供诊断。
            val expectedSha = item.sha256
            if (!expectedSha.isNullOrEmpty()) {
                // §6.5 走备忘录:同一进程内已按文件身份校验过的不再重算(否则每次列表
                // 变更都要把整个列表重新哈希一遍)。身份变了会自动失效并重算。
                val ok = sha256Verified(target, expectedSha)
                if (ok == null) {
                    log("restore skip=$itemId reason=sha-read-fail")
                    continue
                }
                if (!ok) {
                    log("restore reject=$itemId reason=sha256-mismatch → invalidate+refetch")
                    // Recovery is read-only; worker replaces invalid bytes under the blob lock.
                    continue
                }
                log("restore ok=$itemId source=disk sha256=verified size=${target.length()}")
            } else {
                log("restore ok=$itemId source=disk sha256=UNVERIFIED(item has no sha) size=${target.length()}")
            }
            if (markReadyIfStillIdle(itemId, target)) restored++
            } finally { lock.unlock() }
        }
        if (restored > 0) notifyChange()
        return restored
    }

    /** Queue a batch (§6.2). Ready items are skipped; others get a worker. */
    fun prefetch(items: List<MediaItem>) {
        // §6 假闪存红线:拉新内容**之前**先给真实颗粒腾余量,顺序很重要 ——
        //  1) 孤儿回收:删掉不再被任何活跃 playlist 引用的旧媒体(reclaimOrphans
        //     由 service 在收到新 playlist 时先调好,这里只做配额兜底);
        //  2) 配额 LRU:超出保守硬上限的部分按 LRU 删;
        //  3) 写前探针:因为不能信 usableSpace,真写一小块验证闪存还能写 —— 探不过
        //     就判定真实空间已满,跳过这批下载(受保护的当前 playlist 若已缓存则照播,
        //     不缓存也不会因灌爆假容量把盒子写坏)。
        // Protect what the incoming batch will reference so we don't evict a file
        // we're about to (re)use.
        enforceQuota(extraProtected = items.mapNotNull { runCatching { localPath(it).absolutePath }.getOrNull() })
        if (!probeWritable()) {
            Log.w(TAG, "prefetch skipped: write-probe failed (real flash full?) — " +
                "reclaim ran, not writing new media to a fake-capacity volume")
            return
        }
        for (item in items) ensureEntryAndStart(item, DownloadPriority.BACKGROUND)
    }

    /** Current/prepare misses use the foreground lane and promote queued work. */
    fun prefetchForeground(item: MediaItem) {
        enforceQuota(extraProtected = listOfNotNull(runCatching { localPath(item).absolutePath }.getOrNull()))
        if (probeWritable()) ensureEntryAndStart(item, DownloadPriority.FOREGROUND)
    }

    /**
     * §6 假闪存红线:反向验证**真实可写空间**。因为 `usableSpace` 在假容量盒子上是
     * 假的,不能信它放行写入 —— 这里真写一个小测试文件、fsync、读回校验、删除。写失败
     * 或校验不符 → 真实颗粒已满,返回 false 让调用方停止写入。
     *
     * 探针刻意**轻量、低频**(每次 prefetch 批次一次,不是每文件),用完即删,自身
     * 不产生持续写量(防过度写自身红线)。unlimited(quota=0)时跳过探针(operator
     * 明确要求不限,不替他做主)。
     */
    private fun probeWritable(): Boolean {
        if (quotaMaxBytes <= 0L) return true // unlimited: operator opted out
        val probe = File(cacheDir, ".lmw_write_probe")
        return try {
            require(ownsPath(probe)) { "unsafe write-probe path" }
            val payload = ByteArray(PROBE_BYTES) { (it and 0x7f).toByte() }
            java.io.FileOutputStream(probe).use { fos ->
                fos.write(payload)
                fos.flush()
                fos.fd.sync() // force to real颗粒, not just page cache
            }
            // read back + verify a fake-capacity volume didn't silently drop it.
            val readBack = probe.readBytes()
            readBack.size == payload.size && readBack.first() == payload.first() &&
                readBack.last() == payload.last()
        } catch (e: Exception) {
            Log.w(TAG, "write-probe failed: ${e.javaClass.simpleName}")
            false
        } finally {
            try { if (ownsPath(probe)) probe.delete() } catch (_: Exception) {}
        }
    }

    /**
     * §6 主动清理孤儿媒体(新):删掉**不再被任何活跃 playlist 引用**的缓存文件,给
     * 假闪存腾真实余量。由 service 在收到新 playlist/prepare 时、拉新内容之前调用。
     *
     * [referencedPaths] 是所有仍需保留的媒体的绝对路径(当前 + 最近 N 条 playlist +
     * last_task 指向的)。protected 路径、`.part` 在传文件、探针文件永不回收(黑屏红线)。
     * 纯**读+删**,不产生额外写。返回删除的文件数。
     */
    @Synchronized
    fun reclaimOrphans(referencedPaths: Set<String>): Int {
        val protectedNow = HashSet(protectedPaths)
        val onDisk = cacheDir.listFiles()?.filter { ownsPath(it) && it.isFile } ?: return 0
        val files = onDisk.map { f ->
            val abs = f.absolutePath
            val isPart = f.name.endsWith(".part")
            val isProbe = f.name == ".lmw_write_probe"
            CacheEviction.CacheFile(
                id = abs,
                sizeBytes = f.length(),
                lastAccessMs = f.lastModified(),
                // never reclaim: .part in flight, the probe file, protected media.
                protected = isPart || isProbe || protectedNow.contains(abs),
            )
        }
        val orphans = CacheEviction.selectOrphans(files, referencedPaths)
        if (orphans.isEmpty()) return 0
        var deleted = 0
        var freed = 0L
        for (path in orphans) {
            val f = File(path)
            val len = f.length()
            if (ownsPath(f) && deleteUnprotected(f)) {
                deleted++
                freed += len
                val it = entries.entries.iterator()
                while (it.hasNext()) {
                    if (it.next().value.path?.absolutePath == path) it.remove()
                }
            }
        }
        if (deleted > 0) {
            Log.i(TAG, "orphan reclaim: freed ~${freed / (1024 * 1024)}MB " +
                "($deleted/${orphans.size} unreferenced files)")
            notifyChange()
        }
        return deleted
    }

    /**
     * §6 quota configuration. [maxBytes] is the operator cap (0 = unlimited);
     * [protectedFiles] are absolute paths backing the current playlist that
     * must never be evicted. Called by the service on playlist/prepare changes.
     */
    fun configureQuota(maxBytes: Long, protectedFiles: Set<String>) = synchronized(protectionLock) {
        quotaMaxBytes = maxBytes
        protectedPaths = protectedFiles
    }

    // A scan may predate an append or music replacement. Serialize only the
    // final physical-path check and unlink with protection publication.
    private fun deleteUnprotected(file: File): Boolean = synchronized(protectionLock) {
        file.absolutePath !in protectedPaths && file.delete()
    }

    /** Mark a file as just-used so LRU eviction keeps it (updates mtime). */
    fun touch(path: File) {
        try { if (ownsPath(path) && path.exists()) path.setLastModified(System.currentTimeMillis()) }
        catch (_: Exception) {}
    }

    /**
     * §6 LRU eviction pass. Scans the cache dir, computes the effective quota
     * (operator cap ∩ %-of-free-disk), and deletes least-recently-accessed
     * files until under quota — never touching protected paths, in-flight
     * `.part` files, or the current playlist's media. Safe to call often; a
     * no-op when unlimited or already under quota.
     */
    @Synchronized
    fun enforceQuota(extraProtected: List<String> = emptyList()) {
        val cap = quotaMaxBytes
        if (cap <= 0L) return // unlimited
        val protectedNow = HashSet(protectedPaths).apply { addAll(extraProtected) }
        val readyPaths = entries.values.mapNotNull { it.path?.absolutePath }.toHashSet()

        val onDisk = cacheDir.listFiles()?.filter { ownsPath(it) && it.isFile } ?: return
        val currentBytes = onDisk.sumOf { it.length() }
        val usable = try { cacheDir.usableSpace } catch (_: Exception) { Long.MAX_VALUE }
        val quota = CacheEviction.effectiveQuota(
            configuredMaxBytes = cap,
            usableSpaceBytes = usable,
            currentCacheBytes = currentBytes,
        )

        val files = onDisk.map { f ->
            val abs = f.absolutePath
            // Never evict: protected playlist media, or an in-progress .part.
            val isPart = f.name.endsWith(".part")
            val prot = isPart || protectedNow.contains(abs)
            CacheEviction.CacheFile(
                id = abs,
                sizeBytes = f.length(),
                lastAccessMs = f.lastModified(),
                protected = prot,
            )
        }
        val plan = CacheEviction.selectEvictions(files, quota)
        if (plan.evict.isEmpty()) return

        var deleted = 0
        for (path in plan.evict) {
            val f = File(path)
            if (ownsPath(f) && deleteUnprotected(f)) {
                deleted++
                // drop any cache entry pointing at the deleted file so a later
                // prepare re-fetches it instead of trusting a dead path.
                // NB: MutableMap.entries.removeIf is API 24+ — use an explicit
                // iterator so this is safe on API 19 (§6) without desugaring a
                // platform collection method.
                val it = entries.entries.iterator()
                while (it.hasNext()) {
                    if (it.next().value.path?.absolutePath == path) it.remove()
                }
                if (readyPaths.contains(path)) { /* was ready; entry pruned above */ }
            }
        }
        Log.i(TAG, "cache eviction: freed ~${plan.freedBytes / (1024 * 1024)}MB " +
            "(deleted $deleted/${plan.evict.size} files; " +
            "${plan.totalBefore / (1024 * 1024)}MB→${plan.totalAfter / (1024 * 1024)}MB, " +
            "quota=${quota / (1024 * 1024)}MB)")
        notifyChange()
    }

    private fun ensureEntryAndStart(item: MediaItem, priority: DownloadPriority) {
        val itemId = item.itemId
        val target = runCatching { localPath(item) }.getOrElse {
            entries[itemId] = CacheEntry(itemId).apply { state = "error"; error = "unsafe-path" }
            return
        }
        val observed = entries[itemId]

        // §6.5 已在磁盘上的命中判定**放在锁外**。这里过去是在 synchronized(this) 里对整个
        // 文件算 sha256:保存一次 96 首的列表 = 96 次全文件读,压在接收线程上,并且把
        // downloader 的监视器一起占住 —— 现场表现就是"删歌后保存卡很久"。
        // 校验不能省(B2:只比 size 会把截断文件当可播),但可以 ① 不占锁 ② 按文件身份复用
        // 上次结果。
        val alreadyBusy = synchronized(this) {
            if (stopped) {
                entries[itemId] = CacheEntry(itemId).apply { state = "error"; error = "stopped" }
                return
            }
            alreadyScheduled(itemId, priority)
        }
        if (alreadyBusy) return

        val admissionLock = blobLock(target)
        if (admissionLock.tryLock()) try {
        checkedPart(target)
        if (target.isFile && quickOk(target, item)) {
            val expectedSha = item.sha256
            if (expectedSha.isNullOrEmpty()) {
                if (markReadyIfStillIdle(itemId, target)) return
            } else {
                when (sha256Verified(target, expectedSha)) {
                    true -> if (markReadyIfStillIdle(itemId, target)) return
                    false -> {
                        log("prefetch reject=$itemId reason=sha256-mismatch → invalidate+refetch")
                        // Worker replaces invalid bytes under the blob lock.
                    }
                    null -> { /* 读不到/算不出 → 当未缓存,走正常下载 */ }
                }
            }
        }

        } catch (_: IllegalArgumentException) {
            synchronized(this) {
                if (!inFlight.containsKey(itemId) && entries[itemId] === observed) {
                    entries[itemId] = CacheEntry(itemId).apply { state = "error"; error = "unsafe-path" }
                }
            }
            return
        } finally { admissionLock.unlock() }
        val admitted = synchronized(this) {
            if (stopped) {
                entries[itemId] = CacheEntry(itemId).apply { state = "error"; error = "stopped" }
                return
            }
            // 锁外校验期间可能已有别的路径接手了这一项,重新确认后再登记。
            val existing = entries[itemId]
            if (existing !== observed && existing?.state == "ready") return
            if (alreadyScheduled(itemId, priority)) return
            val token = generation.incrementAndGet()
            entries[itemId] = CacheEntry(itemId).apply { path = target }
            inFlight[itemId] = token
            // Publish the token and its real worker (or deferred data) together.
            val work = BacklogItem(item, token, priority)
            when {
                enqueue(work) -> return
                backlog.size >= MAX_BACKLOG_ITEMS -> {
                    inFlight.remove(itemId)
                    entries[itemId] = CacheEntry(itemId).apply { state = "error"; error = "queue-full" }
                    false
                }
                else -> {
                    if (priority == DownloadPriority.FOREGROUND) backlog.addFirst(work) else backlog.addLast(work)
                    true
                }
            }
        }
        notifyChange()
        if (admitted) pumpBacklog()
    }

    /** 把锁外校验过的文件登记成 ready;期间被别的路径接手则不覆盖。 */
    private fun markReadyIfStillIdle(itemId: String, target: File): Boolean {
        val marked = synchronized(this) {
            if (stopped) return false
            val existing = entries[itemId]
            if (existing != null &&
                existing.state in setOf("downloading", "verifying", "retrying")) false
            else if (inFlight.containsKey(itemId)) false
            else {
                entries[itemId] = CacheEntry(itemId).apply {
                    state = "ready"; progress = 100; path = target
                }
                true
            }
        }
        if (marked) notifyChange()
        return marked
    }

    /**
     * §6.2 大列表红线:池子满**不等于**这首歌失败。
     *
     * 此前这里是 `if (result == REJECTED) cancelToken(..., "queue-full")` —— 池子的
     * `maxQueued` 只是为了给"被持有的 lambda"设上界(防内存),却被当成了业务上限:推 200
     * 首时前 64 个入队、其余 138 首**当场判错且永不重试**,现场日志里就是 138 个
     * `error:queue-full`。列表只要超过 maxQueued 就必然大面积失败。
     *
     * 正确分层:池子继续只持有少量待跑 lambda;**待办清单由 Downloader 以纯数据持有**
     * (backlog 只存 item+priority,不存闭包),每有 worker 空出就补喂。于是"能同时下几个"
     * 与"一共能排多少首"解耦 —— 并发仍是 MAX_CONCURRENT_DOWNLOADS(有意压低盒子的网络与
     * 闪存压力,不是缺陷),但列表长度不再是失败原因。
     *
     * backlog 仍有上限 [MAX_BACKLOG_ITEMS],超出才报 queue-full —— 那是真正的"多到不该
     * 收"，而不是 64 首这种日常规模。
     */
    // Caller holds the downloader monitor. The pool can still be retiring a
    // previous worker with the same item ID, so its identity includes the token.
    private fun enqueue(work: BacklogItem): Boolean {
        val id = work.item.itemId
        val token = work.token
        return pool.submit(
            token.toString(), work.priority,
            onCancelled = { cancelToken(id, token, "stopped") },
        ) {
            try { worker(work.item, token) } finally { pumpBacklog() }
        } != SubmitResult.REJECTED
    }

    private fun alreadyScheduled(id: String, priority: DownloadPriority): Boolean {
        val token = inFlight[id] ?: return false
        if (priority == DownloadPriority.FOREGROUND && !pool.promote(token.toString())) {
            // Active work needs no promotion. A deferred item keeps its original source.
            val deferred = backlog.firstOrNull { it.token == token }
            if (deferred != null) {
                backlog.remove(deferred)
                backlog.addFirst(BacklogItem(deferred.item, token, priority))
                pumpBacklog()
            }
        }
        return true
    }

    @Synchronized private fun pumpBacklog() {
        while (!stopped && backlog.isNotEmpty()) {
            val next = backlog.first
            if (inFlight[next.item.itemId] == next.token && !enqueue(next)) return
            backlog.removeFirst()
        }
    }

    private fun cancelToken(itemId: String, token: Long, reason: String) {
        synchronized(this) {
            if (inFlight[itemId] != token) return
            inFlight.remove(itemId)
            val e = entries.getOrPut(itemId) { CacheEntry(itemId) }
            e.state = "error"
            e.error = reason
        }
        notifyChange()
    }

    private fun quickOk(path: File, item: MediaItem): Boolean {
        val size = item.size
        if (size != null && path.length() != size) return false
        return true
    }

    private fun worker(item: MediaItem, token: Long) {
        val itemId = item.itemId
        val target = try { localPath(item) } catch (_: Exception) {
            failIfCurrent(itemId, token, "unsafe-path")
            synchronized(this) { if (inFlight[itemId] == token) inFlight.remove(itemId) }
            return
        }
        val lock = blobLock(target)
        lock.lock()
        try {
            val part = checkedPart(target)
            if (stopped || inFlight[itemId] != token) return
            // A preceding alias may already have published the same physical blob.
            if (target.isFile && quickOk(target, item) &&
                (item.sha256 == null || sha256Verified(target, item.sha256) == true)) {
                setIfCurrent(itemId, token, state = "ready", progress = 100, path = target)
                return
            }
            var attempt = 0
            while (!stopped) {
                var existing = if (part.exists()) part.length() else 0L
                val builder = Request.Builder().url(item.url).get()
                RangeMath.rangeHeader(existing)?.let { builder.header("Range", it) }
                val call = synchronized(this) {
                    if (stopped || inFlight[itemId] != token) return
                    val created = (callFactory ?: client).newCall(builder.build())
                    // Creation and publication are owned by the same lifecycle lock as stop.
                    // stop therefore either runs first (no Call is created), or observes and
                    // cancels this exact Call before it can escape into execute().
                    activeCalls[token] = created
                    created
                }
                val retryDelay = try {
                    call.execute().use { resp ->
                        activeCalls.remove(token, call)
                        val code = resp.code()
                        if (code == 429 || code == 503) {
                            if (attempt >= maxRetryAttempts) {
                                failIfCurrent(itemId, token, "http-$code")
                                return
                            }
                            attempt++
                            retryDelayMs(resp.header("Retry-After"), attempt)
                        } else {
                            if (code != 200 && code != 206) {
                                failIfCurrent(itemId, token, "http-$code")
                                return
                            }
                            if (code == 200 && existing > 0) {
                                existing = 0
                                part.delete()
                            }
                            val clen = resp.header("Content-Length")?.toLongOrNull()
                            val crTotal = RangeMath.parseContentRangeTotal(resp.header("Content-Range"))
                            val total = RangeMath.expectedTotal(existing, code, clen, crTotal) ?: item.size
                            var downloaded = existing
                            setIfCurrent(itemId, token, state = "downloading", progress = RangeMath.percent(downloaded, total))
                            val body = resp.body() ?: run { failIfCurrent(itemId, token, "no-body"); return }
                            checkedPart(target)
                            java.io.FileOutputStream(part, existing > 0).use { fos ->
                                val src = body.byteStream()
                                val buf = ByteArray(chunkSize)
                                while (!stopped) {
                                    val n = src.read(buf)
                                    if (n < 0) break
                                    if (n == 0) continue
                                    fos.write(buf, 0, n)
                                    downloaded += n
                                    setIfCurrent(itemId, token, state = "downloading",
                                        progress = RangeMath.percent(downloaded, total))
                                }
                            }
                            if (stopped) return
                            // §6 短读 = 传输被截断,**不是**内容错误。
                            //
                            // 取证(ProbeTruncatedStreamTest):服务端声明 Content-Length=10 却只发
                            // 4 字节就断开时,okhttp 的 byteStream().read() 直接返回 -1 而**不抛
                            // 异常**。旧代码因此把短读当成"下载完成",带着半个文件进 sha256 校验 →
                            // 必然 mismatch → **删掉 .part** → 永久 error,整个过程只发出 1 个请求。
                            // 现场表现和 ConnectException 那 2 项一样:必须人工重推列表。
                            //
                            // 已知总长时短读一律按可重试的传输失败处理:保留 .part,下一轮带
                            // `Range: bytes=<part.length()>-` 续传。真正的内容错(长度足够但哈希
                            // 不对)仍走下面的 sha256 守卫并终态失败 —— 那是 B2 黑屏的根因守卫,
                            // 不能因为这里放宽而被绕过。
                            if (total != null && total > 0 && downloaded < total) {
                                if (attempt >= maxRetryAttempts) {
                                    // 预算耗尽:直接终态,不能 fall-through 到 sha256
                                    // (半文件必然 mismatch → 把诊断名改成 sha256-mismatch,
                                    // 还可能把 .part 删掉,现场就再也续不上了)。
                                    failIfCurrent(itemId, token, "truncated")
                                    return
                                }
                                attempt++
                                retryDelayMs(null, attempt)
                            } else {
                                null
                            }
                        }
                    }
                } catch (e: java.io.IOException) {
                    // §6 传输层失败与 429/503 共用同一套退避预算。
                    //
                    // 现场取证(96 项音乐列表,盒子 d627e9ccb4a9 / e3f4d752376d):broker 媒体口
                    // 瞬时拒连时有 2 项报 `error:ConnectException` 后**一次都没重试**就永久停在
                    // error —— 另外 94 项同一批全部成功,说明拒连是瞬时的。根因是重试循环当时只
                    // 覆盖 HTTP 429/503,任何 IOException(ConnectException / SocketTimeout /
                    // 读到一半断流)都直接落到外层 catch → failIfCurrent,`maxRetryAttempts`
                    // 对传输层完全不适用,现场表现为「必须人工重推整个列表」。
                    //
                    // 预算耗尽才落 error,并保留真实异常名(诊断不能退化成通用码)。`.part`
                    // 一律保留,下一轮按 part.length() 带 `Range` 续传,不从头下。
                    activeCalls.remove(token, call)
                    if (stopped) return
                    if (attempt >= maxRetryAttempts) {
                        failIfCurrent(itemId, token, e.javaClass.simpleName)
                        return
                    }
                    attempt++
                    // 传输层没有 Retry-After 可参考,走纯指数退避 + jitter。
                    retryDelayMs(null, attempt)
                }
                if (retryDelay == null) break
                setIfCurrent(itemId, token, state = "retrying")
                log("download retry=$itemId attempt=$attempt delay_ms=$retryDelay")
                if (!sleepInterruptibly(retryDelay)) return
            }
            if (stopped) return
            setIfCurrent(itemId, token, state = "verifying")
            // A complete HTTP response (including a resumed 206) can still be
            // the wrong object. Only transport short reads above are resumable.
            if (!quickOk(part, item)) {
                part.delete()
                failIfCurrent(itemId, token, "size-mismatch")
                return
            }
            val expectedSha = item.sha256
            if (!expectedSha.isNullOrEmpty()) {
                val actual = sha256File(part)
                if (!actual.equals(expectedSha, ignoreCase = true)) {
                    part.delete()
                    failIfCurrent(itemId, token, "sha256-mismatch")
                    return
                }
            }
            synchronized(this) {
                if (inFlight[itemId] != token || stopped) return
                checkedPart(target)
                // Same-directory rename is the commit. A streaming overwrite
                // could expose a partial target or destroy an older good copy.
                if (!part.renameTo(target)) throw java.io.IOException("cache rename failed")
                val e = entries.getOrPut(itemId) { CacheEntry(itemId) }
                e.state = "ready"; e.progress = 100; e.path = target
                inFlight.remove(itemId)
            }
            // §6.5 刚校验过的内容按落地后的文件身份记进备忘录:后续任何列表变更都不必
            // 为这个文件再读一遍磁盘。必须在 rename 之后取身份(mtime/路径已定)。
            if (!expectedSha.isNullOrEmpty()) rememberVerified(target, expectedSha)
            notifyChange()
        } catch (e: Exception) {
            activeCalls.remove(token)
            if (!stopped) failIfCurrent(itemId, token, e.javaClass.simpleName)
        } finally {
            if (stopped) cancelToken(itemId, token, "stopped")
            else synchronized(this) { if (inFlight[itemId] == token) inFlight.remove(itemId) }
            lock.unlock()
        }
    }

    private fun retryDelayMs(header: String?, attempt: Int): Long {
        val retryAfterMs = header?.trim()?.toLongOrNull()?.coerceIn(0L, 60L)?.times(1_000L)
        val shift = min(attempt - 1, 20)
        val exponential = retryBaseDelayMs * (1L shl shift)
        val base = min(retryMaxDelayMs, retryAfterMs ?: exponential)
        val jitter = if (retryJitterMs > 0) Random.nextLong(retryJitterMs + 1) else 0L
        return min(retryMaxDelayMs, base + jitter)
    }

    private fun sleepInterruptibly(delayMs: Long): Boolean {
        var remaining = delayMs
        while (!stopped && remaining > 0) {
            val slice = min(remaining, 100L)
            try { Thread.sleep(slice) } catch (_: InterruptedException) { return false }
            remaining -= slice
        }
        return !stopped
    }

    /**
     * §6.5 全文件哈希次数。这是"删歌后保存卡很久"的直接成本度量:每一次都是把整个
     * 媒体文件从闪存读一遍。诊断价值高(可在 player.log 侧对照),也是回归测试的观测量。
     */
    private val sha256Computations = java.util.concurrent.atomic.AtomicLong(0)

    /** 已执行的全文件哈希次数(诊断/回归用)。 */
    fun sha256ComputeCount(): Long = sha256Computations.get()

    private fun sha256File(file: File): String {
        sha256Computations.incrementAndGet()
        return sha256FileUncounted(file)
    }

    private fun sha256FileUncounted(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { ins ->
            val buf = ByteArray(1024 * 1024)
            while (true) {
                val n = ins.read(buf)
                if (n < 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    private fun setIfCurrent(
        itemId: String, token: Long, state: String? = null, progress: Int? = null,
        error: String? = null, path: File? = null,
    ) {
        synchronized(this) {
            if (inFlight[itemId] != token || stopped) return
            val e = entries.getOrPut(itemId) { CacheEntry(itemId) }
            state?.let { e.state = it }
            progress?.let { e.progress = it }
            error?.let { e.error = it }
            path?.let { e.path = it }
            // A change listener can immediately request a new download. Retire
            // terminal ownership before notifying, even while this task unwinds.
            if (state == "error" || state == "ready") inFlight.remove(itemId)
        }
        notifyChange()
    }

    private fun failIfCurrent(itemId: String, token: Long, err: String) {
        setIfCurrent(itemId, token, state = "error", error = err)
    }

    private fun notifyChange() {
        try { onChange?.invoke() } catch (_: Exception) {}
    }

    fun stop() {
        stopAndAwait(STOP_AWAIT_MS)
    }

    /**
     * Close the downloader and wait until every bounded worker has exited.
     * The stopped transition shares [this] with Call creation/publication, so
     * the captured list is complete: no worker can publish a new Call after it.
     */
    fun stopAndAwait(timeoutMs: Long): Boolean {
        val calls = synchronized(this) {
            stopped = true
            // backlog 里的待办从未进过池子,pool.shutdownNow() 看不到它们;不清掉就会
            // 永久停在 pending。下面的 leftovers 循环按 inFlight 收口成 stopped。
            backlog.clear()
            activeCalls.values.toList()
        }
        calls.forEach { try { it.cancel() } catch (_: Exception) {} }
        client.dispatcher().cancelAll()
        pool.shutdownNow()
        val terminated = pool.awaitTermination(timeoutMs)
        val leftovers = synchronized(this) { inFlight.toMap() }
        leftovers.forEach { (itemId, token) -> cancelToken(itemId, token, "stopped") }
        return terminated
    }

    companion object {
        private const val TAG = "lmw.Downloader"
        /** Keep per-player network/disk pressure bounded during large playlists. */
        private const val MAX_CONCURRENT_DOWNLOADS = 2
        /** Bound retained lambdas/items; overflow spills to [backlog], never fails. */
        private const val MAX_QUEUED_DOWNLOADS = 64
        /**
         * §6.2 待办清单上限。这是"多到不该收"的真实护栏,不是日常列表规模的上限 ——
         * 每项只是一个 item 引用,4096 首的内存代价可忽略,而 200 首这种规模远在其下。
         */
        private const val MAX_BACKLOG_ITEMS = 4096
        /** §6.5 SHA 备忘录容量。比任何现实播放列表都大,又不至于长期占内存。 */
        private const val SHA_MEMO_MAX = 4096
        /** Bound service teardown without relying on high-API lifecycle primitives. */
        private const val STOP_AWAIT_MS = 5_000L
        /** §6 写前探针大小:够小以免自身造成过度写,够大以真触达闪存写路径。4 MiB。 */
        private const val PROBE_BYTES = 4 * 1024 * 1024
    }
}
