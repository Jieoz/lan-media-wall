package com.jieoz.lanmediawall.player.update

import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * §22 self-update orchestration glue: download the APK from the broker media
 * store (resumable Range GET), re-verify its sha256, then hand off to
 * [RootInstaller]. The security DECISIONS live in [UpdateGuard] (pure, tested);
 * the daemon wire protocol lives in [RootDaemonProtocol] (pure, tested).
 * This class is the thin side-effecting wiring between them.
 *
 * Result is reported back to the controller by the caller ([PlayerService]).
 */
class AppUpdater(
    private val cacheDir: File,
    private val daemonAssetProvider: (() -> java.io.InputStream)? = null,
    timeoutSeconds: Long = 60,
    private val probeDaemon: () -> RootInstaller.Probe = { RootInstaller.probe(force = true) },
    private val installApk: (String, File, (String) -> Unit) -> RootInstaller.InstallResult = { pkg, apk, log ->
        RootInstaller.install(pkg, apk, log)
    },
) {
    private val cancelled = java.util.concurrent.atomic.AtomicBoolean(false)
    @Volatile private var activeCall: okhttp3.Call? = null
    fun cancel() { cancelled.set(true); activeCall?.cancel() }
    private fun checkActive() { check(!cancelled.get()) { "update-cancelled" } }
    private val client = OkHttpClient.Builder()
        .callTimeout(0, TimeUnit.SECONDS)
        .connectTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .readTimeout(timeoutSeconds, TimeUnit.SECONDS)
        .build()

    sealed class Result {
        /** PackageManager activated the APK and app restart was dispatched. */
        object Installing : Result()
        /** Legacy scanner file is staged and reboot activation was dispatched. */
        data class ActivationDispatched(val detail: String, val rebootRequired: Boolean = true) : Result()
        data class Failed(val reason: String) : Result()
    }

    /**
     * OTA-probe stage marker (§probe): emit a machine-readable
     * `UPDATE_STAGE=<stage> <msg>` line so remote log scraping can pin the exact
     * breakpoint of a push-upgrade (daemon_probe / download / sha256 / staged /
     * pm_install / restart_app / legacy_stage / exception). Additive — the
     * existing `update_*` lines are kept for backward compatibility.
     */
    private fun stage(log: (String) -> Unit, stage: String, msg: String = "") {
        log(if (msg.isBlank()) "UPDATE_STAGE=$stage" else "UPDATE_STAGE=$stage $msg")
    }

    /**
     * Download [url] into the update cache, verify against [expectedSha256]
     * (lower-hex, already shape-checked by [UpdateGuard]), and root-install for
     * [pkg]. Blocking — call off the main thread. Never partially installs: a
     * hash mismatch deletes the file and returns [Result.Failed] before any su.
     */
    /**
     * @param targetVersionCode 期望装上的 versionCode。仅在 daemon 没回复(UNKNOWN)时用到:
     *   那种情况下安装结果未知,靠 [installedVersionCode] 去问 PackageManager 真实装了
     *   什么,而不是猜。传 null 表示调用方无法核对(则 UNKNOWN 只能如实报未知)。
     * @param installedVersionCode 读取平台当前记录的 versionCode。由调用方注入,便于测试。
     */
    fun downloadVerifyInstall(
        packageName: String,
        url: String,
        expectedSha256: String,
        log: (String) -> Unit = {},
        targetVersionCode: Int? = null,
        installedVersionCode: (() -> Int?)? = null,
    ): Result {
        // Process-wide, not per AppUpdater/Service instance. Includes startup daemon
        // reconciliation, fixed-path publication, daemon read and unknown-result readback.
        if (transactionLock.isHeldByCurrentThread || !transactionLock.tryLock()) return Result.Failed("update-in-progress")
        val identity = "$packageName|$targetVersionCode|${expectedSha256.lowercase()}"
        try {
            checkActive()
            settledIdentity?.let { prior ->
                return if (prior == identity) settledResult ?: Result.Failed("update-result-unknown")
                    else Result.Failed("update-awaiting-activation")
            }
            return downloadVerifyInstallOwned(packageName, url, expectedSha256, log,
                targetVersionCode, installedVersionCode).also { result ->
                if (settledIdentity == identity) {
                    // Daemon may still be reading the canonical file after a timeout.
                    // Do not let another request replace it until this process is replaced.
                    settledIdentity = identity
                    settledResult = result
                }
            }
        } catch (e: Exception) {
            return Result.Failed(if (cancelled.get()) "update-cancelled" else e.javaClass.simpleName)
        } finally { activeCall = null; transactionLock.unlock() }
    }

    private fun downloadVerifyInstallOwned(
        packageName: String, url: String, expectedSha256: String, log: (String) -> Unit,
        targetVersionCode: Int?, installedVersionCode: (() -> Int?)?,
    ): Result {
        require(packageName == "com.jieoz.lanmediawall.player")
        require(expectedSha256.matches(Regex("[A-Fa-f0-9]{64}")))
        val daemonReady = reconcileDaemonOwned(log)
        if (daemonReady is Result.Failed) return daemonReady
        val dir = File(cacheDir, "update").apply { mkdirs() }
        try {
            // §probe fail-closed: verify the root daemon is reachable + genuinely
            // root BEFORE spending bandwidth on the APK. A dead root bridge fails
            // here at daemon_probe instead of downloading megabytes just to die at
            // the pm_install hand-off.
            checkActive()
            val probe = probeDaemon()
            if (!probe.ready) {
                stage(log, "daemon_probe", "ready=false detail=${probe.detail}")
                return Result.Failed("daemon-not-ready:${probe.detail}")
            }
            stage(log, "daemon_probe", "ready=true detail=${probe.detail}")

            // ONE fixed canonical filename — the daemon only ever installs this exact path.
            val apk = File(dir, "$packageName-update.apk")
            // A retry may resume only its own verified content identity, never
            // bytes left by a different version/SHA request.
            val part = File(dir, "$packageName-${targetVersionCode ?: 0}-${expectedSha256.lowercase()}.apk.part")
            var existing = if (part.exists()) part.length() else 0L
            val builder = Request.Builder().url(url).get()
            if (existing > 0) builder.header("Range", "bytes=$existing-")
            stage(log, "download", "start url=$url resume_from=$existing")
            log("update_download_start url=$url resume_from=$existing")

            checkActive()
            val call = client.newCall(builder.build())
            activeCall = call
            if (cancelled.get()) call.cancel()
            call.execute().use { resp ->
                val code = resp.code()
                if (code != 200 && code != 206) {
                    stage(log, "download", "fail http=$code")
                    log("update_download_fail http=$code")
                    return Result.Failed("http-$code")
                }
                if (code == 200 && existing > 0) { existing = 0; part.delete() }
                val body = resp.body() ?: run {
                    stage(log, "download", "fail reason=no-body http=$code")
                    log("update_download_fail reason=no-body http=$code")
                    return Result.Failed("no-body")
                }
                val append = existing > 0
                java.io.FileOutputStream(part, append).use { fos ->
                    val src = body.byteStream()
                    val buf = ByteArray(256 * 1024)
                    while (true) {
                        checkActive()
                        val n = src.read(buf)
                        if (n < 0) break
                        if (n > 0) fos.write(buf, 0, n)
                    }
                }
                stage(log, "download", "ok http=$code bytes=${part.length()}")
                log("update_download_done http=$code bytes=${part.length()}")
            }

            stage(log, "sha256", "start expected=$expectedSha256")
            val actual = sha256File(part)
            if (!actual.equals(expectedSha256, ignoreCase = true)) {
                part.delete()
                stage(log, "sha256", "fail expected=$expectedSha256 actual=$actual")
                log("update_verify_fail reason=sha256-mismatch expected=$expectedSha256 actual=$actual")
                return Result.Failed("sha256-mismatch")
            }
            stage(log, "sha256", "ok sha256=$actual")
            log("update_verify_ok sha256=$actual")
            checkActive()
            if (!part.renameTo(apk)) {
                part.copyTo(apk, overwrite = true); part.delete()
            }
            stage(log, "staged", "path=${apk.absolutePath}")
            log("update_staged path=${apk.absolutePath}")

            // Hand off to the root daemon over its local socket. There is NO su
            // fallback — on the target su denies the app UID and setuid is a
            // no-op under no_new_privs, so the daemon is the only path that works.
            stage(log, "pm_install", "daemon_send path=${apk.absolutePath}")
            checkActive()
            // Bind the install-side read to the verified bytes without changing
            // daemon v1 protocol. Lock stays held through daemon read/readback.
            if (!sha256File(apk).equals(expectedSha256, ignoreCase = true)) return Result.Failed("sha256-mismatch")
            settledIdentity = "$packageName|$targetVersionCode|${expectedSha256.lowercase()}"
            settledResult = Result.Failed("update-result-unknown")
            val installed = installApk(packageName, apk, log)
            if (installed.state == RootDaemonProtocol.InstallState.FAILED) settledIdentity = null
            return when (installed.state) {
                RootDaemonProtocol.InstallState.PM_SUCCESS -> {
                    stage(log, "restart_app", "pm_success detail=${installed.detail}")
                    Result.Installing
                }
                RootDaemonProtocol.InstallState.LEGACY_ACTIVATION_DISPATCHED -> {
                    stage(log, "legacy_stage", "reboot_required=${installed.rebootRequired} detail=${installed.detail}")
                    Result.ActivationDispatched(installed.detail, installed.rebootRequired)
                }
                RootDaemonProtocol.InstallState.FAILED -> {
                    stage(log, "pm_install", "fail detail=${installed.detail}")
                    Result.Failed(installed.detail)
                }
                RootDaemonProtocol.InstallState.UNKNOWN -> resolveUnknownInstall(
                    detail = installed.detail,
                    targetVersionCode = targetVersionCode,
                    installedVersionCode = installedVersionCode,
                    log = log,
                )
            }
        } catch (e: Exception) {
            Log.e(TAG, "update failed: ${e.javaClass.simpleName}")
            stage(log, "exception", "${e.javaClass.simpleName}: ${e.message ?: ""}")
            log("update_exception ${e.javaClass.simpleName}: ${e.message ?: ""}")
            return Result.Failed(if (cancelled.get()) "update-cancelled" else e.javaClass.simpleName)
        }
    }

    /** 轮询预算:daemon 没回复后,最多再花这么久等 PackageManager 记录到目标版本。 */
    internal var verifyBudgetMs: Long = 30_000L
    internal var verifyIntervalMs: Long = 1_000L
    internal var sleeper: (Long) -> Unit = { Thread.sleep(it) }
    internal var clock: () -> Long = { System.currentTimeMillis() }

    /**
     * daemon 没回复时,判定这次安装到底成没成。
     *
     * 三条出口,都不猜:
     * - 无核对手段 → 保守判失败(不假装成功)
     * - 平台已记录目标版本 → **late success**,安装其实成功了,不需要重启
     * - 平台仍是旧版本(等到预算用尽)→ 判失败,并把核对到的真实版本写进原因
     */
    internal fun resolveUnknownInstall(
        detail: String,
        targetVersionCode: Int?,
        installedVersionCode: (() -> Int?)?,
        log: (String) -> Unit,
    ): Result {
        if (targetVersionCode == null || installedVersionCode == null) {
            stage(log, "pm_install", "unknown detail=$detail verify=unavailable")
            return Result.Failed(detail)
        }
        val seen = awaitInstalledVersion(targetVersionCode, installedVersionCode, log)
        return if (seen == targetVersionCode) {
            stage(log, "pm_install", "late_success verified_version=$seen detail=$detail")
            log("update_app late_success verified_version=$seen")
            Result.Installing
        } else {
            stage(log, "pm_install", "unknown detail=$detail verified_version=${seen ?: "null"} target=$targetVersionCode")
            Result.Failed("$detail verified_version=${seen ?: "null"}")
        }
    }

    /**
     * 在预算内等 PackageManager 记录到 [target]。返回最后一次读到的值(可能仍是旧版本)。
     * 命中即返回,不白等。
     */
    private fun awaitInstalledVersion(
        target: Int,
        read: () -> Int?,
        log: (String) -> Unit,
    ): Int? {
        val deadline = clock() + verifyBudgetMs
        var last = read()
        var polls = 1
        while (last != target && clock() < deadline) {
            sleeper(verifyIntervalMs)
            last = read()
            polls++
        }
        log("update_verify_installed polls=$polls seen=${last ?: "null"} target=$target")
        return last
    }

    fun reconcileDaemon(log: (String) -> Unit = {}): Result? {
        if (transactionLock.isHeldByCurrentThread || !transactionLock.tryLock()) return Result.Failed("update-in-progress")
        try {
            checkActive()
            if (settledIdentity != null) return Result.Failed("update-awaiting-activation")
            return reconcileDaemonOwned(log)
        } finally { transactionLock.unlock() }
    }

    private fun reconcileDaemonOwned(log: (String) -> Unit): Result? {
        val provider = daemonAssetProvider ?: return null
        val dir = File(cacheDir, "update").apply { mkdirs() }
        val candidate = File(RootInstaller.canonicalDaemonCandidatePath)
        return try {
            val parent = candidate.parentFile
            if (parent == null || parent.canonicalFile != dir.canonicalFile) {
                Result.Failed("daemon-update-invalid-candidate-path")
            } else {
                checkActive()
                provider().use { input -> candidate.outputStream().use { input.copyTo(it) } }
                checkActive()
                if (!prepareDaemonCandidate(candidate)) {
                    candidate.delete()
                    Result.Failed("daemon-candidate-not-executable")
                } else {
                    val sha = sha256File(candidate)
                    stage(log, "daemon_update", "candidate_sha256=$sha")
                    if (RootInstaller.updateDaemon(candidate, sha, log)) null
                    else {
                        candidate.delete()
                        Result.Failed("daemon-update-failed:verification_failed")
                    }
                }
            }
        } catch (e: Exception) {
            candidate.delete()
            Result.Failed("daemon-update-failed:${e.javaClass.simpleName}")
        }
    }

    private fun sha256File(file: File): String {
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

    companion object {
        private val transactionLock = java.util.concurrent.locks.ReentrantLock()
        @Volatile private var settledIdentity: String? = null
        @Volatile private var settledResult: Result? = null
        private const val TAG = "lmw.AppUpdater"
        const val DAEMON_ASSET_ENTRY = "lmw_root_daemon"

        /**
         * The currently installed daemon performs the candidate probe, so the
         * app-owned staging file must already be executable before UPDATE_DAEMON
         * is sent. A chmod inside the candidate/new daemon cannot bootstrap this
         * transition because that binary has not executed yet.
         */
        internal fun prepareDaemonCandidate(candidate: File): Boolean {
            if (!candidate.isFile || candidate.length() <= 0L) return false
            if (!candidate.setExecutable(true, true)) return false
            return candidate.canExecute()
        }

        /**
         * §probe: map a [Result.Failed] reason string to the UPDATE_STAGE it
         * belongs to, so the controller can put `UPDATE_STAGE=<stage>` into
         * `update_status.detail` and field ops can pin the breakpoint without
         * reading player.log. Pure (device-free) — locked by AppUpdaterStageTest.
         *
         *   daemon-not-ready*          -> daemon_probe
         *   http-* / no-body           -> download
         *   sha256-mismatch            -> sha256
         *   *pm_failed* / daemon:*     -> pm_install
         *   else                       -> failed
         */
        fun stageForReason(reason: String): String = when {
            reason.startsWith("daemon-update-") || reason == "daemon-asset-missing" ||
                reason == "daemon-candidate-not-executable" -> "daemon_update"
            reason.startsWith("daemon-not-ready:") -> "daemon_probe"
            reason.startsWith("http-") || reason == "no-body" -> "download"
            reason == "sha256-mismatch" -> "sha256"
            // 没拿到回复也是卡在 pm_install 这一步 —— 必须排在 daemon-not-ready 之后、
            // 但不能落到 else,否则现场只会看到一个没有断点信息的 "failed"。
            reason.startsWith("daemon-no-reply:") -> "pm_install"
            reason.contains("pm_failed") || reason.startsWith("daemon:") -> "pm_install"
            else -> "failed"
        }
    }
}
