package io.github.helpfreedom.heather;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.NoiseSuppressor;
import android.os.SystemClock;
import android.os.PowerManager;
import android.util.Log;

import java.util.ArrayDeque;

/** Голосовой разговор на телефоне — как звонок: гарнитура Bluetooth (профиль звонка),
 *  микрофон открыт, пока разговор включён (выключает только хозяин).
 *
 *  Звук уходит на компьютер только когда слышен голос: порог над шумом, с запасом 1 с до
 *  начала фразы и 3 с после — конец реплики ищут уши на компьютере (Silero VAD). Пока звучит
 *  её голос и 0,4 с после — микрофон глух (ничего не уходит). Звонок по телефону — пауза.
 *  Звук только в памяти: кольцо на 1 с, никаких файлов. */
final class Talk {
    private static final String TAG = "HeatherTalk";
    static final int RATE = 16000;
    static final int CHUNK = 640;                      // 40 мс
    static final long ECHO_TAIL_MS = 400;
    static final long HANGOVER_MS = 3000;
    static final int PREROLL_CHUNKS = 25;             // 1 с

    interface Out { boolean send(byte[] pcm, int len); }

    private final Context ctx;
    private final AudioManager am;
    private final Out out;
    private AudioRecord rec;
    private volatile Thread thread;
    private volatile boolean running;
    private volatile boolean paused;                  // звонок или чужой звук забрал фокус
    private volatile long deafUntil;                  // она говорит / только что договорила
    private volatile boolean speaking;
    private AudioFocusRequest focus;
    private PowerManager.WakeLock wake;
    private final VoiceRoute route;
    private int generation;
    private AcousticEchoCanceler echo;
    private NoiseSuppressor noise;
    private volatile boolean muted;
    private volatile int micEpoch;

    boolean muted() { return muted; }

    synchronized void mute(boolean value) {
        if (!running || muted == value || rec == null) return;
        micEpoch++;
        muted = true;
        try {
            if (value) rec.stop();
            else {
                rec.startRecording();
                muted = rec.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING;
            }
        } catch (RuntimeException e) {
            Log.w(TAG, "Не удалось переключить микрофон", e);
        }
        notifyAll();
    }

    private synchronized void send(byte[] data, int epoch) {
        if (!muted && epoch == micEpoch && running && !paused && !speaking &&
                Thread.currentThread() == thread && SystemClock.elapsedRealtime() >= deafUntil)
            out.send(data, data.length);
    }

    void interruptVoice() {
        deafUntil = SystemClock.elapsedRealtime() + 100;
        speaking = false;
    }

    Talk(Context c, VoiceRoute route, Out o) {
        this.route = route;
        ctx = c.getApplicationContext();
        am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
        out = o;
    }

    boolean running() { return running; }

    /** Она заговорила: микрофон глух. */
    void herVoice(boolean on) {
        if (!on && speaking) deafUntil = SystemClock.elapsedRealtime() + ECHO_TAIL_MS;
        speaking = on;
    }

    synchronized boolean start() {
        if (running) return true;
        int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
        try {
            rec = new AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(min, CHUNK * 2 * 8));
        } catch (SecurityException e) {
            Log.w(TAG, "нет разрешения на микрофон");
            return false;
        }
        if (rec.getState() != AudioRecord.STATE_INITIALIZED) {
            rec.release();
            rec = null;
            return false;
        }
        try {
            if (AcousticEchoCanceler.isAvailable()) echo = AcousticEchoCanceler.create(rec.getAudioSessionId());
            if (echo != null) echo.setEnabled(true);
            if (NoiseSuppressor.isAvailable()) noise = NoiseSuppressor.create(rec.getAudioSessionId());
            if (noise != null) noise.setEnabled(true);
        } catch (RuntimeException e) {
            Log.w(TAG, "Обработка микрофона недоступна", e);
        }
        muted = false;
        int session = ++generation;
        focus = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                .setOnAudioFocusChangeListener(change -> onFocus(session, change)).build();
        try {
            am.requestAudioFocus(focus);
            am.setMode(AudioManager.MODE_IN_COMMUNICATION);
            route.start();
            PowerManager pm = (PowerManager) ctx.getSystemService(Context.POWER_SERVICE);
            wake = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "heather:talk");
            wake.acquire();
            rec.startRecording();
            if (rec.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) {
                stop();
                return false;
            }
        } catch (RuntimeException error) {
            Log.w(TAG, "Не удалось начать голосовой разговор", error);
            stop();
            return false;
        }
        running = true;
        paused = false;
        AudioRecord input = rec;
        thread = new Thread(() -> loop(input), "heather-mic");
        thread.start();
        return true;
    }

    synchronized void stop() {
        running = false;
        if (thread != null) { thread.interrupt(); thread = null; }
        if (rec != null) {
            try { rec.stop(); } catch (Exception ignored) { }
            rec.release();
            rec = null;
        }
        if (noise != null) { noise.release(); noise = null; }
        if (echo != null) { echo.release(); echo = null; }
        route.stop();
        if (focus != null) {
            am.setMode(AudioManager.MODE_NORMAL);
            am.abandonAudioFocusRequest(focus);
            focus = null;
        }
        if (wake != null && wake.isHeld()) wake.release();
        speaking = false;
    }

    private synchronized void onFocus(int session, int change) {
        if (!running || session != generation) return;
        if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
            paused = true;
            route.pause(true);
            Log.i(TAG, "пауза: звук забрали");
        } else if (change == AudioManager.AUDIOFOCUS_GAIN) {
            paused = false;
            am.setMode(AudioManager.MODE_IN_COMMUNICATION);
            route.pause(false);
            Log.i(TAG, "продолжаем");
        }
    }

    private void loop(AudioRecord input) {
        short[] s = new short[CHUNK];
        byte[] b = new byte[CHUNK * 2];
        ArrayDeque<byte[]> ring = new ArrayDeque<>();
        boolean gate = false;
        long lastVoice = 0;
        double floor = -60;
        int epoch = micEpoch;
        double[] levels = new double[100];
        int samples = 0;
        while (running && Thread.currentThread() == thread) {
            synchronized (this) {
                while (muted && running && Thread.currentThread() == thread) {
                    ring.clear();
                    gate = false;
                    try { wait(); } catch (InterruptedException stop) { return; }
                }
                if (!running || Thread.currentThread() != thread) break;
            }
            int n = input.read(s, 0, CHUNK);
            if (Thread.currentThread() != thread) break;
            if (n <= 0) { if (n < 0 && !muted && epoch == micEpoch) break; epoch = micEpoch; continue; }
            long now = SystemClock.elapsedRealtime();
            if (muted || epoch != micEpoch || paused || speaking || now < deafUntil) {
                epoch = micEpoch;
                ring.clear();                            // её голос и чужой звонок — мимо
                gate = false;
                continue;
            }
            double sum = 0;
            for (int i = 0; i < n; i++) { sum += (double) s[i] * s[i]; b[2 * i] = (byte) s[i]; b[2 * i + 1] = (byte) (s[i] >> 8); }
            double db = 10 * Math.log10(sum / n / (32768.0 * 32768.0) + 1e-12);
            // Нижний квантиль последних четырёх секунд устойчив к коротким всплескам.
            levels[samples++ % levels.length] = db;
            if (samples >= 50 && samples % 10 == 0) {
                double[] sorted = java.util.Arrays.copyOf(levels, Math.min(samples, levels.length));
                java.util.Arrays.sort(sorted);
                double target = Math.max(-75, Math.min(-36, sorted[sorted.length / 5]));
                floor += (target - floor) * (target < floor ? 0.65 : 0.25);
            }
            boolean voice = db > Math.max(floor + 10, -55);
            byte[] chunk = java.util.Arrays.copyOf(b, n * 2);
            if (voice) {
                if (!gate) {
                    gate = true;
                    for (byte[] p : ring) send(p, epoch);     // 1 с до начала фразы
                    ring.clear();
                }
                lastVoice = now;
                send(chunk, epoch);
            } else if (gate) {
                send(chunk, epoch);
                if (now - lastVoice > HANGOVER_MS) gate = false;
            } else {
                ring.addLast(chunk);
                while (ring.size() > PREROLL_CHUNKS) ring.removeFirst();
            }
        }
    }
}
