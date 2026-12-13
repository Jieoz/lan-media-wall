package com.jieoz.lanmediawall.player.net

import com.jieoz.lanmediawall.player.sync.ClockSync
import okhttp3.*
import org.junit.Assert.*
import org.junit.Test
import java.lang.reflect.Proxy
import java.util.concurrent.ConcurrentHashMap

class AndroidAuditBrokerRegressionTest {
    private fun call(o: Any, name: String, vararg args: Any?) = o.javaClass.declaredMethods
        .single { it.name == name && it.parameterTypes.size == args.size }.let {
            it.isAccessible = true; it.invoke(o, *args)
        }
    @Test fun AND05_reconnectRelearnsBothSignsAndRejectsStaleAfterBootstrap() {
        for (offset in listOf(-60000L, 60000L)) {
            val clock = ClockSync()
            val received = mutableListOf<String>()
            val psk = "test-only-not-a-credential"
            val client = BrokerClient("ws://127.0.0.1:1", psk, "test", clock, {},
                { type, _, _ -> received.add(type) }, initialAuthMode = AuthMode.REQUIRED)
            val ws = Proxy.newProxyInstance(javaClass.classLoader, arrayOf(WebSocket::class.java)) { _, m, _ ->
                when (m.name) { "send", "close" -> true; "queueSize" -> 0L; else -> null }
            } as WebSocket
            val response = Response.Builder().request(Request.Builder().url("http://127.0.0.1/").build())
                .protocol(Protocol.HTTP_1_1).code(101).message("switch").build()
            val cls = client.javaClass.declaredClasses.single { it.simpleName == "Listener" }
            val ctor = cls.declaredConstructors.single().apply { isAccessible = true }
            val listener = ctor.newInstance(client) as WebSocketListener
            try {
                repeat(2) { round ->
                    listener.onOpen(ws, response)
                    call(client, "stopSyncLoop")
                    val t1 = System.currentTimeMillis()
                    @Suppress("UNCHECKED_CAST")
                    val pending = client.javaClass.getDeclaredField("pendingSync").let {
                        it.isAccessible = true; it.get(client) as ConcurrentHashMap<Long, Long>
                    }
                    pending[t1] = t1
                    val ack = jsonObj { put("t1", t1); put("t2", t1 + offset); put("t3", t1 + offset) }
                    // HMAC remains mandatory in REQUIRED mode even during bounded bootstrap.
                    call(client, "handleText", Envelope.toWire(Envelope.build("wrong-test-key", "time_sync_ack", "broker", "player:test", ack,
                        msgId = "bad-signature-$round-$offset", ts = t1 + offset)))
                    assertFalse(clock.synced)
                    // Valid signature without a pending request cannot establish clock authority.
                    val unsolicited = jsonObj { put("t1", t1 - 10); put("t2", t1 + offset); put("t3", t1 + offset) }
                    call(client, "handleText", Envelope.toWire(Envelope.build(psk, "time_sync_ack", "broker", "player:test", unsolicited,
                        msgId = "unsolicited-$round-$offset", ts = t1 + offset)))
                    assertFalse(clock.synced)
                    call(client, "handleText", Envelope.toWire(Envelope.build(psk, "time_sync_ack", "broker", "player:test", ack,
                        msgId = "ack-$round-$offset", ts = t1 + offset)))
                    assertTrue("reconnect must learn offset $offset", clock.synced)
                    val master = clock.masterNow()
                    call(client, "handleText", Envelope.toWire(Envelope.build(psk, "pause", "broker", "player:test", jsonObj {},
                        msgId = "pause-$round-$offset", ts = master)))
                    assertEquals(round + 1, received.count { it == "pause" })
                    // Replay cache still rejects identical frames after offset learning.
                    call(client, "handleText", Envelope.toWire(Envelope.build(psk, "pause", "broker", "player:test", jsonObj {},
                        msgId = "pause-$round-$offset", ts = master)))
                    assertEquals(round + 1, received.count { it == "pause" })
                    call(client, "handleText", Envelope.toWire(Envelope.build(psk, "stop", "broker", "player:test", jsonObj {},
                        msgId = "stale-$round-$offset", ts = master - 40000)))
                    assertFalse("steady state must use 30s master-clock window", "stop" in received)
                    // Baseline disconnect mutation, without scheduling a real reconnect.
                    client.javaClass.getDeclaredField("firstConnect").apply { isAccessible = true }.set(client, false)
                }
            } finally { client.stop() }
        }
    }
}
