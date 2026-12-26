package io.github.helpfreedom.heather;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Base64;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.util.UUID;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;

/** Одна подтверждаемая отправка за раз. Смена сопряжения изолирует и черновик, и очередь. */
final class Outbox {
    interface Port {
        boolean send(JSONObject cmd);
        void changed();
    }
    private final SharedPreferences data;
    private final Prefs prefs;
    private final Port port;
    private final File dir;
    private final ScheduledThreadPoolExecutor worker = new ScheduledThreadPoolExecutor(1);
    private boolean online;
    private String sending = "";
    private long sequence;
    private static final String LOCAL = "localUpload";

    Outbox(Context context, Prefs prefs, Port port) {
        data = context.getSharedPreferences("outgoing", Context.MODE_PRIVATE);
        this.prefs = prefs;
        this.port = port;
        dir = new File(context.getFilesDir(), "outgoing");
        worker.execute(this::clean);
    }

    private String key() { return prefs.device() + "@" + prefs.fp(); }
    private JSONArray read(String key) {
        try { return new JSONArray(data.getString(key, "[]")); }
        catch (Exception error) { throw new IllegalStateException("Повреждена очередь", error); }
    }

    synchronized void draft(String value) {
        if (prefs.paired() && value.length() <= 250000)
            data.edit().putString("draft:" + key(), value).apply();
    }

    synchronized String draft() {
        return prefs.paired() ? data.getString("draft:" + key(), "") : "";
    }

    synchronized JSONObject state() {
        JSONArray queued = read(key());
        JSONObject first = queued.optJSONObject(0);
        return new HeatherService.Obj().put("type", "outbox").put("pending", queued.length())
                .put("blocked", first != null && first.optBoolean("blocked"))
                .put("head", first == null ? "" : first.optString("draft"));
    }

    synchronized boolean enqueue(JSONObject message, boolean fromEditor) {
        if (!prefs.paired() || !"send".equals(message.optString("cmd")) ||
                message.optString("text").length() > 20000 || message.optString("draft").isEmpty()) return false;
        String key = key();
        JSONArray queued = read(key);
        if (queued.length() >= 200) return false;
        for (int n = 0; n < queued.length(); n++)
            if (message.optString("draft").equals(queued.optJSONObject(n).optString("draft"))) return true;
        SharedPreferences.Editor editor = data.edit().putString(key, queued.put(message).toString());
        if (fromEditor) editor.remove("draft:" + key);
        if (!editor.commit()) return false;
        port.changed();
        pump();
        return true;
    }

    synchronized void link(boolean up) {
        online = up;
        sending = "";
        if (up) pump();
    }

    private void pump() {
        if (!online || !sending.isEmpty() || !prefs.paired() || worker.isShutdown()) return;
        String key = key();
        JSONObject msg = read(key).optJSONObject(0);
        if (msg == null || msg.optBoolean("blocked")) return;
        JSONArray files = msg.optJSONArray("attachments");
        long attempt = ++sequence;
        if (files != null) for (int i = 0; i < files.length(); i++) {
            JSONObject file = files.optJSONObject(i);
            if (file != null && file.has(LOCAL)) {
                sending = "out-" + UUID.randomUUID();
                String token = sending;
                worker.execute(() -> {
                    try {
                        File source = local(file.getString(LOCAL));
                        if (source.length() > 25L * 1024 * 1024) throw new java.io.IOException();
                        byte[] bytes = new byte[(int)source.length()];
                        try (java.io.DataInputStream in = new java.io.DataInputStream(new FileInputStream(source))) {
                            in.readFully(bytes);
                        }
                        transmit(attempt, key, new HeatherService.Obj().put("cmd", "attach_data").put("token", token)
                                .put("name", file.optString("name")).put("mime", file.optString("mime"))
                                .put("b64", Base64.encodeToString(bytes, Base64.NO_WRAP)));
                    } catch (Exception error) {
                        receipt(new HeatherService.Obj().put("type", "attachment").put("token", token));
                    }
                });
                return;
            }
        }
        sending = msg.optString("draft");
        transmit(attempt, key, msg);
    }

    private synchronized void transmit(long attempt, String key, JSONObject message) {
        if (!online || sequence != attempt || !key.equals(key()) || worker.isShutdown()) return;
        boolean sent = port.send(message);
        worker.schedule(() -> {
            synchronized (this) {
                if (attempt == sequence) {
                    sending = "";
                    pump();
                }
            }
        }, sent ? 45 : 3, TimeUnit.SECONDS);
    }

    synchronized boolean receipt(JSONObject ack) {
        boolean file = "attachment".equals(ack.optString("type"));
        String id = ack.optString(file ? "token" : "draft");
        if (id.isEmpty() || !sending.equals(id)) return file && id.startsWith("out-");
        String key = key();
        JSONArray queued = read(key);
        JSONObject msg = queued.optJSONObject(0);
        if (msg == null) return false;
        File remove = null;
        try {
            if (!file && ack.optBoolean("ok")) queued.remove(0);
            else if (file && ack.optJSONObject("att") != null) {
                JSONArray files = msg.getJSONArray("attachments");
                for (int i = 0; i < files.length(); i++) {
                    JSONObject f = files.getJSONObject(i);
                    if (!f.has(LOCAL)) continue;
                    remove = local(f.getString(LOCAL));
                    files.put(i, ack.getJSONObject("att"));
                    break;
                }
            } else msg.put("blocked", true);
        } catch (Exception e) { return true; }
        if (!data.edit().putString(key, queued.toString()).commit()) return true;
        if (remove != null) remove.delete();
        sending = "";
        ++sequence;
        port.changed();
        pump();
        return true;
    }

    synchronized void retry(String id, boolean discard) {
        String key = key();
        JSONArray queue = read(key);
        JSONObject msg = queue.optJSONObject(0);
        if (msg == null || !msg.optBoolean("blocked") || !id.equals(msg.optString("draft"))) return;
        if (discard) queue.remove(0);
        else msg.remove("blocked");
        if (data.edit().putString(key, queue.toString()).commit()) {
            port.changed();
            pump();
        }
    }

    private File local(String id) {
        if (!id.matches("[a-f0-9-]{36}")) throw new IllegalArgumentException();
        return new File(dir, id);
    }

    JSONObject stage(InputStream input, String name, String type) throws java.io.IOException {
        dir.mkdirs();
        String id = UUID.randomUUID().toString();
        File saved = local(id);
        int size = 0;
        try (FileOutputStream output = new FileOutputStream(saved)) {
            byte[] buffer = new byte[65536];
            int n;
            while ((n = input.read(buffer)) > 0) {
                size += n;
                if (size > 25 * 1024 * 1024) throw new java.io.IOException("file too large");
                output.write(buffer, 0, n);
            }
            output.getFD().sync();
        } catch (java.io.IOException e) { saved.delete(); throw e; }
        return new HeatherService.Obj().put(LOCAL, id).put("name", name).put("mime", type == null ? "" : type)
                .put("size", size);
    }

    private synchronized void clean() {
        File[] files = dir.listFiles();
        if (files == null) return;
        String refs = data.getAll().toString();
        for (File f : files)
            if (f.lastModified() < System.currentTimeMillis() - 86400000 && !refs.contains(f.getName())) f.delete();
    }

    synchronized void close() { online = false; worker.shutdownNow(); }
}
