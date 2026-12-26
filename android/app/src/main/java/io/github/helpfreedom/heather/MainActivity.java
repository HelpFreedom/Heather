package io.github.helpfreedom.heather;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.webkit.JavascriptInterface;
import android.webkit.MimeTypeMap;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.core.content.FileProvider;

import com.google.mlkit.vision.barcode.common.Barcode;
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions;
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning;

import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import javax.net.ssl.SSLSocket;

/** Экран: сопряжение с компьютером или чат с Хизер (тот же интерфейс, что на компьютере). */
public class MainActivity extends Activity implements HeatherService.Ui {
    private static final String ORIGIN = "https://heather.local/";
    private static final int REQ_PICK = 10, REQ_CAMERA = 11, REQ_MIC = 12, REQ_NOTIF = 13;
    private static final String CSP = "default-src 'self' data: blob:; script-src 'self'; "
            + "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; "
            + "font-src 'self' data:; connect-src 'none'; frame-src 'none'; object-src 'none'";

    private static java.lang.ref.WeakReference<MainActivity> open = new java.lang.ref.WeakReference<>(null);
    private Prefs prefs;
    private WebView web;
    // Только главный поток. Сервис и соединение могут запуститься раньше страницы.
    private boolean chatReady;
    private final ArrayDeque<String> beforeReady = new ArrayDeque<>();
    private boolean visible;

    /** Открытый экран чата: сервис, запустившись позже экрана, подключается к нему сам. */
    static MainActivity chatScreen() {
        MainActivity a = open.get();
        return a != null && a.web != null ? a : null;
    }
    boolean isVisible() { return visible; }
    private TextView pairStatus;
    private String pickToken, cameraToken;
    private JSONObject pendingMode;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        prefs = new Prefs(this);
        startForegroundService(new Intent(this, HeatherService.class));
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQ_NOTIF);
        }
        if (prefs.paired()) showChat(); else showPair(null);
        if (b == null) receiveShare(getIntent());
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        receiveShare(intent);
    }

    private void receiveShare(Intent intent) {
        if (intent == null || !prefs.paired() || !(Intent.ACTION_SEND.equals(intent.getAction())
                || Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction()))) return;
        try {
            CharSequence text = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
            if (text != null && text.length() > 0 && text.length() <= 20000)
                deliver(new HeatherService.Obj().put("type", "shared_text").put("text", text.toString()));
            java.util.LinkedHashSet<Uri> uris = new java.util.LinkedHashSet<>();
            if (Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
                ArrayList<Uri> list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
                if (list != null) uris.addAll(list);
            } else uris.add(intent.getParcelableExtra(Intent.EXTRA_STREAM));
            android.content.ClipData clip = intent.getClipData();
            if (clip != null) for (int i = 0; i < Math.min(12, clip.getItemCount()); i++)
                uris.add(clip.getItemAt(i).getUri());
            uris.remove(null);
            if (uris.size() > 12) { note("Выбери до 12 файлов за раз."); return; }
            for (Uri uri : uris) {
                if (!"content".equals(uri.getScheme()) || uri.getAuthority() == null ||
                        uri.getAuthority().endsWith("io.github.helpfreedom.heather.files") ||
                        checkUriPermission(uri, android.os.Process.myPid(), android.os.Process.myUid(),
                                Intent.FLAG_GRANT_READ_URI_PERMISSION) != PackageManager.PERMISSION_GRANTED) {
                    note("Нет доступа к вложению.");
                    continue;
                }
                String token = java.util.UUID.randomUUID().toString();
                deliver(new HeatherService.Obj().put("type", "staging").put("token", token));
                new Thread(() -> upload(uri, token, null), "share").start();
            }
        } catch (RuntimeException error) { note("Не удалось прочитать вложение."); }
    }

    @Override protected void onResume() {
        super.onResume();
        visible = true;
        HeatherService s = HeatherService.get();
        if (s != null && web != null) { s.attach(this); s.setVisible(true); }
    }

    @Override protected void onPause() {
        super.onPause();
        visible = false;
        HeatherService s = HeatherService.get();
        if (s != null) s.setVisible(false);
    }

    @Override protected void onDestroy() {
        HeatherService s = HeatherService.get();
        if (s != null) s.detach(this);
        closeChat();
        super.onDestroy();
    }

    @Override public void onBackPressed() {
        if (web == null) { moveTaskToBack(true); return; }
        web.evaluateJavascript("window.HEATHER_BACK ? HEATHER_BACK() : false",
                r -> { if (!"true".equals(r)) moveTaskToBack(true); });
    }

    private int dp(float v) { return Math.round(v * getResources().getDisplayMetrics().density); }

    // ================================================================== сопряжение
    private void closeChat() {
        chatReady = false;
        beforeReady.clear();
        if (open.get() == this) open.clear();
        if (web != null) {
            if (web.getParent() instanceof android.view.ViewGroup) {
                ((android.view.ViewGroup) web.getParent()).removeView(web);
            }
            web.destroy();
            web = null;
        }
    }

    private void showPair(String why) {
        closeChat();
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.VERTICAL);
        l.setPadding(dp(24), dp(48), dp(24), dp(24));
        l.setBackgroundColor(Color.parseColor("#0d0d12"));
        TextView t = new TextView(this);
        t.setText("Хизер 🖤");
        t.setTextSize(26);
        t.setTextColor(Color.parseColor("#bfcef1"));
        l.addView(t);
        TextView h = new TextView(this);
        h.setText("На компьютере выполни  heather-ctl pair  или нажми «Сопрячь телефон» в веере — "
                + "в чате появится QR. Телефон и компьютер — в одной домашней сети.");
        h.setTextColor(Color.parseColor("#8590a8"));
        h.setPadding(0, dp(12), 0, dp(20));
        l.addView(h);
        Button scan = new Button(this);
        scan.setText("Сканировать QR");
        scan.setOnClickListener(v -> scanQr());
        l.addView(scan);
        TextView or = new TextView(this);
        or.setText("или вручную:");
        or.setTextColor(Color.parseColor("#8590a8"));
        or.setPadding(0, dp(20), 0, dp(4));
        l.addView(or);
        EditText host = new EditText(this);
        host.setHint("адрес компьютера (192.168.…)");
        host.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        host.setTextColor(Color.WHITE);
        host.setHintTextColor(Color.GRAY);
        if (prefs.host() != null) host.setText(prefs.host());
        l.addView(host);
        EditText code = new EditText(this);
        code.setHint("код из окна чата");
        code.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS);
        code.setTextColor(Color.WHITE);
        code.setHintTextColor(Color.GRAY);
        l.addView(code);
        Button go = new Button(this);
        go.setText("Сопрячь");
        go.setOnClickListener(v -> pairManual(host.getText().toString().trim(), code.getText().toString().trim()));
        l.addView(go);
        pairStatus = new TextView(this);
        pairStatus.setTextColor(Color.parseColor("#e0a060"));
        pairStatus.setPadding(0, dp(16), 0, 0);
        if (why != null) pairStatus.setText(why);
        l.addView(pairStatus);
        setContentView(l);
    }

    private void status(String s) { runOnUiThread(() -> { if (pairStatus != null) pairStatus.setText(s); }); }

    private void scanQr() {
        GmsBarcodeScannerOptions o = new GmsBarcodeScannerOptions.Builder()
                .setBarcodeFormats(Barcode.FORMAT_QR_CODE).build();
        GmsBarcodeScanning.getClient(this, o).startScan()
                .addOnSuccessListener(bc -> {
                    try {
                        JSONObject j = new JSONObject(bc.getRawValue());
                        if (j.optInt("heather") != 1) throw new Exception();
                        // отпечаток пришёл вне сети (с экрана) — сразу пиннинг
                        pair(j.getString("host"), j.optInt("port", 8795), j.getString("code"), j.getString("fp"));
                    } catch (Exception e) {
                        status("Это не QR Хизер.");
                    }
                })
                .addOnFailureListener(e -> status("Сканер не открылся: " + e.getMessage()));
    }

    /** Ручной код: отпечаток неизвестен — сначала показать его человеку для сверки. */
    private void pairManual(String host, String code) {
        if (host.isEmpty() || code.isEmpty()) { status("Нужны адрес и код."); return; }
        status("Проверяю компьютер…");
        new Thread(() -> {
            String[] seen = new String[1];
            try (SSLSocket s = Frames.connect(host, 8795, null, seen, 8000)) {
                // только узнать отпечаток; соединение закрываем
            } catch (Exception e) {
                if (seen[0] == null) { status("Не достучалась до " + host + ": " + e.getMessage()); return; }
            }
            String fp = seen[0];
            runOnUiThread(() -> new AlertDialog.Builder(this)
                    .setTitle("Сверь отпечаток")
                    .setMessage("Отпечаток компьютера:\n\n" + fp.substring(0, 16) + "…\n\n"
                            + "Совпадает с тем, что в окне чата под QR?")
                    .setPositiveButton("Совпадает", (d, w) -> pair(host, 8795, code, fp))
                    .setNegativeButton("Нет", (d, w) -> status("Отменено: отпечаток не совпал."))
                    .show());
        }, "pair-probe").start();
    }

    private void pair(String host, int port, String code, String fp) {
        status("Сопрягаю…");
        new Thread(() -> {
            HeatherService svc = HeatherService.get();
            String node = prefs.nodeId();
            if (node == null && svc != null) {
                node = svc.tunnel.nodeId();
                if (node != null) prefs.setNodeId(node);
            }
            try (SSLSocket s = Frames.connect(host, port, fp, null, 8000)) {
                OutputStream os = s.getOutputStream();
                JSONObject req = new JSONObject().put("op", "pair").put("code", code)
                        .put("name", Build.MANUFACTURER + " " + Build.MODEL);
                if (node != null) req.put("node_id", node);
                Frames.write(os, Frames.json(req.toString()));
                byte[] f = Frames.read(new DataInputStream(s.getInputStream()));
                JSONObject r = new JSONObject(new String(f, 1, f.length - 1, StandardCharsets.UTF_8));
                if (!"paired".equals(r.optString("type"))) {
                    status(r.optString("text", "Компьютер отказал: " + r.optString("code")));
                    return;
                }
                prefs.savePairing(host, port, fp, r.getString("token"), r.optString("device"),
                        r.optBoolean("internet"), r.isNull("ticket") ? null : r.optString("ticket"));
                if (svc != null) svc.link.reconnect();
                runOnUiThread(this::showChat);
            } catch (Exception e) {
                status("Не получилось: " + e.getMessage());
            }
        }, "pair").start();
    }

    @Override public void unpaired(String why) {
        runOnUiThread(() -> showPair(why));
    }

    // ================================================================== чат
    private void showChat() {
        web = new WebView(this);
        web.setBackgroundColor(Color.parseColor("#0d0d12"));
        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(false);
        ws.setAllowContentAccess(false);
        ws.setMediaPlaybackRequiresUserGesture(false);
        web.addJavascriptInterface(new Native(web), "HeatherNative");
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) {
                if (v == web) chatReady = false;
            }

            @Override public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
                return serve(r.getUrl());
            }
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if ("heather.local".equals(u.getHost())) return false;
                openExternal(u.toString());             // чужие адреса — только во внешнем браузере
                return true;
            }
        });
        setContentView(web);
        open = new java.lang.ref.WeakReference<>(this);
        HeatherService s = HeatherService.get();
        if (s != null) { s.attach(this); s.setVisible(true); }
        web.loadUrl(ORIGIN);
    }

    /** Всё — из APK; файлы чата — с компьютера по запросу; остальное — пусто (в сеть ни шагу). */
    private WebResourceResponse serve(Uri u) {
        if (!"https".equals(u.getScheme()) || !"heather.local".equals(u.getHost())) return empty(403);
        String path = u.getPath() == null ? "/" : u.getPath();
        try {
            if (path.equals("/file")) {
                HeatherService s = HeatherService.get();
                String p = u.getQueryParameter("path");
                File f = s != null && p != null ? s.fetch(p) : null;
                if (f == null) return empty(404);
                return new WebResourceResponse(mime(f.getName()), null, new FileInputStream(f));
            }
            if (path.equals("/") || path.equals("/index.html")) {
                String html = read(getAssets().open("web/index.html"));
                html = html.replaceAll("(?s)<meta http-equiv=\"Content-Security-Policy\".*?>",
                        "<meta http-equiv=\"Content-Security-Policy\" content=\"" + CSP + "\">");
                html = html.replace("</head>", "<link rel=\"stylesheet\" href=\"phone/phone.css\">\n</head>");
                html = html.replace("<script src=\"markdown.js\"></script>",
                        "<script src=\"phone/phone-pre.js\"></script>\n<script src=\"markdown.js\"></script>");
                html = html.replace("<script src=\"app.js\"></script>",
                        "<script src=\"app.js\"></script>\n<script src=\"phone/phone.js\"></script>");
                html = html.replace("<html lang=\"ru\">", "<html lang=\"ru\"><!-- phone -->");
                html = html.replace("<head>", "<head>\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">");
                return new WebResourceResponse("text/html", "utf-8", new ByteArrayInputStream(html.getBytes(StandardCharsets.UTF_8)));
            }
            if (path.contains("..")) return empty(400);
            String asset = path.startsWith("/phone/") ? path.substring(1) : "web" + path;
            return new WebResourceResponse(mime(path), "utf-8", getAssets().open(asset));
        } catch (Exception e) {
            return empty(404);
        }
    }

    private static WebResourceResponse empty(int code) {
        WebResourceResponse r = new WebResourceResponse("text/plain", "utf-8", new ByteArrayInputStream(new byte[0]));
        r.setStatusCodeAndReasonPhrase(code, code == 403 ? "Forbidden" : "Not Found");
        return r;
    }

    private static String mime(String name) {
        String n = name.toLowerCase();
        if (n.endsWith(".js")) return "text/javascript";
        if (n.endsWith(".css")) return "text/css";
        if (n.endsWith(".html")) return "text/html";
        int dot = n.lastIndexOf('.');
        String m = dot >= 0 ? MimeTypeMap.getSingleton().getMimeTypeFromExtension(n.substring(dot + 1)) : null;
        return m != null ? m : "application/octet-stream";
    }

    private static String read(InputStream in) throws Exception {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        byte[] buf = new byte[16384];
        int n;
        while ((n = in.read(buf)) > 0) b.write(buf, 0, n);
        in.close();
        return b.toString("UTF-8");
    }

    @Override public void deliver(JSONObject m) {
        runOnUiThread(() -> {
            if ("attachment".equals(m.optString("type")) && !m.isNull("att")
                    && m.optString("token").equals(cameraToken)) {
                cameraFile().delete();
                cameraToken = null;
            }
            if (web == null) return;
            if (!chatReady) {
                // Снимки состояния придут заново по ready. Разовые события сохраняем по порядку.
                String type = m.optString("type");
                if ("init".equals(type) || "link".equals(type) || "phone_state".equals(type)) return;
                if (beforeReady.size() >= 64) beforeReady.removeFirst();
                beforeReady.addLast(m.toString());
                return;
            }
            web.evaluateJavascript("H.receive(" + m + ")", null);
        });
    }

    private void note(String text) {
        deliver(new HeatherService.Obj().put("type", "note").put("text", text));
    }

    /** Мост из страницы. Команды окна компьютера, которые здесь делает сам телефон, —
     *  выполняются тут; остальное уходит Хизер (а что ей с телефона нельзя, она отклонит). */
    private final class Native {
        private final WebView page;
        Native(WebView page) { this.page = page; }

        /** Текущее состояние (страница спрашивает сама: события могли прийти до её загрузки). */
        @JavascriptInterface public String state() {
            HeatherService s = HeatherService.get();
            return new HeatherService.Obj().put("up", s != null && s.linkUp())
                    .put("text", s != null ? s.linkText() : "соединяюсь…")
                    .put("talk", s != null && s.talkOn()).put("walk", s != null && s.walk())
                    .put("muted", s != null && s.talk.muted()).put("volume", prefs.volume())
                    .put("output", prefs.voiceOutput())
                    .put("route", s != null && s.talkOn() ? s.voiceRoute.status() : "")
                    .put("net", prefs.internet() ? "everywhere" : "home").toString();
        }

        @JavascriptInterface public String draft() {
            HeatherService s = HeatherService.get();
            return s != null ? s.outbox.draft() : "";
        }

        @JavascriptInterface public void saveDraft(String value) {
            HeatherService s = HeatherService.get();
            if (s != null) s.outbox.draft(value);
        }

        @JavascriptInterface public boolean enqueue(String value) {
            try {
                HeatherService s = HeatherService.get();
                return s != null && s.outbox.enqueue(new JSONObject(value), true);
            } catch (Exception e) { return false; }
        }

        @JavascriptInterface public void post(String json) {
            JSONObject c;
            try { c = new JSONObject(json); } catch (Exception e) { return; }
            String cmd = c.optString("cmd");
            HeatherService s = HeatherService.get();
            switch (cmd) {
                case "input_rects": case "hidden": case "close": case "toggle_pin": case "open_chat":
                case "bubble_click": case "attach_uris": case "attach_screenshot": case "fan_action":
                case "card":
                    return;                                  // окно на компьютере / только за компьютером
                case "attach_pick":
                    pickToken = c.optString("token");
                    runOnUiThread(() -> startActivityForResult(new Intent(Intent.ACTION_GET_CONTENT)
                            .setType("*/*").addCategory(Intent.CATEGORY_OPENABLE)
                            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true), REQ_PICK));
                    return;
                case "attach_camera":
                    cameraToken = c.optString("token");
                    runOnUiThread(MainActivity.this::openCamera);
                    return;
                case "open_file":
                    openFile(c.optString("path"));
                    return;
                case "open_link":
                    runOnUiThread(() -> openExternal(c.optString("url")));
                    return;
                case "copy": {
                    String t = c.optString("text");
                    runOnUiThread(() -> getSystemService(ClipboardManager.class)
                            .setPrimaryClip(ClipData.newPlainText("Хизер", t)));
                    return;
                }
                case "retry_outbox":
                    if (s != null) s.outbox.retry(c.optString("id"), c.optBoolean("discard"));
                    return;
                case "hush":
                    if (s != null && s.talkOn()) {
                        s.voice.stop();
                        s.talk.interruptVoice();
                    }
                    break;
                case "mute_mic":
                    if (s != null && s.talkOn()) {
                        s.talk.mute(c.optBoolean("value"));
                        s.updateVoiceOutput();
                    }
                    return;
                case "voice_volume":
                    prefs.volume(c.optInt("value", prefs.volume()));
                    if (s != null) s.voiceRoute.applyVolume();
                    return;
                case "voice_output": {
                    String output = c.optString("value");
                    if (!VoiceRoute.valid(output)) return;
                    runOnUiThread(() -> {
                        if (web != page || !chatReady) return;
                        prefs.setVoiceOutput(output);
                        HeatherService service = HeatherService.get();
                        if (service != null) service.voiceRoute.refresh();
                        deliver(new HeatherService.Obj().put("type", "voice_output"));
                    });
                    return;
                }
                case "set_mode": {
                    String mode = c.optString("mode");
                    if (("voice".equals(mode) || "walk".equals(mode))
                            && checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                        pendingMode = c;
                        runOnUiThread(() -> requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_MIC));
                        return;
                    }
                    break;
                }
                case "reconnect":                            // «попробовать ещё раз» из листа режимов
                    if (s != null) s.link.reconnect();
                    return;
                case "ready":
                    runOnUiThread(() -> {
                        if (web != page || chatReady) return;
                        chatReady = true;
                        while (!beforeReady.isEmpty()) {
                            page.evaluateJavascript("H.receive(" + beforeReady.removeFirst() + ")", null);
                        }
                        HeatherService service = HeatherService.get();
                        if (service != null) {
                            deliver(new HeatherService.Obj().put("type", "link").put("up", service.linkUp())
                                    .put("text", service.linkText()));
                            deliver(service.outbox.state());
                            service.send(c);
                        }
                    });
                    return;
            }
            if (s == null || !("set_mode".equals(cmd) ? s.requestMode(c) : s.send(c))) {
                if ("send".equals(cmd)) deliver(new HeatherService.Obj().put("type", "draft_result")
                        .put("draft", c.optString("draft")).put("ok", false));
                else if ("set_mode".equals(cmd) || "phone_net".equals(cmd)) note("Нет связи с компьютером.");
            }
        }
    }

    @Override public void onRequestPermissionsResult(int req, String[] perms, int[] res) {
        if (req == REQ_MIC && pendingMode != null) {
            JSONObject c = pendingMode;
            pendingMode = null;
            HeatherService s = HeatherService.get();
            if (res.length > 0 && res[0] == PackageManager.PERMISSION_GRANTED) {
                if (s != null) s.requestMode(c);
            } else {
                note("Без доступа к микрофону голосовой разговор с телефона не включится.");
            }
        }
    }

    // ================================================================== файлы
    private File cameraFile() {
        File d = new File(getCacheDir(), "camera");
        d.mkdirs();
        return new File(d, "shot.jpg");
    }

    private void openCamera() {
        File f = cameraFile();
        if (f.length() > 0) {
            new android.app.AlertDialog.Builder(this)
                    .setMessage("Предыдущий снимок остался на телефоне. Отправить ещё раз?")
                    .setPositiveButton("Отправить", (dialog, which) -> uploadCamera())
                    .setNegativeButton("Удалить и снять новый", (dialog, which) -> {
                        if (f.delete()) openCamera();
                        else note("Не удалось удалить снимок.");
                    }).show();
            return;
        }
        Uri u = FileProvider.getUriForFile(this, "io.github.helpfreedom.heather.files", f);
        Intent i = new Intent(MediaStore.ACTION_IMAGE_CAPTURE).putExtra(MediaStore.EXTRA_OUTPUT, u)
                .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
        try { startActivityForResult(i, REQ_CAMERA); }
        catch (Exception e) { note("Камера не открылась."); }
    }

    @Override protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (res != RESULT_OK) return;
        if (req == REQ_PICK && data != null) {
            List<Uri> uris = new ArrayList<>();
            if (data.getClipData() != null) {
                for (int i = 0; i < data.getClipData().getItemCount(); i++) uris.add(data.getClipData().getItemAt(i).getUri());
            } else if (data.getData() != null) uris.add(data.getData());
            String token = pickToken;
            new Thread(() -> {
                for (int i = 0; i < uris.size(); i++) upload(uris.get(i), i == 0 ? token : token + "_" + i, null);
            }, "upload").start();
        } else if (req == REQ_CAMERA) {
            uploadCamera();
        }
    }

    private void uploadCamera() {
        String token = cameraToken;
        new Thread(() -> upload(Uri.fromFile(cameraFile()), token, "снимок.jpg"), "upload").start();
    }

    private void upload(Uri u, String token, String forcedName) {
        try (InputStream in = forcedName != null ? new FileInputStream(cameraFile())
                : getContentResolver().openInputStream(u)) {
            HeatherService s = HeatherService.get();
            String name = forcedName != null ? forcedName : displayName(u);
            String type = forcedName != null ? "image/jpeg" : getContentResolver().getType(u);
            JSONObject att = s.outbox.stage(in, name, type);
            deliver(new HeatherService.Obj().put("type", "attachment").put("token", token).put("att", att));
        } catch (Exception e) {
            deliver(new HeatherService.Obj().put("type", "attachment").put("token", token)
                    .put("error", "Не удалось прочитать вложение. Предел размера файла — 25 МБ."));
        }
    }

    private String displayName(Uri u) {
        try (Cursor c = getContentResolver().query(u, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (c != null && c.moveToFirst()) return c.getString(0);
        } catch (Exception ignored) { }
        return "файл";
    }

    /** Её файл: достать с компьютера, затем «открыть» или «сохранить в Загрузки». */
    private void openFile(String path) {
        new Thread(() -> {
            HeatherService s = HeatherService.get();
            File f = s != null ? s.fetch(path) : null;
            if (f == null) { note("Файл не получилось достать с компьютера."); return; }
            String name = f.getName().replaceFirst("^[0-9a-f]{16}-", "");
            runOnUiThread(() -> new AlertDialog.Builder(this)
                    .setTitle(name)
                    .setItems(new String[]{"Открыть", "Сохранить в «Загрузки/Хизер»"}, (d, w) -> {
                        if (w == 0) viewFile(f, name); else saveFile(f, name);
                    }).show());
        }, "open-file").start();
    }

    private void viewFile(File f, String name) {
        Uri u = FileProvider.getUriForFile(this, "io.github.helpfreedom.heather.files", f);
        Intent i = new Intent(Intent.ACTION_VIEW).setDataAndType(u, mime(name))
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        try { startActivity(Intent.createChooser(i, name)); }
        catch (Exception e) { note("Нет приложения, чтобы открыть «" + name + "»."); }
    }

    private void saveFile(File f, String name) {
        new Thread(() -> {
            try {
                ContentValues v = new ContentValues();
                v.put(MediaStore.Downloads.DISPLAY_NAME, name);
                v.put(MediaStore.Downloads.MIME_TYPE, mime(name));
                v.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/Хизер");
                Uri u = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
                try (OutputStream os = getContentResolver().openOutputStream(u); InputStream in = new FileInputStream(f)) {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) > 0) os.write(buf, 0, n);
                }
                note("Сохранено: Загрузки/Хизер/" + name);
            } catch (Exception e) {
                note("Не сохранилось: " + e.getMessage());
            }
        }, "save").start();
    }

    private void openExternal(String url) {
        if (url == null || !(url.startsWith("https://") || url.startsWith("http://"))) return;
        try { startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))); } catch (Exception ignored) { }
    }
}
