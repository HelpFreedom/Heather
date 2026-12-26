package io.github.helpfreedom.heather;

import android.content.Context;
import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStreamReader;

/** heather-tunnel (iroh p2p) как процесс: connect — локальный порт, за которым компьютер;
 *  id — постоянный NodeId телефона (компьютер пускает в туннель только его). */
final class Tunnel {
    private static final String TAG = "HeatherTunnel";
    private final Context ctx;
    private Process proc;
    private volatile int port;
    volatile String path;            // direct | relay | mixed
    private String ticket;

    Tunnel(Context c) { ctx = c.getApplicationContext(); }

    private File bin() { return new File(ctx.getApplicationInfo().nativeLibraryDir, "libheathertunnel.so"); }
    private String keyPath() { return new File(ctx.getFilesDir(), "iroh_phone.key").getAbsolutePath(); }
    boolean available() { return bin().exists(); }

    /** NodeId телефона (создаёт ключ 0600 при первом вызове). Блокирует до ~10 с. */
    String nodeId() {
        if (!available()) return null;
        try {
            Process p = new ProcessBuilder(bin().getAbsolutePath(), "id", "--secret-file", keyPath()).start();
            String id = null;
            try (BufferedReader r = new BufferedReader(new InputStreamReader(p.getInputStream()))) {
                String line;
                while ((line = r.readLine()) != null) {
                    try {
                        JSONObject j = new JSONObject(line);
                        if ("id".equals(j.optString("event"))) { id = j.optString("node_id", null); break; }
                    } catch (Exception ignored) { }
                }
            }
            p.destroy();
            return id;
        } catch (Exception e) {
            Log.w(TAG, "id: " + e);
            return null;
        }
    }

    /** Порт туннеля до компьютера (запускает при необходимости); 0 — ещё не готов. */
    synchronized int ensure(String t) {
        if (proc != null && proc.isAlive() && t.equals(ticket)) return port;
        stop();
        if (!available()) return 0;
        try {
            // --ticket=… одним аргументом: значение не спутается с флагом (без shell)
            proc = new ProcessBuilder(bin().getAbsolutePath(), "connect", "--ticket=" + t,
                    "--listen", "127.0.0.1:0", "--secret-file", keyPath()).start();
        } catch (Exception e) {
            Log.w(TAG, "start: " + e);
            return 0;
        }
        ticket = t;
        final Process p = proc;
        Thread th = new Thread(() -> {
            try (BufferedReader r = new BufferedReader(new InputStreamReader(p.getInputStream()))) {
                String line;
                while ((line = r.readLine()) != null) {
                    try {
                        JSONObject j = new JSONObject(line);
                        String ev = j.optString("event");
                        if ("ready".equals(ev)) port = j.optInt("port", 0);
                        else if ("path".equals(ev)) path = j.optString("path", null);
                        else if ("error".equals(ev)) Log.i(TAG, j.optString("message"));
                    } catch (Exception ignored) { }
                }
            } catch (Exception ignored) { }
            synchronized (Tunnel.this) { if (proc == p) { proc = null; port = 0; path = null; } }
        }, "tunnel-io");
        th.setDaemon(true);
        th.start();
        return 0;
    }

    synchronized void stop() {
        if (proc != null) { proc.destroy(); proc = null; }
        port = 0;
        path = null;
        ticket = null;
    }
}
