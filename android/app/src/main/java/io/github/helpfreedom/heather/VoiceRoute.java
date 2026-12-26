package io.github.helpfreedom.heather;

import android.content.Context;
import android.media.AudioDeviceCallback;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.media.AudioRouting;
import android.util.Log;

import java.util.Arrays;
import java.util.List;

/** Выбор действует только во время голосового разговора. Все изменения сериализованы. */
final class VoiceRoute {
    static final String AUTO = "auto", EAR = "earpiece", LOUD = "speaker";
    private final AudioManager audio;
    private final Prefs prefs;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable changed;
    private boolean active, paused, sco, previousSpeaker, registered;
    private int requested = -1;
    private Runnable removeListener;
    private AudioTrack legacyTrack;
    private final PowerManager power;
    private PowerManager.WakeLock proximity;
    private boolean atEar;
    private boolean confirmed;
    private final AudioRouting.OnRoutingChangedListener routing = ignored -> applyVolume();
    private AudioDeviceInfo preferred;
    private volatile String status = "";

    VoiceRoute(Context context, Prefs prefs, Runnable changed) {
        this.audio = context.getSystemService(AudioManager.class);
        power = context.getSystemService(PowerManager.class);
        this.prefs = prefs;
        this.changed = changed;
    }

    static boolean valid(String mode) {
        return AUTO.equals(mode) || EAR.equals(mode) || LOUD.equals(mode);
    }

    static int priority(String mode, int type) {
        if (EAR.equals(mode)) return type == AudioDeviceInfo.TYPE_BUILTIN_EARPIECE ? 1 : 0;
        if (LOUD.equals(mode)) return type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER ? 1 : 0;
        switch (type) {
            case AudioDeviceInfo.TYPE_BLUETOOTH_SCO:
            case AudioDeviceInfo.TYPE_BLE_HEADSET: return 4;
            case AudioDeviceInfo.TYPE_WIRED_HEADSET:
            case AudioDeviceInfo.TYPE_WIRED_HEADPHONES:
            case AudioDeviceInfo.TYPE_USB_HEADSET:
            case AudioDeviceInfo.TYPE_HEARING_AID: return 3;
            case AudioDeviceInfo.TYPE_BUILTIN_EARPIECE: return 2;
            case AudioDeviceInfo.TYPE_BUILTIN_SPEAKER: return 1;
            default: return 0;
        }
    }

    String status() { return status; }

    private void report(String text) {
        if (status.equals(text)) return;
        status = text;
        main.removeCallbacks(changed);
        main.post(changed);
    }

    private static String describe(AudioDeviceInfo device) {
        if (device == null) return "устройство не определено";
        switch (device.getType()) {
            case AudioDeviceInfo.TYPE_BUILTIN_EARPIECE: return "разговорный динамик";
            case AudioDeviceInfo.TYPE_BUILTIN_SPEAKER: return "громкая связь";
            case AudioDeviceInfo.TYPE_BLUETOOTH_SCO:
            case AudioDeviceInfo.TYPE_BLE_HEADSET: return "Bluetooth-гарнитура";
            default: return "наушники";
        }
    }

    private final AudioDeviceCallback devices = new AudioDeviceCallback() {
        @Override public void onAudioDevicesAdded(AudioDeviceInfo[] list) { refresh(); }
        @Override public void onAudioDevicesRemoved(AudioDeviceInfo[] list) { refresh(); }
    };

    synchronized void start() {
        if (active) return;
        active = true;
        paused = false;
        if (Build.VERSION.SDK_INT >= 31) {
            AudioManager.OnCommunicationDeviceChangedListener listener = device -> verify();
            audio.addOnCommunicationDeviceChangedListener(main::post, listener);
            removeListener = () -> audio.removeOnCommunicationDeviceChangedListener(listener);
        } else {
            previousSpeaker = audio.isSpeakerphoneOn();
        }
        audio.registerAudioDeviceCallback(devices, main);
        registered = true;
        refresh();
    }

    synchronized void pause(boolean pause) {
        if (!active) return;
        paused = pause;
        requested = -1;
        silence();
        if (pause) report("разговор на паузе");
        else refresh();
    }

    synchronized void stop() {
        if (!active) return;
        active = false;
        silence();
        requested = -1;
        main.removeCallbacks(changed);
        if (registered) {
            audio.unregisterAudioDeviceCallback(devices);
            registered = false;
        }
        if (removeListener != null) {
            removeListener.run();
            removeListener = null;
        }
        try {
            if (Build.VERSION.SDK_INT >= 31) audio.clearCommunicationDevice();
            else {
                setSco(false);
                audio.setSpeakerphoneOn(previousSpeaker);
            }
        } catch (RuntimeException e) {
            Log.w("HeatherRoute", "Не удалось вернуть системный вывод звука", e);
        }
        preferred = null;
        status = "";
    }

    synchronized void refresh() {
        if (!active || paused) return;
        String mode = prefs.voiceOutput();
        silence();
        try {
            List<AudioDeviceInfo> outputs = Build.VERSION.SDK_INT >= 31
                    ? audio.getAvailableCommunicationDevices()
                    : Arrays.asList(audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS));
            int rank = 0;
            AudioDeviceInfo best = null;
            for (AudioDeviceInfo d : outputs) {
                int candidate = priority(mode, d.getType());
                if (candidate > rank) {
                    rank = candidate;
                    best = d;
                }
            }
            atEar = best != null && best.getType() == AudioDeviceInfo.TYPE_BUILTIN_EARPIECE;
            if (best == null) {
                requested = -1;
                report("выбранный динамик недоступен");
                return;
            }
            if (Build.VERSION.SDK_INT >= 31) {
                AudioDeviceInfo current = audio.getCommunicationDevice();
                boolean routed = current != null && current.getId() == best.getId();
                if ((requested != best.getId() || !routed) && !audio.setCommunicationDevice(best)) {
                    requested = -1;
                    report("не удалось переключить звук · " + describe(audio.getCommunicationDevice()));
                    return;
                }
                requested = best.getId();
                verify();
            } else {
                setSco(best.getType() == AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
                audio.setSpeakerphoneOn(best.getType() == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER);
                preferred = AUTO.equals(mode) ? null : best;
                if (legacyTrack != null && !legacyTrack.setPreferredDevice(preferred)) {
                    report("не удалось переключить звук");
                    return;
                }
                confirm(best);
            }
        } catch (RuntimeException e) {
            requested = -1;
            report("не удалось переключить звук");
            Log.w("HeatherRoute", "Выбор динамика недоступен", e);
        }
    }

    private synchronized void verify() {
        if (Build.VERSION.SDK_INT < 31 || !active || paused || requested < 0) return;
        try {
            AudioDeviceInfo actual = audio.getCommunicationDevice();
            if (actual != null && actual.getId() == requested) confirm(actual);
            else {
                silence();
                report("звук приостановлен · " + describe(actual));
            }
        } catch (RuntimeException error) {
            silence();
            report("не удалось определить устройство");
        }
    }

    private void setSco(boolean enable) {
        if (sco == enable) return;
        if (enable) audio.startBluetoothSco();
        else audio.stopBluetoothSco();
        sco = enable;
        audio.setBluetoothScoOn(enable);
    }

    // До Android 12 отключения громкой связи недостаточно при подключённом проводе.
    synchronized void attach(AudioTrack track) {
        if (legacyTrack != null) detach(legacyTrack);
        legacyTrack = track;
        track.setVolume(0);
        track.addOnRoutingChangedListener(routing, main);
        if (preferred != null && !track.setPreferredDevice(preferred)) {
            silence();
            report("не удалось переключить звук");
        }
        applyVolume();
    }

    synchronized void detach(AudioTrack track) {
        if (legacyTrack == track) {
            track.removeOnRoutingChangedListener(routing);
            legacyTrack = null;
        }
    }

    private void silence() {
        confirmed = false;
        applyVolume();
        if (proximity != null && proximity.isHeld()) proximity.release();
    }

    private void confirm(AudioDeviceInfo output) {
        confirmed = true;
        if (atEar && power != null) {
            try {
                int level = PowerManager.PROXIMITY_SCREEN_OFF_WAKE_LOCK;
                if (proximity == null && power.isWakeLockLevelSupported(level))
                    proximity = power.newWakeLock(level, "heather:ear");
                if (proximity != null && !proximity.isHeld()) proximity.acquire();
            } catch (RuntimeException e) {
                Log.w("HeatherRoute", "Датчик приближения недоступен", e);
            }
        }
        report(describe(output));
        applyVolume();
    }

    synchronized void applyVolume() {
        if (legacyTrack == null) return;
        boolean play = active && confirmed && !paused && (!EAR.equals(prefs.voiceOutput()) || atEar);
        if (play && atEar) {
            AudioDeviceInfo actual = legacyTrack.getRoutedDevice();
            play = actual != null && actual.getType() == AudioDeviceInfo.TYPE_BUILTIN_EARPIECE;
            if (!play && actual != null) report("звук приостановлен · проверь динамик");
            else if (play) report(describe(actual));
        }
        legacyTrack.setVolume(play ? prefs.volume() / 100f : 0f);
    }
}
