package com.qgb.rtc;

import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketTimeoutException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 局域网 UDP 实时媒体通道：音频/视频复用同一条 socket。
 *
 * 包头 24 字节：
 *   0..3   magic 'XRTC'
 *   4      ver = 1
 *   5      type  1=音频 2=视频(主摄) 3=控制 4=视频(副摄) 5=ping 6=pong
 *   6      flags bit1=关键帧
 *   7      reserved
 *   8..11  seq   帧序号（每种 type 各自递增）
 *   12..19 ts    发送端单调毫秒（ping/pong 用它算 RTT）
 *   20..21 frag  分片下标
 *   22..23 count 分片总数
 *
 * 音频一帧 640 字节不分片；视频大帧按 1200 字节分片，收端按 seq 重组，
 * 只保留正在重组的那一帧，新 seq 到达直接丢弃残帧（实时优先，不重传）。
 */
public final class RtcNet {

    public static final int HDR = 24;
    public static final int MAX_PAYLOAD = 1200;
    public static final int TYPE_AUDIO = 1;
    public static final int TYPE_VIDEO = 2;
    public static final int TYPE_CTRL = 3;
    public static final int TYPE_VIDEO2 = 4;
    public static final int TYPE_PING = 5;
    public static final int TYPE_PONG = 6;

    public interface Sink {
        void onFrame(int type, int seq, long ts, byte[] data, int off, int len, boolean key);
    }

    private static final byte M0 = 0x58;
    private static final byte M1 = 0x52;
    private static final byte M2 = 0x54;
    private static final byte M3 = 0x43;

    private final Object sendLock = new Object();
    private final byte[] sendBuf = new byte[HDR + MAX_PAYLOAD];
    private final Asm[] asms = new Asm[8];

    private DatagramSocket socket;
    private Thread rxThread;
    private volatile boolean running;
    private volatile InetAddress peerAddr;
    private volatile int peerPort = -1;
    private volatile Sink sink;
    private volatile int localPort = -1;
    private volatile String error = "";

    private final AtomicInteger audioSeq = new AtomicInteger();
    private final AtomicInteger videoSeq = new AtomicInteger();
    private final AtomicInteger video2Seq = new AtomicInteger();
    private final AtomicLong rttMs = new AtomicLong(-1);
    private final AtomicLong txPackets = new AtomicLong();
    private final AtomicLong txBytes = new AtomicLong();
    private final AtomicLong rxPackets = new AtomicLong();
    private final AtomicLong rxBytes = new AtomicLong();
    private final AtomicLong rxFrames = new AtomicLong();
    private final AtomicLong rxLost = new AtomicLong();
    private final AtomicLong rxBad = new AtomicLong();
    private final AtomicLong rxAsmDrop = new AtomicLong();
    private final AtomicLong lastRxAt = new AtomicLong();
    private final AtomicLong lastAudioAt = new AtomicLong();
    private final AtomicLong lastVideoAt = new AtomicLong();
    private final AtomicLong jitterMs = new AtomicLong();

    private long lastAudioArrival = 0;
    private int expectedAudioSeq = -1;
    private long lastVideoArrival = 0;
    private volatile String fromIp = "";
    private volatile int fromPort = -1;

    public String fromIp() {
        return fromIp;
    }

    public int fromPort() {
        return fromPort;
    }

    public RtcNet() {
        for (int i = 0; i < asms.length; i++) {
            asms[i] = new Asm();
        }
    }

    private static final class Asm {
        int seq = -1;
        long ts;
        int count;
        int got;
        int flags;
        byte[][] parts = new byte[0][];
        int[] lens = new int[0];
    }

    public void setSink(Sink s) {
        sink = s;
    }

    public int port() {
        return localPort;
    }

    public String error() {
        return error;
    }

    public boolean peerReady() {
        return peerAddr != null && peerPort > 0;
    }

    public long lastRxAgeMs() {
        long t = lastRxAt.get();
        return t <= 0 ? -1 : System.currentTimeMillis() - t;
    }

    public long lastAudioAgeMs() {
        long t = lastAudioAt.get();
        return t <= 0 ? -1 : System.currentTimeMillis() - t;
    }

    public long lastVideoAgeMs() {
        long t = lastVideoAt.get();
        return t <= 0 ? -1 : System.currentTimeMillis() - t;
    }

    public long jitter() {
        return jitterMs.get();
    }

    /** 最近一次 ping/pong 测得的往返时延（毫秒）。 */
    public long rtt() {
        return rttMs.get();
    }

    public long stat(String name) {
        if ("txPackets".equals(name)) return txPackets.get();
        if ("txBytes".equals(name)) return txBytes.get();
        if ("rxPackets".equals(name)) return rxPackets.get();
        if ("rxBytes".equals(name)) return rxBytes.get();
        if ("rxFrames".equals(name)) return rxFrames.get();
        if ("rxLost".equals(name)) return rxLost.get();
        if ("rxBad".equals(name)) return rxBad.get();
        if ("rxAsmDrop".equals(name)) return rxAsmDrop.get();
        return 0;
    }

    // ------------------------------------------------------------------ 生命周期

    public boolean start(int port) throws IOException {
        stop();
        DatagramSocket s = new DatagramSocket(null);
        s.setReuseAddress(true);
        s.bind(new InetSocketAddress(port));
        try {
            s.setReceiveBufferSize(512 * 1024);
        } catch (Throwable ignore) {
        }
        try {
            s.setSendBufferSize(512 * 1024);
        } catch (Throwable ignore) {
        }
        s.setSoTimeout(400);
        socket = s;
        localPort = s.getLocalPort();
        running = true;
        Thread t = new Thread(new Runnable() {
            public void run() {
                rxLoop();
            }
        }, "rtc-rx");
        t.setDaemon(true);
        rxThread = t;
        t.start();
        return true;
    }

    public void setPeer(String host, int port) {
        try {
            String h = host == null ? "" : host.trim();
            if (h.length() == 0 || port <= 0 || port > 65535) {
                peerAddr = null;
                peerPort = -1;
                return;
            }
            peerAddr = InetAddress.getByName(h);
            peerPort = port;
        } catch (Throwable e) {
            peerAddr = null;
            peerPort = -1;
            error = "peer:" + e.getClass().getSimpleName() + ":" + e.getMessage();
        }
    }

    public void stop() {
        running = false;
        DatagramSocket s = socket;
        socket = null;
        if (s != null) {
            try {
                s.close();
            } catch (Throwable ignore) {
            }
        }
        Thread t = rxThread;
        rxThread = null;
        if (t != null && t != Thread.currentThread()) {
            try {
                t.join(300);
            } catch (InterruptedException ignore) {
            }
        }
        peerAddr = null;
        peerPort = -1;
        localPort = -1;
        for (int i = 0; i < asms.length; i++) {
            asms[i].seq = -1;
        }
    }

    // ------------------------------------------------------------------ 发送

    public void sendAudio(short[] samples, long ts) {
        if (samples == null || samples.length == 0) {
            return;
        }
        int n = samples.length * 2;
        byte[] tmp = new byte[n];
        for (int i = 0; i < samples.length; i++) {
            short v = samples[i];
            tmp[i * 2] = (byte) v;
            tmp[i * 2 + 1] = (byte) (v >> 8);
        }
        send(TYPE_AUDIO, audioSeq.incrementAndGet(), ts, tmp, 0, n, false);
    }

    public void sendVideo(byte[] data, int off, int len, long ts, boolean key) {
        sendVideo(0, data, off, len, ts, key);
    }

    /** cam=0 主摄（type 2），cam=1 副摄（type 4）。 */
    public void sendVideo(int cam, byte[] data, int off, int len, long ts, boolean key) {
        if (data == null || len <= 0) {
            return;
        }
        if (cam == 1) {
            send(TYPE_VIDEO2, video2Seq.incrementAndGet(), ts, data, off, len, key);
        } else {
            send(TYPE_VIDEO, videoSeq.incrementAndGet(), ts, data, off, len, key);
        }
    }

    /** 发一个 ping（ts 带回程算 RTT），由 Python 每秒调用。 */
    public void sendPing() {
        send(TYPE_PING, 0, System.currentTimeMillis(), new byte[0], 0, 0, false);
    }

    public void sendCtrl(byte[] data, long ts) {
        if (data == null || data.length == 0) {
            return;
        }
        send(TYPE_CTRL, audioSeq.get(), ts, data, 0, data.length, false);
    }

    public void send(int type, int seq, long ts, byte[] data, int off, int len, boolean key) {
        InetAddress addr = peerAddr;
        int port = peerPort;
        DatagramSocket s = socket;
        if (addr == null || port <= 0 || s == null || s.isClosed()) {
            return;
        }
        int count = (len + MAX_PAYLOAD - 1) / MAX_PAYLOAD;
        if (count <= 0) {
            count = 1;
        }
        synchronized (sendLock) {
            for (int i = 0; i < count; i++) {
                int o = off + i * MAX_PAYLOAD;
                int n = len - i * MAX_PAYLOAD;
                if (n > MAX_PAYLOAD) {
                    n = MAX_PAYLOAD;
                }
                if (n < 0) {
                    n = 0;
                }
                writeHeader(type, seq, ts, i, count, key);
                if (n > 0) {
                    System.arraycopy(data, o, sendBuf, HDR, n);
                }
                try {
                    s.send(new DatagramPacket(sendBuf, HDR + n, addr, port));
                    txPackets.incrementAndGet();
                    txBytes.addAndGet(HDR + n);
                } catch (IOException e) {
                    error = "send:" + e.getClass().getSimpleName() + ":" + e.getMessage();
                    return;
                }
            }
        }
    }

    private void writeHeader(int type, int seq, long ts, int frag, int count, boolean key) {
        byte[] b = sendBuf;
        b[0] = M0;
        b[1] = M1;
        b[2] = M2;
        b[3] = M3;
        b[4] = 1;
        b[5] = (byte) type;
        b[6] = (byte) (key ? 2 : 0);
        b[7] = 0;
        b[8] = (byte) (seq >>> 24);
        b[9] = (byte) (seq >>> 16);
        b[10] = (byte) (seq >>> 8);
        b[11] = (byte) seq;
        for (int i = 0; i < 8; i++) {
            b[12 + i] = (byte) (ts >>> (56 - 8 * i));
        }
        b[20] = (byte) (frag >>> 8);
        b[21] = (byte) frag;
        b[22] = (byte) (count >>> 8);
        b[23] = (byte) count;
    }

    // ------------------------------------------------------------------ 接收

    private void rxLoop() {
        byte[] buf = new byte[2048];
        DatagramPacket p = new DatagramPacket(buf, buf.length);
        while (running) {
            DatagramSocket s = socket;
            if (s == null) {
                break;
            }
            try {
                p.setLength(buf.length);
                s.receive(p);
            } catch (SocketTimeoutException e) {
                continue;
            } catch (Throwable e) {
                if (running) {
                    error = "recv:" + e.getClass().getSimpleName() + ":" + e.getMessage();
                }
                break;
            }
            int n = p.getLength();
            if (n < HDR) {
                rxBad.incrementAndGet();
                continue;
            }
            long now = System.currentTimeMillis();
            lastRxAt.set(now);
            rxPackets.incrementAndGet();
            rxBytes.addAndGet(n);
            try {
                onPacket(buf, n, now, p.getAddress(), p.getPort());
            } catch (Throwable e) {
                rxBad.incrementAndGet();
            }
        }
    }

    private void onPacket(byte[] b, int n, long now, InetAddress src, int srcPort) {
        if (b[0] != M0 || b[1] != M1 || b[2] != M2 || b[3] != M3) {
            rxBad.incrementAndGet();
            return;
        }
        // 先验 magic 再学对端：被叫方没主动 setPeer，靠首个合法包自动记住呼叫方地址
        if (src != null) {
            fromIp = src.getHostAddress();
            fromPort = srcPort;
            if (peerAddr == null) {
                peerAddr = src;
                peerPort = srcPort;
            }
        }
        int type = b[5] & 0xFF;
        if (type < 1 || type > 6) {
            rxBad.incrementAndGet();
            return;
        }
        boolean key = (b[6] & 2) != 0;
        int seq = ((b[8] & 0xFF) << 24) | ((b[9] & 0xFF) << 16) | ((b[10] & 0xFF) << 8) | (b[11] & 0xFF);
        long ts = 0;
        for (int i = 0; i < 8; i++) {
            ts = (ts << 8) | (b[12 + i] & 0xFF);
        }
        int frag = ((b[20] & 0xFF) << 8) | (b[21] & 0xFF);
        int count = ((b[22] & 0xFF) << 8) | (b[23] & 0xFF);
        if (count <= 0) {
            rxBad.incrementAndGet();
            return;
        }
        int len = n - HDR;

        if (type == TYPE_PING) {
            // 对端来测延迟：原样把它的时间戳带回去（发送方用自己的时钟算，不依赖对时）
            send(TYPE_PONG, 0, ts, new byte[0], 0, 0, false);
            return;
        }
        if (type == TYPE_PONG) {
            long rtt = now - ts;
            if (rtt >= 0 && rtt < 5000) {
                long old = rttMs.get();
                rttMs.set(old < 0 ? rtt : (old * 3 + rtt) / 4);
            }
            return;
        }

        if (type == TYPE_AUDIO) {
            if (seq > expectedAudioSeq + 1 && expectedAudioSeq > 0 && seq - expectedAudioSeq < 5000) {
                rxLost.addAndGet(seq - expectedAudioSeq - 1);
            }
            if (seq > expectedAudioSeq) {
                expectedAudioSeq = seq;
            }
            if (lastAudioArrival > 0) {
                long gap = now - lastAudioArrival;
                long d = gap > 20 ? gap - 20 : 20 - gap;
                jitterMs.set((jitterMs.get() * 7 + d) / 8);
            }
            lastAudioArrival = now;
            lastAudioAt.set(now);
        } else if (type == TYPE_VIDEO || type == TYPE_VIDEO2) {
            lastVideoArrival = now;
            lastVideoAt.set(now);
        }

        Sink s = sink;
        if (count == 1) {
            if (s != null) {
                rxFrames.incrementAndGet();
                s.onFrame(type, seq, ts, b, HDR, len, key);
            }
            return;
        }

        Asm a = asms[type];
        if (a.seq != seq) {
            if (a.seq >= 0 && a.got < a.count) {
                rxAsmDrop.incrementAndGet();
            }
            a.seq = seq;
            a.ts = ts;
            a.count = count;
            a.got = 0;
            a.flags = key ? 2 : 0;
            if (a.parts.length != count) {
                a.parts = new byte[count][];
                a.lens = new int[count];
            }
            for (int i = 0; i < count; i++) {
                a.parts[i] = null;
            }
        }
        if (frag < 0 || frag >= a.count) {
            rxBad.incrementAndGet();
            return;
        }
        if (a.parts[frag] != null) {
            return;
        }
        byte[] part = new byte[len];
        System.arraycopy(b, HDR, part, 0, len);
        a.parts[frag] = part;
        a.lens[frag] = len;
        a.got++;
        if (a.got < a.count) {
            return;
        }
        int total = 0;
        for (int i = 0; i < a.count; i++) {
            if (a.parts[i] == null) {
                rxAsmDrop.incrementAndGet();
                return;
            }
            total += a.lens[i];
        }
        byte[] frame = new byte[total];
        int off = 0;
        for (int i = 0; i < a.count; i++) {
            System.arraycopy(a.parts[i], 0, frame, off, a.lens[i]);
            off += a.lens[i];
        }
        a.seq = -1;
        if (s != null) {
            rxFrames.incrementAndGet();
            s.onFrame(type, seq, ts, frame, 0, total, (a.flags & 2) != 0);
        }
    }
}
