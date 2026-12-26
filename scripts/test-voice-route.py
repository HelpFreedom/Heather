"""Проверяет VoiceRoute на JVM без телефона, захвата аудио и Android SDK."""
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "android/app/src/main/java/io/github/helpfreedom/heather/VoiceRoute.java"
STUBS = {
    "android.os.Build": "public class Build { public static class VERSION { public static int SDK_INT; } }",
    "android.os.Looper": "public class Looper { public static Looper getMainLooper() { return new Looper(); } }",
    "android.os.Handler": """public class Handler {
        public Handler(Looper l) {}
        public void removeCallbacks(Runnable r) {}
        public boolean post(Runnable r) {r.run(); return true;}
    }""",
    "android.util.Log": "public class Log { public static void w(String t, String m, Throwable e) {} }",
    "android.content.Context": """public class Context {
        public final android.media.AudioManager manager = new android.media.AudioManager();
        public <T> T getSystemService(Class<T> type) { return type.isInstance(manager)?type.cast(manager):null; }
    }""",
    "android.media.AudioDeviceInfo": """public class AudioDeviceInfo {
        public static final int TYPE_BUILTIN_EARPIECE=1, TYPE_BUILTIN_SPEAKER=2, TYPE_WIRED_HEADSET=3,
            TYPE_WIRED_HEADPHONES=4, TYPE_BLUETOOTH_SCO=7, TYPE_USB_HEADSET=22, TYPE_HEARING_AID=23,
            TYPE_BLE_HEADSET=26;
        private final int type;
        public AudioDeviceInfo(int type) {this.type=type;}
        public int getId() {return 100+type;}
        public int getType() {return type;}
    }""",
    "android.media.AudioDeviceCallback": """public abstract class AudioDeviceCallback {
        public abstract void onAudioDevicesAdded(AudioDeviceInfo[] devices);
        public abstract void onAudioDevicesRemoved(AudioDeviceInfo[] devices);
    }""",
    "android.media.AudioManager": """
    import java.util.*;
    import java.util.concurrent.Executor;
    public class AudioManager {
        public static final int GET_DEVICES_OUTPUTS=2;
        public interface OnCommunicationDeviceChangedListener {void onChanged(AudioDeviceInfo d);}
        public final List<AudioDeviceInfo> outputs = new ArrayList<>();
        public AudioDeviceInfo current;
        public AudioDeviceCallback callback;
        public OnCommunicationDeviceChangedListener listener;
        public boolean speaker, sco, deny;
        public int changes;
        public boolean isSpeakerphoneOn(){return speaker;}
        public void setSpeakerphoneOn(boolean enable){speaker=enable;}
        public void startBluetoothSco(){sco=true;}
        public void stopBluetoothSco(){sco=false;}
        public void setBluetoothScoOn(boolean enable){assert sco==enable;}
        public List<AudioDeviceInfo> getAvailableCommunicationDevices(){return outputs;}
        public AudioDeviceInfo[] getDevices(int type){return outputs.toArray(new AudioDeviceInfo[0]);}
        public AudioDeviceInfo getCommunicationDevice(){return current;}
        public void addOnCommunicationDeviceChangedListener(Executor e, OnCommunicationDeviceChangedListener l){listener=l;}
        public void removeOnCommunicationDeviceChangedListener(OnCommunicationDeviceChangedListener l){assert l==listener;listener=null;}
        public void registerAudioDeviceCallback(AudioDeviceCallback cb, android.os.Handler h){callback=cb;}
        public void unregisterAudioDeviceCallback(AudioDeviceCallback cb){assert callback==cb;callback=null;}
        public boolean setCommunicationDevice(AudioDeviceInfo dev){
            changes++;
            if(deny) return false;
            current=dev;
            return true;
        }
        public void clearCommunicationDevice(){current=null;}
    }""",
    "android.os.PowerManager": """public class PowerManager {
        public static final int PROXIMITY_SCREEN_OFF_WAKE_LOCK=32;
        public static class WakeLock { public boolean isHeld(){return false;} public void acquire(){} public void release(){} }
        public boolean isWakeLockLevelSupported(int level){return true;}
        public WakeLock newWakeLock(int level,String name){return new WakeLock();}
    }""",
    "android.media.AudioRouting": """public interface AudioRouting {
        interface OnRoutingChangedListener { void onRoutingChanged(AudioRouting route); }
    }""",
    "android.media.AudioTrack": """public class AudioTrack {
        public AudioDeviceInfo preferred, actual;
        public float volume;
        public AudioDeviceInfo getRoutedDevice(){return actual;}
        public void addOnRoutingChangedListener(AudioRouting.OnRoutingChangedListener l, android.os.Handler h){}
        public void removeOnRoutingChangedListener(AudioRouting.OnRoutingChangedListener l){}
        public void setVolume(float level){volume=level;}
        public boolean setPreferredDevice(AudioDeviceInfo target){preferred=target;return true;}
    }""",
    "io.github.helpfreedom.heather.Prefs": """class Prefs {
        int volume(){return 61;}
        String output="auto";
        String voiceOutput(){return output;}
    }""",
    "io.github.helpfreedom.heather.Check": """
    import android.media.*;
    import android.os.Build;
    import android.content.Context;
    class Check {
        public static void main(String[] args) {
            assert !VoiceRoute.valid(null) && !VoiceRoute.valid("bad");
            for (int api : new int[]{29,30,31,34}) {
                Build.VERSION.SDK_INT=api;
                Context ctx=new Context();
                AudioManager am=ctx.manager;
                Prefs p=new Prefs();
                VoiceRoute route=new VoiceRoute(ctx,p,()->{});
                AudioDeviceInfo ear=new AudioDeviceInfo(1), loud=new AudioDeviceInfo(2),
                    headset=new AudioDeviceInfo(7), wired=new AudioDeviceInfo(3);
                am.outputs.add(loud);
                am.outputs.add(ear);
                route.refresh();
                assert am.callback==null && am.current==null && !am.speaker;
                route.start();
                assert route.status().contains("разговорный");
                am.outputs.add(headset);
                am.callback.onAudioDevicesAdded(null);
                assert api>=31 ? am.current==headset : am.sco;
                AudioTrack t=new AudioTrack();
                route.attach(t);
                p.output="speaker";
                route.refresh();
                am.outputs.add(wired);
                am.callback.onAudioDevicesAdded(null);
                assert api>=31 ? am.current==loud : am.speaker && !am.sco && t.preferred==loud;
                int changes=am.changes;
                route.pause(true);
                p.output="earpiece";
                route.refresh();
                assert changes==am.changes && (api>=31 ? am.current==loud : am.speaker);
                route.pause(false);
                assert api>=31 ? am.current==ear : !am.speaker && t.preferred==ear;
                assert t.volume==0;
                t.actual=loud;
                route.applyVolume();
                assert t.volume==0;
                t.actual=ear;
                route.applyVolume();
                assert t.volume==0.61f;
                p.output="auto";
                route.refresh();
                assert api>=31 ? am.current==headset : am.sco && t.preferred==null;
                am.outputs.remove(headset);
                am.callback.onAudioDevicesRemoved(null);
                assert api>=31 ? am.current==wired : !am.sco;
                am.outputs.remove(wired);
                am.callback.onAudioDevicesRemoved(null);
                assert route.status().contains("разговорный");
                if (api>=31) {
                    am.deny=true;
                    p.output="speaker";
                    route.refresh();
                    assert t.volume==0;
                    assert route.status().contains("не удалось") && am.current==ear;
                    am.deny=false;
                    route.refresh();
                    assert am.current==loud;
                }
                route.detach(t);
                AudioDeviceCallback old=am.callback;
                route.stop();
                old.onAudioDevicesAdded(null);
                assert am.callback==null && am.listener==null && am.current==null && !am.speaker && !am.sco;
                assert route.status().isEmpty();
                p.output="speaker";
                route.start();
                assert api>=31 ? am.current==loud : am.speaker;
                route.stop();
                assert !am.speaker;
                System.out.println("Audio routing API "+api+" OK");
            }
        }
    }""",
}

with tempfile.TemporaryDirectory() as work:
    base = Path(work)
    for name, source in STUBS.items():
        target = base.joinpath(*name.split(".")).with_suffix(".java")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("package " + name.rpartition(".")[0] + ";\n" + source)
    shutil.copy(SOURCE, base / "io/github/helpfreedom/heather")
    subprocess.run(["javac", "-encoding", "UTF-8", "-d", work, *base.rglob("*.java")], check=True)
    subprocess.run(["java", "-ea", "-cp", work, "io.github.helpfreedom.heather.Check"], check=True)
