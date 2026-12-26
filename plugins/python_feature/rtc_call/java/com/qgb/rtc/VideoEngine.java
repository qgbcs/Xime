package com.qgb.rtc;

import android.content.Context;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CameraMetadata;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Size;
import android.view.Surface;

import java.nio.ByteBuffer;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 视频链路：Camera2 → MediaCodec 硬编 H.264 → RtcNet 分片发送；
 * 收到的整帧 → MediaCodec 硬解 → SurfaceView。
 *
 * 全程 Surface 直通（零拷贝），Python 只负责开始/停止与统计。
 * 解码队列满或解码器拿不到输入缓冲时**直接丢帧**——通话场景下延迟比完整更重要。
 */
public final class VideoEngine {

    public interface Sink {
        /** 编码出一帧（Annex-B，关键帧自带 SPS/PPS）。 */
        void onEncoded(byte[] data, int off, int len, boolean key);

        /** 首次拿到 SPS/PPS，用于发给对端配置解码器。 */
        void onCsd(byte[] csd);
    }

    private static final String MIME = "video/avc";
    private static final int DEC_QUEUE_MAX = 6;

    /** 0=前置 1=后置；同一条链路只负责一个方向，双流就开两个实例。 */
    private final int cam;

    private volatile boolean running;
    private volatile Sink sink;
    private volatile String error = "";

    private int width;
    private int height;
    private int fps;
    private int kbps;

    // 编码
    private MediaCodec encoder;
    private Surface encSurface;
    private CameraDevice camera;
    private CameraCaptureSession session;
    private String camId = "";
    private CaptureRequest.Builder reqBuilder;
    private volatile boolean torch;
    /** 只解码不采集：本机只看对端这一路（自己不推）时用，省电也不占相机。 */
    private volatile boolean decodeOnly;
    private HandlerThread camThread;
    private Handler camHandler;
    private Thread encThread;

    // 解码
    private MediaCodec decoder;
    private Thread decThread;
    private byte[] csd;
    private boolean decHasCsd;
    private Surface remoteSurface;
    private final Object decLock = new Object();
    private final ArrayDeque<byte[]> decQueue = new ArrayDeque<byte[]>();

    private final AtomicLong encFrames = new AtomicLong();
    private final AtomicLong encBytes = new AtomicLong();
    private final AtomicLong encErrors = new AtomicLong();
    private final AtomicLong decFrames = new AtomicLong();
    private final AtomicLong decDrops = new AtomicLong();
    private final AtomicLong decErrors = new AtomicLong();

    // 编解码耗时（毫秒，指数平滑）：采集→编码输出、入队→解码出图
    private final AtomicLong encMs = new AtomicLong(-1);
    private final AtomicLong decMs = new AtomicLong(-1);
    private volatile long decInNs = 0;
    /** 最后一次成功渲染的时间戳：判断“对端此刻是否真的在推这一路”（累计帧数会残留）。 */
    private volatile long decLastMs = 0;

    public VideoEngine(int camIndex) {
        cam = camIndex == 1 ? 1 : 0;
    }

    public int cam() {
        return cam;
    }

    public void setSink(Sink s) {
        sink = s;
    }

    public String error() {
        return error;
    }

    public int width() {
        return width;
    }

    public int height() {
        return height;
    }

    public byte[] csd() {
        return csd;
    }

    public boolean torch() {
        return torch;
    }

    public boolean decodeOnly() {
        return decodeOnly;
    }

    /** 当前解码输出面（调试用：判断黑屏是没绑面还是面已失效）。 */
    public Surface remoteSurface() {
        return remoteSurface;
    }

    /** 只建解码器：本机不采集，仅把对端这一路画到 remote Surface 上。 */
    public void openDecodeOnly(Surface remote) {
        running = true;
        decodeOnly = true;
        width = 640;
        height = 480;
        remoteSurface = remote;
        if (remote != null) {
            openDecoderWithCsd(remote);
        }
    }

    /** 手电筒：走 repeating request 的 FLASH_MODE，不额外占相机。 */
    public synchronized void setTorch(boolean on) {
        if (decodeOnly) {
            error = "这一路没有相机";
            return;
        }
        try {
            CaptureRequest.Builder b = reqBuilder;
            CameraCaptureSession s = session;
            if (b == null || s == null) {
                error = "相机还没准备好";
                return;
            }
            b.set(CaptureRequest.FLASH_MODE,
                    on ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
            s.setRepeatingRequest(b.build(), null, camHandler);
            torch = on;
            error = "";
        } catch (Throwable e) {
            error = "torch:" + e.getClass().getSimpleName();
        }
    }

    public long stat(String name) {
        if ("encFrames".equals(name)) return encFrames.get();
        if ("encBytes".equals(name)) return encBytes.get();
        if ("encErrors".equals(name)) return encErrors.get();
        if ("decFrames".equals(name)) return decFrames.get();
        if ("decLastMs".equals(name)) return decLastMs;
        if ("decDrops".equals(name)) return decDrops.get();
        if ("decErrors".equals(name)) return decErrors.get();
        if ("encMs".equals(name)) return encMs.get();
        if ("decMs".equals(name)) return decMs.get();
        return 0;
    }

    // ------------------------------------------------------------------ 启动

    /**
     * @param preview 本机预览 Surface，可为 null
     * @param remote  对端画面 Surface，可为 null（纯发送）
     */
    public void open(Context ctx, Surface preview, Surface remote,
                     int wantW, int wantH, int wantFps, int wantKbps) throws Exception {
        fps = wantFps <= 0 ? 15 : wantFps;
        kbps = wantKbps <= 0 ? 500 : wantKbps;
        running = true;
        startCamThread();

        CameraManager cm = (CameraManager) ctx.getSystemService(Context.CAMERA_SERVICE);
        String id = pickCamera(cm, cam);
        camId = id;
        CameraCharacteristics ch = cm.getCameraCharacteristics(id);
        StreamConfigurationMap map = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        if (map == null) {
            throw new IllegalStateException("摄像头不支持 Surface 输出");
        }
        Size[] sizes = map.getOutputSizes(android.graphics.SurfaceTexture.class);
        Size pick = chooseSize(sizes, wantW, wantH);
        width = pick.getWidth();
        height = pick.getHeight();
        remoteSurface = remote;

        openEncoder();
        openDecoder(remote);

        final CountDownLatch openLatch = new CountDownLatch(1);
        cm.openCamera(id, new CameraDevice.StateCallback() {
            @Override
            public void onOpened(CameraDevice d) {
                camera = d;
                openLatch.countDown();
            }

            @Override
            public void onDisconnected(CameraDevice d) {
                error = "摄像头被占用";
                openLatch.countDown();
            }

            @Override
            public void onError(CameraDevice d, int code) {
                error = "camera:" + code;
                openLatch.countDown();
            }
        }, camHandler);
        if (!openLatch.await(4, TimeUnit.SECONDS)) {
            throw new IllegalStateException("打开摄像头超时");
        }
        if (camera == null) {
            throw new IllegalStateException(error.length() > 0 ? error : "摄像头打不开");
        }

        List<Surface> outs = new ArrayList<Surface>();
        outs.add(encSurface);
        if (preview != null) {
            outs.add(preview);
        }
        final CountDownLatch cfgLatch = new CountDownLatch(1);
        camera.createCaptureSession(outs, new CameraCaptureSession.StateCallback() {
            @Override
            public void onConfigured(CameraCaptureSession s) {
                session = s;
                cfgLatch.countDown();
            }

            @Override
            public void onConfigureFailed(CameraCaptureSession s) {
                error = "预览会话配置失败";
                cfgLatch.countDown();
            }
        }, camHandler);
        if (!cfgLatch.await(4, TimeUnit.SECONDS) || session == null) {
            throw new IllegalStateException(error.length() > 0 ? error : "预览会话超时");
        }

        CaptureRequest.Builder builder = camera.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
        builder.addTarget(encSurface);
        if (preview != null) {
            builder.addTarget(preview);
        }
        builder.set(CaptureRequest.CONTROL_MODE, CameraMetadata.CONTROL_MODE_AUTO);
        // 不钉帧率时相机会按出厂默认（多为 15~30 变动）跑，编码器却按 fps 消费，
        // 多出来的帧全积在编码器输入队列里：encMs 一路涨到 90ms，画面越来越滞后。
        // 把相机帧率钉成和编码器一致，队列只有 1 帧，延迟才会稳定。
        android.util.Range<Integer> fpsRange = pickFpsRange(
                ch.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES), fps);
        if (fpsRange != null) {
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, fpsRange);
        }
        builder.set(CaptureRequest.FLASH_MODE,
                torch ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
        reqBuilder = builder;
        session.setRepeatingRequest(builder.build(), null, camHandler);

        encThread = new Thread(new Runnable() {
            public void run() {
                drainEncoder();
            }
        }, "rtc-venc");
        encThread.setDaemon(true);
        encThread.start();
    }

    // ------------------------------------------------------------------ 编码

    private void openEncoder() throws Exception {
        MediaFormat fmt = MediaFormat.createVideoFormat(MIME, width, height);
        fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        fmt.setInteger(MediaFormat.KEY_BIT_RATE, kbps * 1000);
        fmt.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
        // 1 秒一个关键帧：局域网丢一个包也能很快恢复
        fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        try {
            fmt.setInteger(MediaFormat.KEY_BITRATE_MODE,
                    MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR);
        } catch (Throwable ignore) {
        }
        try {
            fmt.setInteger("prepend-sps-pps-to-idr-frames", 1);
        } catch (Throwable ignore) {
        }
        encoder = MediaCodec.createEncoderByType(MIME);
        encoder.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        encSurface = encoder.createInputSurface();
        encoder.start();
    }

    private void drainEncoder() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (running) {
            MediaCodec c = encoder;
            if (c == null) {
                break;
            }
            int idx;
            try {
                idx = c.dequeueOutputBuffer(info, 20000);
            } catch (Throwable e) {
                encErrors.incrementAndGet();
                error = "enc:" + e.getClass().getSimpleName();
                break;
            }
            if (idx == MediaCodec.INFO_TRY_AGAIN_LATER) {
                continue;
            }
            if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                grabCsd(c.getOutputFormat());
                continue;
            }
            if (idx < 0) {
                continue;
            }
            try {
                ByteBuffer out = c.getOutputBuffer(idx);
                boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                boolean cfg = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0;
                if (out != null && info.size > 0) {
                    out.position(info.offset);
                    out.limit(info.offset + info.size);
                    byte[] data = new byte[info.size];
                    out.get(data);
                    if (cfg) {
                        pushCsd(data);
                    } else {
                        if (key && csd == null) {
                            pushCsd(extractCsd(data));
                        }
                        // 采集→编码完成：编码器输出的 pts 就是相机帧的时间戳
                        if (info.presentationTimeUs > 0) {
                            long ms = (System.nanoTime() / 1000L - info.presentationTimeUs) / 1000L;
                            if (ms >= 0 && ms < 2000) {
                                long old = encMs.get();
                                encMs.set(old < 0 ? ms : (old * 7 + ms) / 8);
                            }
                        }
                        encFrames.incrementAndGet();
                        encBytes.addAndGet(data.length);
                        Sink s = sink;
                        if (s != null) {
                            s.onEncoded(data, 0, data.length, key);
                        }
                    }
                }
            } catch (Throwable e) {
                encErrors.incrementAndGet();
            } finally {
                try {
                    c.releaseOutputBuffer(idx, false);
                } catch (Throwable ignore) {
                }
            }
        }
    }

    private void grabCsd(MediaFormat fmt) {
        try {
            ByteBuffer b = fmt.getByteBuffer("csd-0");
            if (b != null) {
                byte[] out = new byte[b.remaining()];
                b.get(out);
                pushCsd(out);
            }
        } catch (Throwable ignore) {
        }
    }

    /** 从关键帧里挑出 SPS(7)/PPS(8) 拼成 csd-0。 */
    private static byte[] extractCsd(byte[] frame) {
        int sps = -1;
        int pps = -1;
        int end = -1;
        int i = 0;
        while (i + 4 <= frame.length) {
            if (frame[i] == 0 && frame[i + 1] == 0 && frame[i + 2] == 0 && frame[i + 3] == 1) {
                int type = frame[i + 4] & 0x1F;
                if (type == 7) {
                    sps = i;
                } else if (type == 8) {
                    pps = i;
                } else if (sps >= 0 && pps >= 0) {
                    end = i;
                    break;
                }
                i += 4;
            } else {
                i++;
            }
        }
        if (sps < 0 || pps < 0) {
            return null;
        }
        if (end < 0) {
            end = frame.length;
        }
        byte[] out = new byte[end - sps];
        System.arraycopy(frame, sps, out, 0, out.length);
        return out;
    }

    private synchronized void pushCsd(byte[] data) {
        if (data == null || data.length == 0 || csd != null) {
            return;
        }
        csd = data;
        Sink s = sink;
        if (s != null) {
            try {
                s.onCsd(data);
            } catch (Throwable ignore) {
            }
        }
    }

    // ------------------------------------------------------------------ 解码

    private void openDecoder(Surface remote) {
        if (remote == null) {
            return;
        }
        // 没 csd 也先试一把：部分解码器能吃带内 SPS/PPS，不行就等 setCsd 重建
        openDecoderWithCsd(remote);
    }

    private void startDecThread() {
        decThread = new Thread(new Runnable() {
            public void run() {
                decodeLoop();
            }
        }, "rtc-vdec");
        decThread.setDaemon(true);
        decThread.start();
    }

    private void openDecoderWithCsd(Surface remote) {
        try {
            MediaFormat fmt = MediaFormat.createVideoFormat(MIME, width, height);
            if (csd != null) {
                fmt.setByteBuffer("csd-0", ByteBuffer.wrap(csd));
            }
            decoder = MediaCodec.createDecoderByType(MIME);
            decoder.configure(fmt, remote, null, 0);
            decoder.start();
            decHasCsd = csd != null;
        } catch (Throwable e) {
            decErrors.incrementAndGet();
            error = "dec-open:" + e.getClass().getSimpleName() + ":" + e.getMessage();
            decoder = null;
            return;
        }
        startDecThread();
    }

    /**
     * 页面重建后 SurfaceView 会换一个新的 Surface：解码输出必须重绑，
     * 否则解码器还在往已销毁的 Surface 上画，屏幕上永远是黑的。
     * 推流那一路也一样（编码器不动，只重建解码器）。
     */
    public synchronized boolean bindRemote(Surface remote) {
        if (remote == null || remote == remoteSurface) {
            return false;
        }
        remoteSurface = remote;
        MediaCodec old = decoder;
        decoder = null;
        Thread t = decThread;
        decThread = null;
        try {
            if (t != null) {
                t.join(300);
            }
        } catch (InterruptedException ignore) {
        }
        try {
            if (old != null) {
                old.stop();
            }
        } catch (Throwable ignore) {
        }
        try {
            if (old != null) {
                old.release();
            }
        } catch (Throwable ignore) {
        }
        synchronized (decLock) {
            decQueue.clear();
        }
        openDecoderWithCsd(remote);
        return true;
    }

    /** 对端 SPS/PPS 迟到：之前没 csd 建的解码器根本出不了图，重建一个。 */
    public synchronized void setCsd(byte[] data) {
        if (data == null || data.length == 0) {
            return;
        }
        boolean same = csd != null && java.util.Arrays.equals(csd, data);
        csd = data;
        if (same || decoder == null || decHasCsd) {
            return;
        }
        MediaCodec old = decoder;
        decoder = null;
        Thread t = decThread;
        decThread = null;
        try {
            if (t != null) {
                t.join(300);
            }
        } catch (InterruptedException ignore) {
        }
        try {
            if (old != null) {
                old.stop();
            }
        } catch (Throwable ignore) {
        }
        try {
            if (old != null) {
                old.release();
            }
        } catch (Throwable ignore) {
        }
        synchronized (decLock) {
            decQueue.clear();
        }
        if (running && remoteSurface != null) {
            openDecoderWithCsd(remoteSurface);
        }
    }

    public void onRemoteFrame(byte[] data, int off, int len, boolean key) {
        if (!running || len <= 0) {
            return;
        }
        synchronized (decLock) {
            if (decoder == null) {
                decDrops.incrementAndGet();
                return;
            }
            while (decQueue.size() >= DEC_QUEUE_MAX) {
                decQueue.pollFirst();
                decDrops.incrementAndGet();
            }
            byte[] copy = new byte[len];
            System.arraycopy(data, off, copy, 0, len);
            decQueue.addLast(copy);
            decLock.notifyAll();
        }
    }

    private void decodeLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (running) {
            byte[] frame = null;
            synchronized (decLock) {
                if (decQueue.isEmpty()) {
                    try {
                        decLock.wait(50);
                    } catch (InterruptedException ignore) {
                    }
                }
                if (!decQueue.isEmpty()) {
                    frame = decQueue.pollFirst();
                }
            }
            if (frame == null) {
                continue;
            }
            MediaCodec c = decoder;
            if (c == null) {
                break;
            }
            try {
                int idx = c.dequeueInputBuffer(0L);
                if (idx < 0) {
                    // 解码器忙：这一帧不要了，堆积只会让画面越来越慢
                    decDrops.incrementAndGet();
                    continue;
                }
                ByteBuffer in = c.getInputBuffer(idx);
                if (in == null || frame.length > in.capacity()) {
                    c.queueInputBuffer(idx, 0, 0, 0, 0);
                    decDrops.incrementAndGet();
                    continue;
                }
                in.clear();
                in.put(frame);
                decInNs = System.nanoTime();
                c.queueInputBuffer(idx, 0, frame.length,
                        System.nanoTime() / 1000L, 0);
            } catch (Throwable e) {
                decErrors.incrementAndGet();
                error = "dec:" + e.getClass().getSimpleName();
                continue;
            }
            while (true) {
                int out;
                try {
                    out = c.dequeueOutputBuffer(info, 0L);
                } catch (Throwable e) {
                    decErrors.incrementAndGet();
                    break;
                }
                if (out == MediaCodec.INFO_TRY_AGAIN_LATER) {
                    break;
                }
                if (out < 0) {
                    continue;
                }
                try {
                    c.releaseOutputBuffer(out, true);
                    long queued = decInNs;
                    if (queued > 0) {
                        long ms = (System.nanoTime() - queued) / 1000000L;
                        if (ms >= 0 && ms < 1000) {
                            long old = decMs.get();
                            decMs.set(old < 0 ? ms : (old * 7 + ms) / 8);
                        }
                    }
                    decFrames.incrementAndGet();
                    decLastMs = System.currentTimeMillis();
                } catch (Throwable ignore) {
                }
            }
        }
    }

    // ------------------------------------------------------------------ 关闭

    public void close() {
        running = false;
        if (torch) {
            // 相机会话关掉后灯可能还亮着，先显式熄灭
            setTorch(false);
        }
        reqBuilder = null;
        decodeOnly = false;
        torch = false;
        camId = "";
        synchronized (decLock) {
            decQueue.clear();
            decLock.notifyAll();
        }
        try {
            CameraCaptureSession s = session;
            session = null;
            if (s != null) {
                s.stopRepeating();
                s.close();
            }
        } catch (Throwable ignore) {
        }
        try {
            CameraDevice d = camera;
            camera = null;
            if (d != null) {
                d.close();
            }
        } catch (Throwable ignore) {
        }
        try {
            if (encThread != null) {
                encThread.join(400);
            }
        } catch (InterruptedException ignore) {
        }
        try {
            if (decThread != null) {
                decThread.join(400);
            }
        } catch (InterruptedException ignore) {
        }
        encThread = null;
        decThread = null;
        try {
            if (encoder != null) {
                encoder.stop();
            }
        } catch (Throwable ignore) {
        }
        try {
            if (encoder != null) {
                encoder.release();
            }
        } catch (Throwable ignore) {
        }
        encoder = null;
        try {
            if (encSurface != null) {
                encSurface.release();
            }
        } catch (Throwable ignore) {
        }
        encSurface = null;
        try {
            if (decoder != null) {
                decoder.stop();
            }
        } catch (Throwable ignore) {
        }
        try {
            if (decoder != null) {
                decoder.release();
            }
        } catch (Throwable ignore) {
        }
        decoder = null;
        HandlerThread t = camThread;
        camThread = null;
        camHandler = null;
        if (t != null) {
            try {
                t.quitSafely();
            } catch (Throwable ignore) {
            }
        }
        csd = null;
    }

    // ------------------------------------------------------------------ 工具

    private void startCamThread() {
        if (camThread != null) {
            return;
        }
        HandlerThread t = new HandlerThread("rtc-cam");
        t.start();
        camThread = t;
        camHandler = new Handler(t.getLooper());
    }

    public static String pickCamera(CameraManager cm, int want) throws CameraAccessException {
        String[] ids = cm.getCameraIdList();
        int facing = want == 1 ? CameraCharacteristics.LENS_FACING_BACK
                : CameraCharacteristics.LENS_FACING_FRONT;
        for (String id : ids) {
            Integer f = cm.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.LENS_FACING);
            if (f != null && f == facing) {
                return id;
            }
        }
        // 没有对应朝向的（部分平板）退回到第一个
        for (String id : ids) {
            Integer f = cm.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.LENS_FACING);
            if (f != null && f == CameraCharacteristics.LENS_FACING_FRONT) {
                return id;
            }
        }
        return ids.length > 0 ? ids[0] : "0";
    }

    /** 挑一个上限正好等于目标帧率的 AE 区间；没有就退回包含该帧率的最窄区间。 */
    private static android.util.Range<Integer> pickFpsRange(
            android.util.Range<Integer>[] ranges, int want) {
        if (ranges == null || ranges.length == 0) {
            return null;
        }
        android.util.Range<Integer> best = null;
        for (android.util.Range<Integer> r : ranges) {
            if (r == null || r.getUpper() != want) {
                continue;
            }
            if (best == null || r.getLower() > best.getLower()) {
                best = r;
            }
        }
        if (best != null) {
            return best;
        }
        int span = Integer.MAX_VALUE;
        for (android.util.Range<Integer> r : ranges) {
            if (r == null || r.getLower() > want || r.getUpper() < want) {
                continue;
            }
            if (r.getUpper() - r.getLower() < span) {
                span = r.getUpper() - r.getLower();
                best = r;
            }
        }
        return best;
    }

    /** 取面积最接近、且和期望宽高比一致的尺寸（4:3 / 16:9 不要串味）。 */
    private static Size chooseSize(Size[] sizes, int wantW, int wantH) {
        if (sizes == null || sizes.length == 0) {
            return new Size(wantW, wantH);
        }
        long want = (long) wantW * wantH;
        double ratio = wantW >= wantH ? (double) wantW / wantH : (double) wantH / wantW;
        Size best = null;
        long bestDiff = Long.MAX_VALUE;
        for (Size s : sizes) {
            int w = s.getWidth();
            int h = s.getHeight();
            if (w > 1920 || h > 1920) {
                continue;
            }
            double r = w >= h ? (double) w / h : (double) h / w;
            if (Math.abs(r - ratio) > 0.08) {
                continue;
            }
            long diff = Math.abs((long) w * h - want);
            if (diff < bestDiff) {
                bestDiff = diff;
                best = s;
            }
        }
        if (best == null) {
            best = sizes[0];
        }
        return best;
    }
}
