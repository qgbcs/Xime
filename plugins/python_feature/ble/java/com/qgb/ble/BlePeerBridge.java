package com.qgb.ble;

import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothGatt;
import android.bluetooth.BluetoothGattCallback;
import android.bluetooth.BluetoothGattCharacteristic;
import android.bluetooth.BluetoothGattDescriptor;
import android.bluetooth.BluetoothGattServer;
import android.bluetooth.BluetoothGattServerCallback;
import android.bluetooth.BluetoothGattService;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothProfile;
import android.bluetooth.le.AdvertiseCallback;
import android.bluetooth.le.AdvertiseData;
import android.bluetooth.le.AdvertiseSettings;
import android.bluetooth.le.BluetoothLeAdvertiser;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanFilter;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ConcurrentLinkedQueue;

/**
 * 手机间 BLE 消息桥：一边做 peripheral（广播 + GATT Server），一边做 central
 * （扫描 + GATT Client），数据用 4 字节大端长度前缀分帧。
 *
 * 只操作自己创建的 Advertiser / GattServer / BluetoothGatt 实例，不碰适配器开关
 * 和进程内已有的 GATT 连接（例如空调 BLE 链路）。所有回调都只塞事件队列，
 * Python 侧轮询取走，避免 Chaquopy 跨线程回调。
 */
public final class BlePeerBridge {

    private static final String TAG = "BlePeerBridge";
    private static final UUID CCCD = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");
    private static final int MAX_FRAME = 262144;
    private static final int MAX_EVENTS = 2048;
    private static final int MAX_CHUNK = 244;
    private static final int PACE_MS = 5;

    public static final String DEFAULT_SERVICE = "6d713a10-2b7e-4f1a-9f0d-6c1f2a3b4c5d";
    public static final String DEFAULT_RX = "6d713a11-2b7e-4f1a-9f0d-6c1f2a3b4c5d";
    public static final String DEFAULT_TX = "6d713a12-2b7e-4f1a-9f0d-6c1f2a3b4c5d";

    private static Context ctx;
    private static BluetoothManager manager;
    private static BluetoothAdapter adapter;
    private static UUID serviceUuid;
    private static UUID rxUuid;
    private static UUID txUuid;

    private static volatile String role = "idle";
    private static volatile String state = "idle";
    private static volatile String lastError = "";
    private static volatile int mtu = 23;
    private static volatile boolean subscribed = false;
    private static volatile boolean writing = false;
    private static volatile BluetoothDevice peer;
    private static volatile BluetoothGatt gatt;
    private static volatile BluetoothGattServer server;
    private static volatile BluetoothGattCharacteristic rxChar;
    private static volatile BluetoothGattCharacteristic txChar;
    private static volatile BluetoothLeAdvertiser advertiser;
    private static volatile BluetoothLeScanner scanner;
    private static volatile AdvertiseCallback advCallback;
    private static volatile ScanCallback scanCallback;

    private static final ConcurrentLinkedQueue<String> EVENTS = new ConcurrentLinkedQueue<String>();
    private static final ArrayDeque<byte[]> TXQ = new ArrayDeque<byte[]>();
    private static final Object SEND_LOCK = new Object();
    private static final ByteArrayOutputStream SERVER_IN = new ByteArrayOutputStream();
    private static final ByteArrayOutputStream CLIENT_IN = new ByteArrayOutputStream();
    private static final Handler MAIN = new Handler(Looper.getMainLooper());

    private BlePeerBridge() {
    }

    public static String buildTag() {
        return "ble-peer/3 chunk=244 pace=5";
    }

    // ------------------------------------------------------------------ 能力探测

    public static String caps(Object ctxObj) {
        JSONObject out = new JSONObject();
        try {
            Context c = (Context) ctxObj;
            out.put("sdk", Build.VERSION.SDK_INT);
            out.put("missing", missingPermissions(c));
            BluetoothManager bm = (BluetoothManager) c.getSystemService(Context.BLUETOOTH_SERVICE);
            BluetoothAdapter ad = bm == null ? null : bm.getAdapter();
            out.put("adapter", ad != null);
            if (ad != null) {
                out.put("enabled", ad.isEnabled());
                try {
                    out.put("name", ad.getName());
                } catch (Throwable t) {
                    out.put("name", "err:" + t);
                }
                out.put("multi_adv", ad.isMultipleAdvertisementSupported());
                try {
                    out.put("advertiser", ad.getBluetoothLeAdvertiser() != null);
                } catch (Throwable t) {
                    out.put("advertiser", "err:" + t);
                }
                try {
                    out.put("scanner", ad.getBluetoothLeScanner() != null);
                } catch (Throwable t) {
                    out.put("scanner", "err:" + t);
                }
            }
        } catch (Throwable t) {
            safePut(out, "error", String.valueOf(t));
        }
        return out.toString();
    }

    // ------------------------------------------------------------------ 服务端

    public static boolean startServer(Object ctxObj, String svc, String rx, String tx) {
        try {
            if (!init(ctxObj, svc, rx, tx)) {
                return false;
            }
            if (!missingPermissions(ctx).isEmpty()) {
                fail("缺少权限: " + missingPermissions(ctx));
                return false;
            }
            role = "server";
            state = "starting";
            lastError = "";
            emitState();

            server = manager.openGattServer(ctx, serverCallback);
            if (server == null) {
                fail("openGattServer 返回 null");
                return false;
            }
            BluetoothGattService svcObj = new BluetoothGattService(
                    serviceUuid, BluetoothGattService.SERVICE_TYPE_PRIMARY);
            rxChar = new BluetoothGattCharacteristic(rxUuid,
                    BluetoothGattCharacteristic.PROPERTY_WRITE
                            | BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE,
                    BluetoothGattCharacteristic.PERMISSION_WRITE);
            txChar = new BluetoothGattCharacteristic(txUuid,
                    BluetoothGattCharacteristic.PROPERTY_NOTIFY,
                    BluetoothGattCharacteristic.PERMISSION_READ);
            txChar.addDescriptor(new BluetoothGattDescriptor(CCCD,
                    BluetoothGattDescriptor.PERMISSION_READ
                            | BluetoothGattDescriptor.PERMISSION_WRITE));
            svcObj.addCharacteristic(rxChar);
            svcObj.addCharacteristic(txChar);
            if (!server.addService(svcObj)) {
                fail("addService 失败");
                return false;
            }
            startAdvertising();
            return true;
        } catch (Throwable t) {
            fail("startServer: " + t);
            return false;
        }
    }

    private static void startAdvertising() {
        try {
            advertiser = adapter.getBluetoothLeAdvertiser();
            if (advertiser == null) {
                fail("设备不支持 BLE 广播");
                return;
            }
            AdvertiseSettings settings = new AdvertiseSettings.Builder()
                    .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_LOW_LATENCY)
                    .setTxPowerLevel(AdvertiseSettings.ADVERTISE_TX_POWER_HIGH)
                    .setConnectable(true)
                    .build();
            AdvertiseData data = new AdvertiseData.Builder()
                    .addServiceUuid(new ParcelUuid(serviceUuid))
                    .setIncludeDeviceName(false)
                    .build();
            advCallback = new AdvertiseCallback() {
                @Override
                public void onStartSuccess(AdvertiseSettings settingsInEffect) {
                    state = peer == null ? "advertising" : "connected";
                    emitState();
                }

                @Override
                public void onStartFailure(int errorCode) {
                    fail("广播失败 code=" + errorCode);
                }
            };
            advertiser.startAdvertising(settings, data, advCallback);
        } catch (Throwable t) {
            fail("startAdvertising: " + t);
        }
    }

    private static void restartAdvertisingDelayed() {
        MAIN.postDelayed(new Runnable() {
            @Override
            public void run() {
                if ("server".equals(role)) {
                    startAdvertising();
                }
            }
        }, 500L);
    }

    private static final BluetoothGattServerCallback serverCallback = new BluetoothGattServerCallback() {
        @Override
        public void onConnectionStateChange(BluetoothDevice device, int status, int newState) {
            try {
                if (newState == BluetoothProfile.STATE_CONNECTED) {
                    peer = device;
                    subscribed = false;
                    state = "connected";
                    emitState();
                    emitPeer(device);
                } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                    peer = null;
                    subscribed = false;
                    state = "advertising";
                    clearTx();
                    emitDisconnected(status, newState);
                    emitState();
                    restartAdvertisingDelayed();
                }
            } catch (Throwable t) {
                fail("server conn: " + t);
            }
        }

        @Override
        public void onMtuChanged(BluetoothDevice device, int newMtu) {
            try {
                mtu = newMtu;
                emitMtu();
            } catch (Throwable t) {
                fail("server mtu: " + t);
            }
        }

        @Override
        public void onCharacteristicWriteRequest(BluetoothDevice device, int requestId,
                                                 BluetoothGattCharacteristic characteristic,
                                                 boolean preparedWrite, boolean responseNeeded,
                                                 int offset, byte[] value) {
            try {
                if (rxUuid.equals(characteristic.getUuid()) && value != null) {
                    feed(SERVER_IN, "server", value);
                }
                if (responseNeeded) {
                    server.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, offset, value);
                }
            } catch (Throwable t) {
                fail("server write: " + t);
                try {
                    if (responseNeeded) {
                        server.sendResponse(device, requestId, BluetoothGatt.GATT_FAILURE, offset, null);
                    }
                } catch (Throwable ignored) {
                }
            }
        }

        @Override
        public void onDescriptorWriteRequest(BluetoothDevice device, int requestId,
                                             BluetoothGattDescriptor descriptor,
                                             boolean preparedWrite, boolean responseNeeded,
                                             int offset, byte[] value) {
            try {
                if (CCCD.equals(descriptor.getUuid()) && value != null && value.length > 0) {
                    subscribed = (value[0] & 0x01) != 0;
                    emitState();
                    pump();
                }
                if (responseNeeded) {
                    server.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, offset, value);
                }
            } catch (Throwable t) {
                fail("server cccd: " + t);
                try {
                    if (responseNeeded) {
                        server.sendResponse(device, requestId, BluetoothGatt.GATT_FAILURE, offset, null);
                    }
                } catch (Throwable ignored) {
                }
            }
        }

        @Override
        public void onDescriptorReadRequest(BluetoothDevice device, int requestId,
                                            int offset, BluetoothGattDescriptor descriptor) {
            try {
                byte[] value = CCCD.equals(descriptor.getUuid())
                        ? (subscribed ? BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                        : BluetoothGattDescriptor.DISABLE_NOTIFICATION_VALUE)
                        : new byte[0];
                server.sendResponse(device, requestId, BluetoothGatt.GATT_SUCCESS, offset, value);
            } catch (Throwable t) {
                fail("server cccd read: " + t);
            }
        }

        @Override
        public void onNotificationSent(BluetoothDevice device, int status) {
            writing = false;
            if (status != BluetoothGatt.GATT_SUCCESS) {
                fail("notify status=" + status);
            }
            pace();
        }
    };

    // ------------------------------------------------------------------ 客户端

    public static boolean startClient(Object ctxObj, String svc, String rx, String tx, int scanMs) {
        try {
            if (!init(ctxObj, svc, rx, tx)) {
                return false;
            }
            if (!missingPermissions(ctx).isEmpty()) {
                fail("缺少权限: " + missingPermissions(ctx));
                return false;
            }
            role = "client";
            state = "scanning";
            lastError = "";
            emitState();

            scanner = adapter.getBluetoothLeScanner();
            if (scanner == null) {
                fail("getBluetoothLeScanner 返回 null");
                return false;
            }
            scanCallback = new ScanCallback() {
                @Override
                public void onScanResult(int callbackType, ScanResult result) {
                    if (!"scanning".equals(state) || result == null) {
                        return;
                    }
                    BluetoothDevice device = result.getDevice();
                    if (device == null) {
                        return;
                    }
                    stopScan();
                    connect(device);
                }

                @Override
                public void onScanFailed(int errorCode) {
                    fail("扫描失败 code=" + errorCode);
                }
            };
            ScanFilter filter = new ScanFilter.Builder()
                    .setServiceUuid(new ParcelUuid(serviceUuid))
                    .build();
            ScanSettings settings = new ScanSettings.Builder()
                    .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
                    .build();
            List<ScanFilter> filters = Collections.singletonList(filter);
            scanner.startScan(filters, settings, scanCallback);

            final int timeout = scanMs <= 0 ? 10000 : scanMs;
            new Thread(new Runnable() {
                @Override
                public void run() {
                    try {
                        Thread.sleep(timeout);
                    } catch (InterruptedException ignored) {
                    }
                    if ("scanning".equals(state)) {
                        stopScan();
                        fail("扫描超时（" + timeout + "ms 未发现对端）");
                    }
                }
            }, "ble-scan-timeout").start();
            return true;
        } catch (Throwable t) {
            fail("startClient: " + t);
            return false;
        }
    }

    private static void connect(BluetoothDevice device) {
        try {
            peer = device;
            state = "connecting";
            emitState();
            emitPeer(device);
            if (Build.VERSION.SDK_INT >= 23) {
                gatt = device.connectGatt(ctx, false, gattCallback, BluetoothDevice.TRANSPORT_LE);
            } else {
                gatt = device.connectGatt(ctx, false, gattCallback);
            }
            if (gatt == null) {
                fail("connectGatt 返回 null");
            }
        } catch (Throwable t) {
            fail("connect: " + t);
        }
    }

    private static final BluetoothGattCallback gattCallback = new BluetoothGattCallback() {
        @Override
        public void onConnectionStateChange(BluetoothGatt g, int status, int newState) {
            try {
                if (newState == BluetoothProfile.STATE_CONNECTED) {
                    state = "connected";
                    emitState();
                    try {
                        g.requestConnectionPriority(BluetoothGatt.CONNECTION_PRIORITY_HIGH);
                    } catch (Throwable ignored) {
                    }
                    if (!g.discoverServices()) {
                        fail("discoverServices 失败");
                    }
                } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                    state = "disconnected";
                    subscribed = false;
                    clearTx();
                    emitDisconnected(status, newState);
                    emitState();
                    closeGatt();
                }
            } catch (Throwable t) {
                fail("client conn: " + t);
            }
        }

        @Override
        public void onServicesDiscovered(BluetoothGatt g, int status) {
            try {
                if (status != BluetoothGatt.GATT_SUCCESS) {
                    fail("服务发现失败 status=" + status);
                    return;
                }
                BluetoothGattService svcObj = g.getService(serviceUuid);
                if (svcObj == null) {
                    fail("对端没有目标 service");
                    return;
                }
                rxChar = svcObj.getCharacteristic(rxUuid);
                txChar = svcObj.getCharacteristic(txUuid);
                if (rxChar == null || txChar == null) {
                    fail("对端缺少 RX/TX characteristic");
                    return;
                }
                if (!g.requestMtu(247)) {
                    enableNotify(g);
                } else {
                    MAIN.postDelayed(new Runnable() {
                        @Override
                        public void run() {
                            if ("connected".equals(state) && !subscribed) {
                                enableNotify(gatt);
                            }
                        }
                    }, 1500L);
                }
            } catch (Throwable t) {
                fail("onServicesDiscovered: " + t);
            }
        }

        @Override
        public void onMtuChanged(BluetoothGatt g, int newMtu, int status) {
            try {
                if (status == BluetoothGatt.GATT_SUCCESS) {
                    mtu = newMtu;
                    emitMtu();
                }
                enableNotify(g);
            } catch (Throwable t) {
                fail("client mtu: " + t);
            }
        }

        @Override
        public void onDescriptorWrite(BluetoothGatt g, BluetoothGattDescriptor descriptor, int status) {
            try {
                if (CCCD.equals(descriptor.getUuid())) {
                    if (status != BluetoothGatt.GATT_SUCCESS) {
                        fail("写 CCCD 失败 status=" + status);
                        return;
                    }
                    subscribed = true;
                    state = "ready";
                    emitState();
                    pump();
                }
            } catch (Throwable t) {
                fail("onDescriptorWrite: " + t);
            }
        }

        @Override
        public void onCharacteristicWrite(BluetoothGatt g, BluetoothGattCharacteristic characteristic, int status) {
            writing = false;
            if (status != BluetoothGatt.GATT_SUCCESS) {
                fail("写特征值失败 status=" + status);
            }
            pace();
        }

        @Override
        public void onCharacteristicChanged(BluetoothGatt g, BluetoothGattCharacteristic characteristic) {
            try {
                feed(CLIENT_IN, "client", characteristic.getValue());
            } catch (Throwable t) {
                fail("client notify: " + t);
            }
        }

        @Override
        public void onCharacteristicChanged(BluetoothGatt g, BluetoothGattCharacteristic characteristic, byte[] value) {
            // Android 13+ 走三参重载；不再回调父类，避免重复入队。
            try {
                feed(CLIENT_IN, "client", value);
            } catch (Throwable t) {
                fail("client notify3: " + t);
            }
        }
    };

    private static void enableNotify(BluetoothGatt g) {
        try {
            if (g == null || txChar == null) {
                return;
            }
            g.setCharacteristicNotification(txChar, true);
            BluetoothGattDescriptor descriptor = txChar.getDescriptor(CCCD);
            if (descriptor == null) {
                subscribed = true;
                state = "ready";
                emitState();
                pump();
                return;
            }
            descriptor.setValue(BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE);
            if (!g.writeDescriptor(descriptor)) {
                fail("writeDescriptor 返回 false");
            }
        } catch (Throwable t) {
            fail("enableNotify: " + t);
        }
    }

    // ------------------------------------------------------------------ 数据收发

    public static boolean send(String hex) {
        try {
            byte[] payload = fromHex(hex);
            if (payload.length > MAX_FRAME) {
                fail("消息过长: " + payload.length);
                return false;
            }
            byte[] frame = new byte[4 + payload.length];
            frame[0] = (byte) (payload.length >>> 24);
            frame[1] = (byte) (payload.length >>> 16);
            frame[2] = (byte) (payload.length >>> 8);
            frame[3] = (byte) payload.length;
            System.arraycopy(payload, 0, frame, 4, payload.length);
            int chunkSize = Math.min(MAX_CHUNK, Math.max(20, mtu - 3));
            synchronized (SEND_LOCK) {
                for (int off = 0; off < frame.length; off += chunkSize) {
                    int end = Math.min(frame.length, off + chunkSize);
                    TXQ.add(Arrays.copyOfRange(frame, off, end));
                }
            }
            pump();
            return true;
        } catch (Throwable t) {
            fail("send: " + t);
            return false;
        }
    }

    private static void pace() {
        MAIN.postDelayed(new Runnable() {
            @Override
            public void run() {
                pump();
            }
        }, PACE_MS);
    }

    private static void clearTx() {
        synchronized (SEND_LOCK) {
            TXQ.clear();
            writing = false;
        }
    }

    private static boolean canWrite() {
        if ("server".equals(role)) {
            return peer != null && server != null && txChar != null && subscribed;
        }
        return gatt != null && rxChar != null && "ready".equals(state);
    }

    private static void pump() {
        if (!canWrite()) {
            return;
        }
        byte[] chunk;
        synchronized (SEND_LOCK) {
            if (writing || TXQ.isEmpty()) {
                return;
            }
            writing = true;
            chunk = TXQ.poll();
        }
        try {
            boolean ok;
            if ("server".equals(role)) {
                txChar.setValue(chunk);
                ok = server.notifyCharacteristicChanged(peer, txChar, false);
            } else {
                rxChar.setWriteType(BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT);
                rxChar.setValue(chunk);
                ok = gatt.writeCharacteristic(rxChar);
            }
            if (!ok) {
                synchronized (SEND_LOCK) {
                    TXQ.addFirst(chunk);
                    writing = false;
                }
                fail("发起写失败（GATT 忙或未就绪）");
            }
        } catch (Throwable t) {
            synchronized (SEND_LOCK) {
                TXQ.addFirst(chunk);
                writing = false;
            }
            fail("pump: " + t);
        }
    }

    private static void feed(ByteArrayOutputStream buffer, String side, byte[] data) {
        if (data == null || data.length == 0) {
            return;
        }
        try {
            synchronized (buffer) {
                buffer.write(data);
                if (buffer.size() > MAX_FRAME + 4) {
                    buffer.reset();
                    fail(side + " 接收缓冲溢出");
                    return;
                }
                while (true) {
                    byte[] all = buffer.toByteArray();
                    if (all.length < 4) {
                        return;
                    }
                    int len = ((all[0] & 0xFF) << 24) | ((all[1] & 0xFF) << 16)
                            | ((all[2] & 0xFF) << 8) | (all[3] & 0xFF);
                    if (len <= 0 || len > MAX_FRAME) {
                        buffer.reset();
                        fail(side + " 帧长度非法: " + len);
                        return;
                    }
                    if (all.length < 4 + len) {
                        return;
                    }
                    byte[] payload = Arrays.copyOfRange(all, 4, 4 + len);
                    buffer.reset();
                    if (all.length > 4 + len) {
                        buffer.write(all, 4 + len, all.length - 4 - len);
                    }
                    JSONObject event = new JSONObject();
                    event.put("t", "msg");
                    event.put("side", side);
                    event.put("len", len);
                    event.put("hex", toHex(payload));
                    push(event);
                }
            }
        } catch (Throwable t) {
            fail("feed " + side + ": " + t);
        }
    }

    // ------------------------------------------------------------------ 轮询与状态

    public static String poll() {
        return EVENTS.poll();
    }

    public static String status() {
        JSONObject out = new JSONObject();
        try {
            out.put("role", role);
            out.put("state", state);
            out.put("mtu", mtu);
            out.put("subscribed", subscribed);
            out.put("peer", peer == null ? "" : peer.getAddress());
            out.put("queue", TXQ.size());
            out.put("events", EVENTS.size());
            out.put("error", lastError);
            out.put("sdk", Build.VERSION.SDK_INT);
            out.put("adapter", adapter != null && adapter.isEnabled());
        } catch (Throwable t) {
            safePut(out, "error", String.valueOf(t));
        }
        return out.toString();
    }

    public static void stop() {
        try {
            stopScan();
        } catch (Throwable ignored) {
        }
        try {
            if (advertiser != null && advCallback != null) {
                advertiser.stopAdvertising(advCallback);
            }
        } catch (Throwable ignored) {
        }
        closeGatt();
        try {
            if (server != null) {
                server.clearServices();
                server.close();
            }
        } catch (Throwable ignored) {
        }
        server = null;
        advertiser = null;
        advCallback = null;
        synchronized (SEND_LOCK) {
            TXQ.clear();
            writing = false;
        }
        synchronized (SERVER_IN) {
            SERVER_IN.reset();
        }
        synchronized (CLIENT_IN) {
            CLIENT_IN.reset();
        }
        role = "idle";
        state = "idle";
        subscribed = false;
        peer = null;
        mtu = 23;
        emitState();
    }

    // ------------------------------------------------------------------ 内部工具

    private static boolean init(Object ctxObj, String svc, String rx, String tx) {
        if (!(ctxObj instanceof Context)) {
            fail("context 参数不是 android.content.Context");
            return false;
        }
        stop();
        ctx = (Context) ctxObj;
        manager = (BluetoothManager) ctx.getSystemService(Context.BLUETOOTH_SERVICE);
        if (manager == null) {
            fail("BluetoothManager 不可用");
            return false;
        }
        adapter = manager.getAdapter();
        if (adapter == null) {
            fail("设备没有蓝牙适配器");
            return false;
        }
        if (!adapter.isEnabled()) {
            fail("蓝牙未开启");
            return false;
        }
        try {
            serviceUuid = UUID.fromString(svc == null || svc.isEmpty() ? DEFAULT_SERVICE : svc);
            rxUuid = UUID.fromString(rx == null || rx.isEmpty() ? DEFAULT_RX : rx);
            txUuid = UUID.fromString(tx == null || tx.isEmpty() ? DEFAULT_TX : tx);
        } catch (Throwable t) {
            fail("UUID 参数非法: " + t);
            return false;
        }
        lastError = "";
        return true;
    }

    private static void stopScan() {
        BluetoothLeScanner sc = scanner;
        ScanCallback cb = scanCallback;
        scanner = null;
        scanCallback = null;
        if (sc != null && cb != null) {
            sc.stopScan(cb);
        }
    }

    private static void closeGatt() {
        BluetoothGatt g = gatt;
        gatt = null;
        if (g != null) {
            try {
                g.disconnect();
            } catch (Throwable ignored) {
            }
            try {
                g.close();
            } catch (Throwable ignored) {
            }
        }
    }

    private static String missingPermissions(Context c) {
        if (Build.VERSION.SDK_INT < 31) {
            return "";
        }
        String[] names = new String[]{
                "android.permission.BLUETOOTH_SCAN",
                "android.permission.BLUETOOTH_CONNECT",
                "android.permission.BLUETOOTH_ADVERTISE"
        };
        StringBuilder missing = new StringBuilder();
        for (String name : names) {
            try {
                if (c.checkSelfPermission(name) != PackageManager.PERMISSION_GRANTED) {
                    if (missing.length() > 0) {
                        missing.append(",");
                    }
                    missing.append(name);
                }
            } catch (Throwable t) {
                if (missing.length() > 0) {
                    missing.append(",");
                }
                missing.append(name).append("(err)");
            }
        }
        return missing.toString();
    }

    private static void emitState() {
        try {
            JSONObject event = new JSONObject();
            event.put("t", "state");
            event.put("role", role);
            event.put("state", state);
            event.put("mtu", mtu);
            event.put("subscribed", subscribed);
            push(event);
        } catch (Throwable ignored) {
        }
    }

    private static void emitPeer(BluetoothDevice device) {
        try {
            JSONObject event = new JSONObject();
            event.put("t", "peer");
            event.put("addr", device.getAddress());
            event.put("name", device.getName() == null ? "" : device.getName());
            push(event);
        } catch (Throwable ignored) {
        }
    }

    private static void emitMtu() {
        try {
            JSONObject event = new JSONObject();
            event.put("t", "mtu");
            event.put("mtu", mtu);
            push(event);
        } catch (Throwable ignored) {
        }
    }

    private static void emitDisconnected(int status, int newState) {
        try {
            lastError = "disconnected status=" + status + " newState=" + newState;
            JSONObject event = new JSONObject();
            event.put("t", "disconnected");
            event.put("status", status);
            event.put("new_state", newState);
            push(event);
        } catch (Throwable ignored) {
        }
    }

    private static void fail(String message) {
        lastError = message == null ? "unknown" : message;
        try {
            Log.w(TAG, lastError);
            JSONObject event = new JSONObject();
            event.put("t", "error");
            event.put("msg", lastError);
            push(event);
        } catch (Throwable ignored) {
        }
        if (!"connected".equals(state) && !"ready".equals(state)) {
            state = "error";
        }
        emitState();
    }

    private static void push(JSONObject event) {
        EVENTS.add(event.toString());
        while (EVENTS.size() > MAX_EVENTS) {
            EVENTS.poll();
        }
    }

    private static void safePut(JSONObject obj, String key, String value) {
        try {
            obj.put(key, value);
        } catch (Throwable ignored) {
        }
    }

    private static String toHex(byte[] data) {
        if (data == null) {
            return "";
        }
        StringBuilder sb = new StringBuilder(data.length * 2);
        for (byte b : data) {
            sb.append(Character.forDigit((b >> 4) & 0x0F, 16));
            sb.append(Character.forDigit(b & 0x0F, 16));
        }
        return sb.toString();
    }

    private static byte[] fromHex(String hex) {
        if (hex == null) {
            return new byte[0];
        }
        String s = hex.trim();
        if ((s.length() & 1) != 0) {
            throw new IllegalArgumentException("hex 长度必须是偶数");
        }
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i++) {
            int hi = Character.digit(s.charAt(i * 2), 16);
            int lo = Character.digit(s.charAt(i * 2 + 1), 16);
            if (hi < 0 || lo < 0) {
                throw new IllegalArgumentException("hex 字符非法");
            }
            out[i] = (byte) ((hi << 4) | lo);
        }
        return out;
    }
}
