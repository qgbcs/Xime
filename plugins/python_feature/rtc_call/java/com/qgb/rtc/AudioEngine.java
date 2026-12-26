package com.qgb.rtc;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Process;

import java.util.ArrayDeque;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 16kHz 单声道 PCM16 实时语音：采集按 20ms 切帧裸传，播放侧做抖动缓冲。
 *
 * 不破音的三个关键点：
 *   1. 采集侧用累加器补齐整帧，不假设 read() 一次返回 320 个采样点；
 *   2. 播放侧先预缓 3 帧（60ms）再开声，欠载时补静音帧（而不是暂停音轨），
 *      避免每帧启停造成点击声；
 *   3. 队列超过 12 帧（240ms）丢最旧帧追赶延迟，不让延迟越积越大。
 */
public final class AudioEngine {

    public static final int RATE = 16000;
    public static final int FRAME_SAMPLES = 320;   // 20ms
    public static final int FRAME_BYTES = 640;
    public static final int PREBUFFER = 3;
    public static final int MAX_QUEUE = 12;

    public interface Sink {
        void onPcm(short[] samples, long tsMs);
    }

    private AudioRecord record;
    private AudioTrack track;
    private Thread capThread;
    private Thread playThread;
    private volatile boolean running;
    private volatile Sink sink;
    private volatile int mute;
    private volatile String error = "";
    private AudioManager am;

    private final ArrayDeque<short[]> queue = new ArrayDeque<short[]>();
    private final short[] silence = new short[FRAME_SAMPLES];
    private final AtomicLong capFrames = new AtomicLong();
    private final AtomicLong capErrors = new AtomicLong();
    private final AtomicLong playFrames = new AtomicLong();
    private final AtomicLong underruns = new AtomicLong();
    private final AtomicLong drops = new AtomicLong();

    public String error() {
        return error;
    }

    public void setSink(Sink s) {
        sink = s;
    }

    public void setMute(int m) {
        mute = m;
    }

    /** 免提/听筒切换：只改系统路由，不重建音轨，避免切换时断音。 */
    public void setSpeaker(int on) {
        try {
            if (am != null) {
                am.setSpeakerphoneOn(on != 0);
            }
        } catch (Throwable ignore) {
        }
    }

    public long stat(String name) {
        if ("capFrames".equals(name)) return capFrames.get();
        if ("capErrors".equals(name)) return capErrors.get();
        if ("playFrames".equals(name)) return playFrames.get();
        if ("underruns".equals(name)) return underruns.get();
        if ("drops".equals(name)) return drops.get();
        if ("queue".equals(name)) {
            synchronized (queue) {
                return queue.size();
            }
        }
        return 0;
    }

    // ------------------------------------------------------------------ 开户 / 关闭

    public void open(Context ctx) throws Exception {
        close();
        applyMode(ctx);
        openCapture();
        openPlayback();
        running = true;

        Thread c = new Thread(new Runnable() {
            public void run() {
                captureLoop();
            }
        }, "rtc-cap");
        c.setDaemon(true);
        capThread = c;
        c.start();

        Thread p = new Thread(new Runnable() {
            public void run() {
                playLoop();
            }
        }, "rtc-play");
        p.setDaemon(true);
        playThread = p;
        p.start();
    }

    private void applyMode(Context ctx) {
        try {
            am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
            if (am == null) {
                return;
            }
            am.setMode(AudioManager.MODE_IN_COMMUNICATION);
            am.setSpeakerphoneOn(true);
        } catch (Throwable e) {
            // 部分机型 / 后台限制下会拒绝，语音仍可用，只记日志
            error = "mode:" + e.getClass().getSimpleName();
        }
    }

    private void openCapture() throws Exception {
        int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT);
        int buf = Math.max(min, FRAME_BYTES * 4);
        AudioRecord r = null;
        try {
            r = new AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, buf);
            if (r.getState() != AudioRecord.STATE_INITIALIZED) {
                try {
                    r.release();
                } catch (Throwable ignore) {
                }
                r = null;
            }
        } catch (Throwable e) {
            r = null;
        }
        if (r == null) {
            // VOICE_COMMUNICATION 部分机型不支持（或无回声参考），退回普通麦克风
            r = new AudioRecord(MediaRecorder.AudioSource.MIC, RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, buf);
            if (r.getState() != AudioRecord.STATE_INITIALIZED) {
                try {
                    r.release();
                } catch (Throwable ignore) {
                }
                throw new IllegalStateException("AudioRecord 初始化失败");
            }
        }
        r.startRecording();
        record = r;
    }

    private void openPlayback() throws Exception {
        int min = AudioTrack.getMinBufferSize(RATE, AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT);
        int buf = Math.max(min, FRAME_BYTES * 3);
        AudioAttributes attr = new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build();
        AudioFormat fmt = new AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(RATE)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                .build();
        AudioTrack t;
        if (Build.VERSION.SDK_INT >= 26) {
            t = new AudioTrack.Builder()
                    .setAudioAttributes(attr)
                    .setAudioFormat(fmt)
                    .setBufferSizeInBytes(buf)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                    .build();
        } else {
            t = new AudioTrack(attr, fmt, buf, AudioTrack.MODE_STREAM,
                    AudioManager.AUDIO_SESSION_ID_GENERATE);
        }
        if (t.getState() != AudioTrack.STATE_INITIALIZED) {
            try {
                t.release();
            } catch (Throwable ignore) {
            }
            throw new IllegalStateException("AudioTrack 初始化失败");
        }
        t.play();
        track = t;
    }

    public void close() {
        running = false;
        Thread c = capThread;
        Thread p = playThread;
        capThread = null;
        playThread = null;
        if (c != null && c != Thread.currentThread()) {
            try {
                c.join(300);
            } catch (InterruptedException ignore) {
            }
        }
        if (p != null && p != Thread.currentThread()) {
            try {
                p.join(300);
            } catch (InterruptedException ignore) {
            }
        }
        AudioRecord r = record;
        record = null;
        if (r != null) {
            try {
                r.stop();
            } catch (Throwable ignore) {
            }
            try {
                r.release();
            } catch (Throwable ignore) {
            }
        }
        AudioTrack t = track;
        track = null;
        if (t != null) {
            try {
                t.pause();
            } catch (Throwable ignore) {
            }
            try {
                t.flush();
            } catch (Throwable ignore) {
            }
            try {
                t.release();
            } catch (Throwable ignore) {
            }
        }
        synchronized (queue) {
            queue.clear();
        }
        if (am != null) {
            try {
                am.setSpeakerphoneOn(false);
            } catch (Throwable ignore) {
            }
            try {
                am.setMode(AudioManager.MODE_NORMAL);
            } catch (Throwable ignore) {
            }
            am = null;
        }
    }

    // ------------------------------------------------------------------ 采集

    private void captureLoop() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        short[] tmp = new short[FRAME_SAMPLES];
        short[] acc = new short[FRAME_SAMPLES];
        int filled = 0;
        int bad = 0;
        while (running) {
            AudioRecord r = record;
            if (r == null) {
                break;
            }
            int n;
            try {
                n = r.read(tmp, 0, tmp.length);
            } catch (Throwable e) {
                error = "cap:" + e.getClass().getSimpleName() + ":" + e.getMessage();
                capErrors.incrementAndGet();
                break;
            }
            if (n <= 0) {
                if (n == AudioRecord.ERROR_DEAD_OBJECT || n == AudioRecord.ERROR_INVALID_OPERATION) {
                    capErrors.incrementAndGet();
                    error = "cap:read " + n;
                    break;
                }
                capErrors.incrementAndGet();
                // read 返 0 一般是麦克风被占：不能裸转，否则一个核直接飙满
                bad++;
                if (bad > 100) {
                    error = "cap:read 0（麦克风被占用）";
                    break;
                }
                try {
                    Thread.sleep(10);
                } catch (InterruptedException ignore) {
                }
                continue;
            }
            bad = 0;
            int off = 0;
            while (off < n) {
                int take = FRAME_SAMPLES - filled;
                if (take > n - off) {
                    take = n - off;
                }
                System.arraycopy(tmp, off, acc, filled, take);
                filled += take;
                off += take;
                if (filled < FRAME_SAMPLES) {
                    continue;
                }
                filled = 0;
                capFrames.incrementAndGet();
                Sink s = sink;
                if (s != null && mute == 0) {
                    s.onPcm(acc, System.nanoTime() / 1000000L);
                }
            }
        }
    }

    // ------------------------------------------------------------------ 播放

    public void enqueue(byte[] pcm, int off, int len) {
        if (pcm == null || len < FRAME_BYTES) {
            return;
        }
        short[] frame = new short[len / 2];
        for (int i = 0; i < frame.length; i++) {
            int lo = pcm[off + i * 2] & 0xFF;
            int hi = pcm[off + i * 2 + 1];
            frame[i] = (short) ((hi << 8) | lo);
        }
        synchronized (queue) {
            while (queue.size() >= MAX_QUEUE) {
                queue.pollFirst();
                drops.incrementAndGet();
            }
            queue.addLast(frame);
            queue.notifyAll();
        }
    }

    private void playLoop() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        boolean started = false;
        while (running) {
            AudioTrack t = track;
            if (t == null) {
                break;
            }
            short[] frame = null;
            synchronized (queue) {
                if (!started && queue.size() >= PREBUFFER) {
                    started = true;
                }
                if (started) {
                    frame = queue.pollFirst();
                }
            }
            if (!started) {
                try {
                    Thread.sleep(2);
                } catch (InterruptedException ignore) {
                }
                continue;
            }
            if (frame == null) {
                // 欠载：补等长静音，保持音轨连续，不出点击声
                underruns.incrementAndGet();
                frame = silence;
            }
            try {
                int w = t.write(frame, 0, frame.length);
                if (w < 0) {
                    error = "play:write " + w;
                    break;
                }
                playFrames.incrementAndGet();
            } catch (Throwable e) {
                error = "play:" + e.getClass().getSimpleName() + ":" + e.getMessage();
                break;
            }
        }
    }
}
