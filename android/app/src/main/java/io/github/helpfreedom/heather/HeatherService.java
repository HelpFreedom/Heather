package io.github.helpfreedom.heather;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.RemoteInput;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.Bundle;
import android.os.IBinder;
import android.util.Log;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.Map;

/** Постоянная связь с Хизер: соединение, её голос, микрофон разговора, уведомления. */
public class HeatherService extends Service {
    private static final String TAG = "HeatherService";
    static final String ACTION_HUSH = "io.github.helpfreedom.heather.HUSH";
    static final String ACTION_TALK_OFF = "io.github.helpfreedom.heather.TALK_OFF";
    static final String ACTION_REPLY = "io.github.helpfreedom.heather.REPLY";
    static final String ACTION_RECONNECT = "io.github.helpfreedom.heather.RECONNECT";
    static final String KEY_REPLY = "reply";
    private static final String CH_STATUS = "status";
    private static final String CH_TALK = "talk";
    private static final String CH_MSG = "messages";
    private static final int ID_STATUS = 1, ID_MSG = 2;

    /** Экран чата (MainActivity) — получатель сообщений, пока он открыт. */
    interface Ui {
        void deliver(JSONObject m);
        void unpaired(String why);
    }

    private static HeatherService instance;
    static HeatherService get() { return instance; }

    Prefs prefs;
    Tunnel tunnel;
    Link link;
    Outbox outbox;
    Talk talk;
    VoiceRoute voiceRoute;
    Mp3Player voice;
    private volatile Ui ui;
    private volatile boolean uiVisible;
    private volatile boolean talkOn, walk;
    private volatile boolean talkRequested;
    private String listenState = "";
    private String linkText = "соединяюсь…";
    private boolean linkUp;
    private ConnectivityManager.NetworkCallback netCb;
    private final Map<Integer, Fetch> fetches = new HashMap<>();
    private int fetchSeq = 1;
    private final StringBuilder msgLines = new StringBuilder();

    @Override public void onCreate() {
        super.onCreate();
        instance = this;
        prefs = new Prefs(this);
        outbox = new Outbox(this, prefs, new Outbox.Port() {
            public boolean send(JSONObject cmd) { return HeatherService.this.send(cmd); }
            public void changed() {
                Ui u = ui;
                if (u != null) u.deliver(outbox.state());
            }
        });
        tunnel = new Tunnel(this);
        voiceRoute = new VoiceRoute(this, prefs, this::updateVoiceOutput);
        talk = new Talk(this, voiceRoute, (pcm, len) -> link != null && link.sendAudio(pcm, len));
        voice = new Mp3Player(voiceRoute, sid -> {
            talk.herVoice(false);
            send(new Obj().put("cmd", "played").put("sid", sid));
        });
        channels();
        startFg();
        link = new Link(this, prefs, tunnel, new Link.Sink() {
            @Override public void onJson(JSONObject m) { onMessage(m); }
            @Override public void onBinary(byte[] f) { onFrame(f); }
            @Override public void onLink(boolean up, String text) { onLinkState(up, text); }
            @Override public void onUnpaired(String why) {
                stopTalk();
                Ui u = ui;
                if (u != null) u.unpaired(why);
            }
        });
        MainActivity a = MainActivity.chatScreen();          // экран открылся раньше сервиса
        if (a != null) { attach(a); uiVisible = a.isVisible(); }
        link.start();
        ConnectivityManager cm = getSystemService(ConnectivityManager.class);
        netCb = new ConnectivityManager.NetworkCallback() {
            @Override public void onAvailable(Network n) { link.kick(); }
            @Override public void onLost(Network n) { link.lost(n); }
        };
        // Домашняя сеть может оставаться вторичной рядом с мобильным интернетом.
        cm.registerNetworkCallback(new NetworkRequest.Builder()
                .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                .addTransportType(NetworkCapabilities.TRANSPORT_ETHERNET)
                .build(), netCb);
        // ключ и NodeId туннеля — заранее: при сопряжении компьютер внесёт узел в список
        if (prefs.nodeId() == null) new Thread(() -> {
            String id = tunnel.nodeId();
            if (id != null) prefs.setNodeId(id);
        }, "node-id").start();
    }

    @Override public int onStartCommand(Intent i, int flags, int startId) {
        String a = i != null ? i.getAction() : null;
        if (ACTION_HUSH.equals(a)) {
            voice.stop();
            talk.interruptVoice();
            send(new Obj().put("cmd", "hush"));
        }
        else if (ACTION_TALK_OFF.equals(a)) {
            requestMode(new Obj().put("cmd", "set_mode").put("mode", "both"));
        } else if (ACTION_REPLY.equals(a)) {
            Bundle r = RemoteInput.getResultsFromIntent(i);
            CharSequence t = r != null ? r.getCharSequence(KEY_REPLY) : null;
            if (t != null && t.toString().trim().length() > 0) {
                String draft = i.getStringExtra("draft");
                if (draft == null) draft = java.util.UUID.randomUUID().toString();
                boolean ok = outbox.enqueue(new Obj().put("cmd", "send").put("draft", draft).put("text", t.toString()), false);
                getSystemService(NotificationManager.class).cancel(ID_MSG);
                if (!ok) notifyMessage("Не удалось сохранить ответ в очереди.");
            }
        } else if (ACTION_RECONNECT.equals(a)) link.reconnect();
        return START_STICKY;
    }

    @Override public void onDestroy() {
        instance = null;
        stopTalk();
        outbox.close();
        link.stop();
        try { getSystemService(ConnectivityManager.class).unregisterNetworkCallback(netCb); } catch (Exception ignored) { }
        super.onDestroy();
    }

    @Override public IBinder onBind(Intent i) { return null; }

    // ------------------------------------------------------------------ экран
    void attach(Ui u) { ui = u; }
    void detach(Ui u) { if (ui == u) ui = null; }

    void setVisible(boolean v) {
        uiVisible = v;
        if (v) {
            getSystemService(NotificationManager.class).cancel(ID_MSG);
            msgLines.setLength(0);
            send(new Obj().put("cmd", "view").put("view", "chat"));
        }
    }

    void updateVoiceOutput() {
        if (instance != this) return;
        if (talkOn) startFg();
        Ui u = ui;
        if (u != null) u.deliver(new Obj().put("type", "voice_output"));
    }

    boolean linkUp() { return linkUp; }
    String linkText() { return linkText; }
    boolean talkOn() { return talkOn; }
    boolean walk() { return walk; }

    boolean send(JSONObject m) { return link != null && link.sendJson(m); }

    // ------------------------------------------------------------------ от компьютера
    private void onMessage(JSONObject m) {
        String t = m.optString("type");
        if (("attachment".equals(t) || "draft_result".equals(t)) && outbox.receipt(m)) return;
        switch (t) {
            case "talk":
                if (m.optBoolean("on")) startTalk(m.optBoolean("walk"));
                else stopTalk(m.optBoolean("switching"));
                return;
            case "audio_begin":
                talk.herVoice(true);
                voice.begin(m.optInt("sid"));
                return;
            case "audio_end":
                voice.end(m.optInt("sid"));
                return;
            case "audio_stop":
                voice.stop();
                talk.herVoice(false);
                return;
            case "message": {
                JSONObject msg = m.optJSONObject("message");
                // мини-логи авторежима приходят по одному каждые пару минут: в чате они есть,
                // а уведомлениями не сыплются
                if (msg != null && "heather".equals(msg.optString("role")) && !uiVisible && !talkOn
                        && !"auto".equals(msg.optString("source"))) {
                    notifyMessage(msg.optString("text"));
                }
                break;
            }
            case "unread":
                if (m.optInt("count") == 0) {             // прочитано (здесь или за компьютером)
                    getSystemService(NotificationManager.class).cancel(ID_MSG);
                    msgLines.setLength(0);
                }
                break;
            case "listen":
                listenState = m.optString("state");
                if (talkOn) startFg();
                break;
            case "mode": {
                String mode = m.optString("mode");
                if ((talkOn || talkRequested) && !"voice".equals(mode) && !"walk".equals(mode)) stopTalk();
                break;
            }
            case "file_end":
            case "file_error":
                fileDone(m);
                return;
        }
        Ui u = ui;
        if (u != null) u.deliver(m);
    }

    private void onFrame(byte[] f) {
        if (f.length < 5) return;
        int id = ((f[1] & 0xff) << 24) | ((f[2] & 0xff) << 16) | ((f[3] & 0xff) << 8) | (f[4] & 0xff);
        if (f[0] == Frames.M) voice.feed(id, f, 5, f.length - 5);
        else if (f[0] == Frames.F) fileChunk(id, f, 5, f.length - 5);
    }

    private void onLinkState(boolean up, String text) {
        linkUp = up;
        linkText = text;
        outbox.link(up);
        if (!up) {
            voice.stop();                               // её голос оборвался вместе со связью
            talk.herVoice(false);
            failFetches();
        }
        startFg();
        Ui u = ui;
        if (u != null) {
            u.deliver(new Obj().put("type", "link").put("up", up).put("text", text));
            // связь (вновь) есть — свежая история и портрет: всё, что было без связи, догоняем
            if (up) {
                send(new Obj().put("cmd", "ready"));
                if (uiVisible) send(new Obj().put("cmd", "view").put("view", "chat"));
            }
        }
    }

    // ------------------------------------------------------------------ разговор
    private synchronized void startTalk(boolean w) {
        if (!talkRequested) {
            send(new Obj().put("cmd", "set_mode").put("mode", "both"));
            return;
        }
        walk = w;
        if (!talkOn) {
            if (!talk.start()) {
                talkRequested = false;
                Log.w(TAG, "микрофон не открылся");
                send(new Obj().put("cmd", "set_mode").put("mode", "both"));
                return;
            }
            talkOn = true;
        }
        startFg();
        Ui u = ui;
        if (u != null) u.deliver(new Obj().put("type", "talk").put("on", true).put("walk", walk));
    }

    synchronized boolean requestMode(JSONObject m) {
        String mode = m.optString("mode");
        boolean wantsTalk = "voice".equals(mode) || "walk".equals(mode);
        if (!wantsTalk) stopTalk();
        boolean sent = send(m);
        talkRequested = wantsTalk && sent;
        return sent;
    }

    synchronized void stopTalk() {
        stopTalk(false);
    }

    private synchronized void stopTalk(boolean switching) {
        if (!switching) talkRequested = false;
        boolean was = talkOn;
        talkOn = false;
        voice.stop();
        talk.stop();
        if (was) startFg();
        Ui u = ui;
        if (u != null) u.deliver(new Obj().put("type", "talk").put("on", false));
    }

    // ------------------------------------------------------------------ файлы из чата
    private static final class Fetch {
        File tmp, done;
        FileOutputStream os;
        String error;
        boolean finished;
    }

    /** Файл из её media/ (по пути на компьютере) — в кэш приложения. Блокирует до 2 мин. */
    File fetch(String path) {
        File dir = new File(getCacheDir(), "files");
        dir.mkdirs();
        String name = new File(path).getName().replaceAll("[^\\p{L}\\p{N}._ -]", "_");
        File done = new File(dir, sha1(path) + "-" + name);
        if (done.exists() && done.length() > 0) return done;
        Fetch f = new Fetch();
        int rid;
        synchronized (fetches) {
            rid = fetchSeq++;
            f.done = done;
            f.tmp = new File(dir, done.getName() + ".part");
            try { f.os = new FileOutputStream(f.tmp); } catch (Exception e) { return null; }
            fetches.put(rid, f);
        }
        if (!send(new Obj().put("cmd", "fetch").put("rid", rid).put("path", path))) {
            synchronized (fetches) { fetches.remove(rid); }
            close(f);
            f.tmp.delete();
            return null;
        }
        synchronized (f) {
            long end = System.currentTimeMillis() + 120_000;
            while (!f.finished && System.currentTimeMillis() < end) {
                try { f.wait(500); } catch (InterruptedException e) { break; }
            }
        }
        synchronized (fetches) { fetches.remove(rid); }
        if (f.finished && f.error == null && f.tmp.renameTo(done)) return done;
        close(f);
        f.tmp.delete();
        return null;
    }

    private void fileChunk(int rid, byte[] b, int off, int len) {
        Fetch f;
        synchronized (fetches) { f = fetches.get(rid); }
        if (f == null) return;
        try { f.os.write(b, off, len); } catch (Exception e) { f.error = "не записался"; }
    }

    private void fileDone(JSONObject m) {
        Fetch f;
        synchronized (fetches) { f = fetches.get(m.optInt("rid")); }
        if (f == null) return;
        if ("file_error".equals(m.optString("type"))) f.error = m.optString("text");
        close(f);
        synchronized (f) { f.finished = true; f.notifyAll(); }
    }

    private void failFetches() {
        synchronized (fetches) {
            for (Fetch f : fetches.values()) {
                f.error = "связь оборвалась";
                synchronized (f) { f.finished = true; f.notifyAll(); }
            }
        }
    }

    private static void close(Fetch f) {
        try { if (f.os != null) f.os.close(); } catch (Exception ignored) { }
    }

    private static String sha1(String s) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-1").digest(s.getBytes("UTF-8"));
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < 8; i++) sb.append(String.format("%02x", d[i]));
            return sb.toString();
        } catch (Exception e) {
            return Integer.toHexString(s.hashCode());
        }
    }

    // ------------------------------------------------------------------ уведомления
    private void channels() {
        NotificationManager nm = getSystemService(NotificationManager.class);
        NotificationChannel st = new NotificationChannel(CH_STATUS, "Связь с компьютером", NotificationManager.IMPORTANCE_MIN);
        st.setShowBadge(false);
        nm.createNotificationChannel(st);
        NotificationChannel tk = new NotificationChannel(CH_TALK, "Разговор — микрофон открыт", NotificationManager.IMPORTANCE_LOW);
        tk.setShowBadge(false);
        nm.createNotificationChannel(tk);
        NotificationChannel ms = new NotificationChannel(CH_MSG, "Сообщения Хизер", NotificationManager.IMPORTANCE_HIGH);
        ms.setLockscreenVisibility(Notification.VISIBILITY_PRIVATE);
        nm.createNotificationChannel(ms);
    }

    private PendingIntent openApp() {
        Intent i = new Intent(this, MainActivity.class).setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        return PendingIntent.getActivity(this, 0, i, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private PendingIntent action(String a, int req) {
        return PendingIntent.getService(this, req, new Intent(this, HeatherService.class).setAction(a),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static final Map<String, String> LISTEN_RU = new HashMap<>();
    static {
        LISTEN_RU.put("loading", "загружаю слух…");
        LISTEN_RU.put("listening", "слушаю");
        LISTEN_RU.put("hearing", "слышу тебя…");
        LISTEN_RU.put("waiting", "жду, договаривай…");
        LISTEN_RU.put("held", "подожду");
        LISTEN_RU.put("muted", "говорит — микрофон глух");
        LISTEN_RU.put("nolink", "нет связи — жду");
    }

    /** Постоянное уведомление: пока разговор — красный микрофон и кнопки (не смахнуть). */
    private synchronized void startFg() {
        Notification n;
        if (talkOn) {
            String st = talk.muted() ? "микрофон отключён" : linkUp ? LISTEN_RU.getOrDefault(listenState, "микрофон открыт") : "нет связи — жду";
            n = new Notification.Builder(this, CH_TALK)
                    .setSmallIcon(R.drawable.ic_mic)
                    .setColor(0xFFEB4034).setColorized(true)
                    .setContentTitle(walk ? "Прогулка с Хизер — микрофон открыт" : "Разговор с Хизер — микрофон открыт")
                    .setContentText(st + (voiceRoute.status().isEmpty() ? "" : " · " + voiceRoute.status()))
                    .setContentIntent(openApp())
                    .setOngoing(true)
                    .addAction(new Notification.Action.Builder(null, "Замолчи", action(ACTION_HUSH, 1)).build())
                    .addAction(new Notification.Action.Builder(null, "Выключить", action(ACTION_TALK_OFF, 2)).build())
                    .build();
        } else {
            n = new Notification.Builder(this, CH_STATUS)
                    .setSmallIcon(R.drawable.ic_stat)
                    .setContentTitle("Хизер")
                    .setContentText(linkUp ? "на связи · " + linkText : linkText)
                    .setContentIntent(openApp())
                    .setOngoing(true)
                    .build();
        }
        int type = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
                | (talkOn ? ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE : 0);
        try {
            startForeground(ID_STATUS, n, type);
        } catch (Exception e) {
            Log.w(TAG, "startForeground: " + e);
        }
    }

    /** Она написала (а экран чата закрыт): уведомление с ответом из шторки. */
    private void notifyMessage(String text) {
        String t = text == null ? "" : text
                .replaceAll("(?i)\\[img:[^\\]|\\n]*\\|([^\\]\\n]+)\\]", "🖼 $1")   // картинка с подписью
                .replaceAll("(?i)\\[img:[^\\]\\n]*\\]", "🖼")
                .replaceAll("\\[[a-z ]{1,30}\\]", "").trim();
        if (t.length() > 600) t = t.substring(0, 600) + "…";
        if (msgLines.length() > 0) msgLines.append("\n\n");
        msgLines.append(t);
        RemoteInput ri = new RemoteInput.Builder(KEY_REPLY).setLabel("Ответить Хизер").build();
        PendingIntent pi = PendingIntent.getService(this, 3,
                new Intent(this, HeatherService.class).setAction(ACTION_REPLY)
                        .putExtra("draft", java.util.UUID.randomUUID().toString()),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
        Notification n = new Notification.Builder(this, CH_MSG)
                .setSmallIcon(R.drawable.ic_stat)
                .setContentTitle("Хизер")
                .setContentText(t)
                .setStyle(new Notification.BigTextStyle().bigText(msgLines.toString()))
                .setContentIntent(openApp())
                .setAutoCancel(true)
                .setVisibility(Notification.VISIBILITY_PRIVATE)
                .addAction(new Notification.Action.Builder(null, "Ответить", pi).addRemoteInput(ri).build())
                .build();
        getSystemService(NotificationManager.class).notify(ID_MSG, n);
    }

    /** JSONObject с put без checked-исключений. */
    static final class Obj extends JSONObject {
        @Override public Obj put(String k, Object v) {
            try { super.put(k, v); } catch (Exception ignored) { }
            return this;
        }
        @Override public Obj put(String k, int v) {
            try { super.put(k, v); } catch (Exception ignored) { }
            return this;
        }
        @Override public Obj put(String k, boolean v) {
            try { super.put(k, v); } catch (Exception ignored) { }
            return this;
        }
    }
}
