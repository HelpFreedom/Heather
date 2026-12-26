package io.github.helpfreedom.heather;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.SocketTimeoutException;
import java.util.LinkedHashSet;
import java.util.Set;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import javax.net.ssl.SSLSocket;

/** Связь с компьютером. Два пути в зависимости от режима и доступных сетей.
 *    * дома — напрямую по Wi-Fi (адрес находит UDP-маяк; сокеты привязаны к сети Wi-Fi, чтобы
 *      работало и когда телефон считает главной мобильную сеть);
 *    * через интернет — туннель iroh (переживает смену Wi-Fi ↔ мобильная сеть), только если
 *      на компьютере выбрано «везде».
 *  «Везде»: сначала туннель, не вышло — домашняя сеть. «Только дома»: домашняя сеть. Что
 *  выбрано на компьютере, телефон узнаёт от маяка и при входе, а не только из своей памяти:
 *  22.11 компьютер переключили на «только дома», телефон об этом не узнал и час стучался в
 *  закрытый туннель, стоя рядом.
 *  Всегда TLS с пиннингом отпечатка и вход по токену. */
final class Link {
    private static final String TAG = "HeatherLink";

    interface Sink {
        void onJson(JSONObject m);
        void onBinary(byte[] frame);                 // [0] — вид (M/F), дальше данные
        void onLink(boolean up, String text);
        void onUnpaired(String why);
    }

    private static final long TUNNEL_FAIL_MEMORY_MS = 10 * 60 * 1000;

    private final ConnectivityManager cm;
    private final Prefs prefs;
    private final Tunnel tunnel;
    private final Sink sink;
    private final LinkedBlockingQueue<byte[]> out = new LinkedBlockingQueue<>(400);
    private final LinkedBlockingQueue<Boolean> changed = new LinkedBlockingQueue<>(1);
    private volatile Network localNetwork;
    private volatile boolean running;
    private volatile boolean up;
    private volatile boolean viaTunnel;
    private volatile SSLSocket sock;
    private volatile boolean firstLogin = true;      // приложение только что запущено
    private volatile long tunnelFailedAt;            // когда туннель не дозвонился (0 — не было)
    private Thread thread;

    Link(Context c, Prefs p, Tunnel t, Sink s) {
        cm = c.getSystemService(ConnectivityManager.class);
        prefs = p; tunnel = t; sink = s;
    }

    boolean up() { return up; }

    String route() {
        if (!viaTunnel) return "дома, по Wi-Fi";
        String p = tunnel.path;
        return "relay".equals(p) ? "через интернет (релей)" : "direct".equals(p)
                ? "через интернет (напрямую)" : "через интернет";
    }

    synchronized void start() {
        if (running) return;
        running = true;
        thread = new Thread(this::loop, "heather-link");
        thread.start();
    }

    synchronized void stop() {
        running = false;
        closeSock();
        if (thread != null) thread.interrupt();
        tunnel.stop();
    }

    /** Сигнал не теряется, даже если пришёл между проверкой сети и ожиданием. */
    void kick() { changed.offer(true); }

    void lost(Network n) {
        if (n.equals(localNetwork)) closeSock();
        kick();
    }

    /** Сменился выбор «только дома / везде» или адрес. */
    void reconnect() { closeSock(); kick(); }

    private void awaitChange(long ms) {
        if (!running) return;
        try { changed.poll(ms, TimeUnit.MILLISECONDS); }
        catch (InterruptedException ignored) { }
    }

    boolean sendJson(JSONObject m) {
        if (!up) return false;
        return out.offer(Frames.json(m.toString()));
    }

    /** Звук: при заторе выбрасывается (лучше потерять 40 мс, чем копить задержку). */
    boolean sendAudio(byte[] pcm, int len) {
        if (!up || out.size() > 50) return false;
        return out.offer(Frames.frame(Frames.A, pcm, 0, len));
    }

    private void closeSock() {
        SSLSocket s = sock;
        if (s != null) { try { s.close(); } catch (IOException ignored) { } }
    }

    // ------------------------------------------------------------------ цикл
    private void loop() {
        long backoff = 1000;
        boolean waiting = false;
        while (running) {
            if (!prefs.paired()) { waiting = false; awaitChange(2000); continue; }
            Network local = wifi();
            String ticket = prefs.internet() && tunnel.available() ? prefs.ticket() : null;
            if (local == null && ticket == null) {
                if (!waiting) sink.onLink(false, "Жду домашнюю сеть (Wi-Fi или Ethernet)");
                waiting = true;
                backoff = 1000;
                awaitChange(60000);   // страховка на случай пропущенного уведомления Android
                continue;
            }
            waiting = false;
            long t0 = System.currentTimeMillis();
            String why = "нет сети";
            try {
                session(local, ticket);
            } catch (UnpairedException e) {
                sink.onUnpaired(e.getMessage());
                why = e.getMessage();
            } catch (Exception e) {
                why = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                Log.i(TAG, "связь: " + why);
                if (e instanceof java.net.SocketTimeoutException) why = "компьютер не ответил вовремя";
                else if (e instanceof javax.net.ssl.SSLException) why = "не удалось установить защищённое соединение";
                else if (e instanceof java.net.ConnectException) why = "компьютер не принимает подключение";
                else if (e instanceof java.net.UnknownHostException) why = "не удалось найти компьютер";
                else if (e instanceof java.net.NoRouteToHostException) why = "нет маршрута до компьютера";
                else if (e instanceof java.io.EOFException) why = "соединение закрыто";
                else if (!why.matches("[а-яА-ЯёЁ —…]+")) why = "соединение прервалось";
            } finally {
                boolean was = up;
                up = false;
                out.clear();
                closeSock();
                sock = null;
                localNetwork = null;
                if (running) sink.onLink(false, why + (was ? " · переподключаюсь…" : " · соединяюсь…"));
            }
            if (!running) break;
            if (System.currentTimeMillis() - t0 > 15000) backoff = 1000;
            awaitChange(backoff);
            backoff = Math.min(backoff * 2, 15000);
        }
    }

    /** Что ответил маяк: адрес компьютера и что на нём выбрано (home | everywhere | ""). */
    private static final class Found {
        final String host, net;
        Found(String h, String n) { host = h; net = n; }
    }

    /** Сеть Wi-Fi (или кабель), даже если главная у телефона сейчас мобильная. */
    private Network wifi() {
        try {
            for (Network n : cm.getAllNetworks()) {
                NetworkCapabilities c = cm.getNetworkCapabilities(n);
                if (c != null && !c.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
                        && (c.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                        || c.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET))) return n;
            }
        } catch (Exception ignored) { }
        return null;
    }

    private SSLSocket connectTunnel(String fp, String ticket) throws IOException {
        int port = 0;
        for (int i = 0; i < 100 && running && port == 0; i++) {     // до 10 с — sidecar стартует
            port = tunnel.ensure(ticket);
            if (port == 0) sleep(100);
        }
        if (port == 0) throw new IOException("туннель не запустился");
        // рукопожатие идёт по p2p: дозвон iroh (до 20 с в sidecar)
        return Frames.connect("127.0.0.1", port, fp, null, 30000, null);
    }

    private void session(Network wifi, String ticket) throws Exception {
        String fp = prefs.fp();
        boolean canTun = ticket != null;
        Found lan = wifi != null ? discover(fp, wifi) : null;
        boolean serverHome = lan != null && "home".equals(lan.net);
        boolean tunBad = tunnelFailedAt != 0
                && System.currentTimeMillis() - tunnelFailedAt < TUNNEL_FAIL_MEMORY_MS;
        boolean tunFirst = canTun && !serverHome && !(lan != null && tunBad);
        SSLSocket conn = null;
        boolean tun = false;
        IOException err = null;
        if (tunFirst) {
            try {
                conn = connectTunnel(fp, ticket);
                tun = true;
                tunnelFailedAt = 0;
            } catch (IOException e) {
                err = e;
                tunnelFailedAt = System.currentTimeMillis();
                tunnel.stop();
                Log.i(TAG, "туннель: " + e.getMessage() + " — пробую домашнюю сеть");
            }
        }
        if (conn == null && running) {
            String host = lan != null ? lan.host : prefs.host();
            // Даже при потере Wi-Fi не отправлять запрос к домашнему адресу по мобильной сети.
            if (host != null && wifi != null) {
                try {
                    conn = Frames.connect(host, prefs.port(), fp, null, lan != null ? 8000 : 4000, wifi);
                    if (!host.equals(prefs.host())) prefs.setHost(host);   // только после пиннинга
                    tunnel.stop();
                } catch (IOException e) {
                    if (err == null) err = e;
                }
            }
        }
        if (conn == null && running && canTun && !tunFirst && !serverHome) {
            try {
                conn = connectTunnel(fp, ticket);
                tun = true;
                tunnelFailedAt = 0;
            } catch (IOException e) {
                tunnelFailedAt = System.currentTimeMillis();
                tunnel.stop();
                if (err == null) err = e;
            }
        }
        if (conn == null) throw err != null ? err : new IOException("не знаю адрес компьютера");
        final SSLSocket s = conn;
        viaTunnel = tun;
        sock = s;
        localNetwork = tun ? null : wifi;
        s.setSoTimeout(60000);                    // компьютер отвечает на ping раз в 20 с
        DataInputStream in = new DataInputStream(new BufferedInputStream(s.getInputStream(), 65536));
        OutputStream os = s.getOutputStream();
        JSONObject hello = new JSONObject().put("op", "hello").put("token", prefs.token())
                .put("fresh", firstLogin);
        if (!tun && prefs.nodeId() != null) hello.put("node_id", prefs.nodeId());
        Frames.write(os, Frames.json(hello.toString()));
        byte[] f = Frames.read(in);
        if (f[0] != Frames.J) throw new IOException("ожидался ответ на вход");
        JSONObject w = new JSONObject(new String(f, 1, f.length - 1, "UTF-8"));
        if ("error".equals(w.optString("type"))) {
            if ("unauthorized".equals(w.optString("code"))) {
                prefs.forget();
                throw new UnpairedException("компьютер не узнал телефон — сопряги заново");
            }
            throw new IOException(w.optString("code"));
        }
        if (!"welcome".equals(w.optString("type"))) throw new IOException("ожидался welcome");
        prefs.setInternet(w.optBoolean("internet"));
        if (!w.isNull("ticket")) prefs.setTicket(w.optString("ticket"));
        firstLogin = false;
        out.clear();
        up = true;
        sink.onLink(true, route());
        Thread writer = new Thread(() -> writeLoop(s, os), "heather-writer");
        writer.setDaemon(true);
        writer.start();
        try {
            while (running) {
                byte[] fr = Frames.read(in);
                if (fr[0] == Frames.J) {
                    JSONObject m = new JSONObject(new String(fr, 1, fr.length - 1, "UTF-8"));
                    String t = m.optString("type");
                    if ("ticket".equals(t) && !m.isNull("ticket")) {
                        prefs.setTicket(m.optString("ticket"));
                        tunnelFailedAt = 0;                       // туннель на компьютере только что поднялся
                        if (prefs.internet() && !viaTunnel && tunnel.available()) {
                            throw new IOException("готов путь через интернет");   // перейти в туннель
                        }
                    }
                    if ("revoked".equals(t)) {
                        prefs.forget();
                        throw new UnpairedException("компьютер отозвал этот телефон");
                    }
                    if ("net".equals(t)) {
                        // компьютер закрывает туннель («только дома»): запомнить и идти домашней сетью
                        prefs.setInternet("everywhere".equals(m.optString("net")));
                        throw new IOException("сменился путь связи");
                    }
                    if ("phone_state".equals(t)) {
                        boolean inet = "everywhere".equals(m.optString("net"));
                        if (inet != prefs.internet()) {
                            prefs.setInternet(inet);
                            sink.onJson(m);
                            throw new IOException("сменился путь связи");   // переподключиться по-новому
                        }
                    }
                    if ("pong".equals(t)) continue;
                    sink.onJson(m);
                } else {
                    sink.onBinary(fr);
                }
            }
        } finally {
            writer.interrupt();
        }
    }

    private void writeLoop(SSLSocket s, OutputStream os) {
        try {
            while (!Thread.currentThread().isInterrupted() && sock == s) {
                byte[] b = out.poll(20, TimeUnit.SECONDS);
                if (b == null) b = Frames.json("{\"cmd\":\"ping\"}");
                os.write(b);
                os.flush();
            }
        } catch (Exception e) {
            // Предыдущий поток записи не должен закрыть уже новое соединение.
            try { s.close(); } catch (IOException ignored) { }
        }
    }

    /** UDP-маяк: «HEATHER?» широковещательно (на 255.255.255.255 и на адрес своей подсети —
     *  часть роутеров пропускает только второй), ответ — с отпечатком нашего компьютера. */
    private Found discover(String fp, Network wifi) {
        if (fp == null) return null;
        try (DatagramSocket ds = new DatagramSocket()) {
            wifi.bindSocket(ds);
            ds.setBroadcast(true);
            byte[] q = "HEATHER?".getBytes();
            Set<InetAddress> targets = new LinkedHashSet<>();
            targets.add(InetAddress.getByName("255.255.255.255"));
            targets.addAll(subnetBroadcasts(wifi));
            if (prefs.host() != null) {
                try { targets.add(InetAddress.getByName(prefs.host())); } catch (Exception ignored) { }
            }
            long end = System.currentTimeMillis() + 1600;
            long resend = 0;
            byte[] buf = new byte[512];
            while (System.currentTimeMillis() < end) {
                if (System.currentTimeMillis() >= resend) {          // два раза: UDP может потеряться
                    for (InetAddress a : targets) {
                        try { ds.send(new DatagramPacket(q, q.length, a, 8797)); } catch (IOException ignored) { }
                    }
                    resend = System.currentTimeMillis() + 700;
                }
                ds.setSoTimeout(250);
                DatagramPacket r = new DatagramPacket(buf, buf.length);
                try { ds.receive(r); } catch (SocketTimeoutException e) { continue; }
                try {
                    JSONObject j = new JSONObject(new String(r.getData(), 0, r.getLength()));
                    if (j.optInt("heather") == 1 && fp.equalsIgnoreCase(j.optString("fp"))) {
                        return new Found(r.getAddress().getHostAddress(), j.optString("net"));
                    }
                } catch (Exception ignored) { }
            }
        } catch (Exception ignored) { }
        return null;
    }

    /** Широковещательные адреса подсетей Wi-Fi (192.168.1.255 для 192.0.2.3/24). */
    private Set<InetAddress> subnetBroadcasts(Network wifi) {
        Set<InetAddress> out = new LinkedHashSet<>();
        if (wifi == null) return out;
        try {
            LinkProperties lp = cm.getLinkProperties(wifi);
            if (lp == null) return out;
            for (LinkAddress la : lp.getLinkAddresses()) {
                if (!(la.getAddress() instanceof Inet4Address)) continue;
                int prefix = la.getPrefixLength();
                if (prefix < 8 || prefix > 30) continue;
                byte[] b = la.getAddress().getAddress();
                int ip = ((b[0] & 0xff) << 24) | ((b[1] & 0xff) << 16) | ((b[2] & 0xff) << 8) | (b[3] & 0xff);
                int bc = ip | (0xffffffff >>> prefix);
                out.add(InetAddress.getByAddress(new byte[]{(byte) (bc >>> 24), (byte) (bc >>> 16),
                        (byte) (bc >>> 8), (byte) bc}));
            }
        } catch (Exception ignored) { }
        return out;
    }

    private static void sleep(long ms) {
        try { Thread.sleep(ms); } catch (InterruptedException ignored) { }
    }

    static final class UnpairedException extends IOException {
        UnpairedException(String m) { super(m); }
    }
}
