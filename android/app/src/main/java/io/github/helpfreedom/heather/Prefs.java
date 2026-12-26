package io.github.helpfreedom.heather;

import android.content.Context;
import android.content.SharedPreferences;

/** Сопряжение с компьютером: адрес, отпечаток сертификата, токен. Приватные настройки
 *  приложения, без резервных копий (allowBackup=false, dataExtractionRules). */
final class Prefs {
    private final SharedPreferences p;

    Prefs(Context c) { p = c.getSharedPreferences("heather", Context.MODE_PRIVATE); }

    boolean paired() { return token() != null && fp() != null; }
    String host() { return p.getString("host", null); }
    int port() { return p.getInt("port", 8795); }
    String fp() { return p.getString("fp", null); }
    String token() { return p.getString("token", null); }
    String device() { return p.getString("device", ""); }
    String voiceOutput() {
        String value = p.getString("voiceOutput", VoiceRoute.AUTO);
        return VoiceRoute.valid(value) ? value : VoiceRoute.AUTO;
    }

    void setVoiceOutput(String mode) {
        if (VoiceRoute.valid(mode)) p.edit().putString("voiceOutput", mode).apply();
    }

    int volume() { return p.getInt("volume", 100); }
    void volume(int value) {
        p.edit().putInt("volume", Math.max(0, Math.min(100, value))).apply();
    }

    boolean internet() { return p.getBoolean("internet", false); }
    String ticket() {
        String t = p.getString("ticket", null);
        return t == null || t.isEmpty() || "null".equals(t) ? null : t;
    }
    String nodeId() { return p.getString("nodeId", null); }

    void savePairing(String host, int port, String fp, String token, String device,
                     boolean internet, String ticket) {
        p.edit().putString("host", host).putInt("port", port).putString("fp", fp)
                .putString("token", token).putString("device", device)
                .putBoolean("internet", internet).putString("ticket", ticket).apply();
    }

    void setHost(String host) { p.edit().putString("host", host).apply(); }
    void setInternet(boolean on) { p.edit().putBoolean("internet", on).apply(); }
    void setTicket(String t) {
        if (t != null && !t.isEmpty() && !"null".equals(t)) p.edit().putString("ticket", t).apply();
    }
    void setNodeId(String id) { p.edit().putString("nodeId", id).apply(); }

    void forget() {
        p.edit().remove("token").remove("fp").remove("device").remove("ticket").apply();
    }
}
