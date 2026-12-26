package io.github.helpfreedom.heather;

import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.nio.ByteBuffer;

/** Её голос на выбранном устройстве: куски MP3 от ElevenLabs (как пришли с компьютера) режутся на кадры,
 *  декодируются MediaCodec и играются AudioTrack в режиме звонка. Ничего не пишется на диск.
 *  Одна реплика за раз: begin(sid) → feed(…) → end(); когда доиграла — onPlayed(sid). */
final class Mp3Player {
    private static final String TAG = "HeatherMp3";

    interface Done { void onPlayed(int sid); }

    private final Done done;
    private final ByteArrayOutputStream pending = new ByteArrayOutputStream();
    private final Object lock = new Object();
    private volatile Thread thread;
    private volatile boolean running;
    private int sid = -1;
    private boolean ended;
    private boolean skippedId3;

    private final VoiceRoute route;

    Mp3Player(VoiceRoute route, Done d) {
        this.route = route;
        done = d;
    }

    void begin(int s) {
        synchronized (lock) {
            stopLocked();
            sid = s;
            ended = false;
            skippedId3 = false;
            pending.reset();
            running = true;
            thread = new Thread(() -> run(s), "heather-mp3");
            thread.start();
        }
    }

    void feed(int s, byte[] b, int off, int len) {
        synchronized (lock) {
            if (s != sid) return;
            pending.write(b, off, len);
            lock.notifyAll();
        }
    }

    void end(int s) {
        synchronized (lock) {
            if (s != sid) return;
            ended = true;
            lock.notifyAll();
        }
    }

    /** Оборвать («замолчи», новая реплика, разговор выключен). */
    void stop() {
        synchronized (lock) { stopLocked(); }
    }

    boolean active() { return running; }

    private void stopLocked() {
        running = false;
        sid = -1;
        lock.notifyAll();
        if (thread != null) thread.interrupt();
        thread = null;
    }

    /** Следующий целый кадр MP3 из накопленного (null — пока нет). */
    private byte[] nextFrame() {
        synchronized (lock) {
            if (!current()) return null;
            byte[] b = pending.toByteArray();
            int i = 0;
            if (!skippedId3 && b.length >= 10 && b[0] == 'I' && b[1] == 'D' && b[2] == '3') {
                int size = ((b[6] & 0x7f) << 21) | ((b[7] & 0x7f) << 14) | ((b[8] & 0x7f) << 7) | (b[9] & 0x7f);
                if (b.length < 10 + size) return null;
                i = 10 + size;
                skippedId3 = true;
            } else if (b.length >= 3) {
                skippedId3 = true;
            }
            while (i + 4 <= b.length) {
                if ((b[i] & 0xff) == 0xff && (b[i + 1] & 0xe0) == 0xe0) {
                    int len = frameLength(b[i + 1], b[i + 2]);
                    if (len > 4) {
                        if (i + len > b.length) break;
                        byte[] fr = new byte[len];
                        System.arraycopy(b, i, fr, 0, len);
                        pending.reset();
                        pending.write(b, i + len, b.length - i - len);
                        return fr;
                    }
                }
                i++;                                      // мусор до синхрослова — пропустить
            }
            if (i > 0 && i <= b.length) {
                pending.reset();
                pending.write(b, i, b.length - i);
            }
            return null;
        }
    }

    // MPEG-1/2/2.5 Layer III
    private static final int[][] BITRATES = {
            {0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, -1},   // MPEG-1
            {0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, -1}};      // MPEG-2/2.5
    private static final int[][] RATES = {{44100, 48000, 32000}, {22050, 24000, 16000}, {11025, 12000, 8000}};

    static int frameLength(byte h1, byte h2) {
        int ver = (h1 >> 3) & 3;            // 3 — MPEG-1, 2 — MPEG-2, 0 — MPEG-2.5
        int layer = (h1 >> 1) & 3;          // 1 — Layer III
        if (ver == 1 || layer != 1) return -1;
        int bi = (h2 >> 4) & 15, si = (h2 >> 2) & 3, pad = (h2 >> 1) & 1;
        if (si == 3) return -1;
        int br = BITRATES[ver == 3 ? 0 : 1][bi];
        if (br <= 0) return -1;
        int rate = RATES[ver == 3 ? 0 : ver == 2 ? 1 : 2][si];
        return (ver == 3 ? 144000 : 72000) * br / rate + pad;
    }

    static int sampleRate(byte h1, byte h2) {
        int ver = (h1 >> 3) & 3, si = (h2 >> 2) & 3;
        return RATES[ver == 3 ? 0 : ver == 2 ? 1 : 2][si];
    }

    private boolean current() {
        return running && Thread.currentThread() == thread;
    }

    private void run(int mySid) {
        MediaCodec codec = null;
        AudioTrack track = null;
        long written = 0;
        int rate = 0, channels = 1;
        boolean eosQueued = false, eosOut = false, playing = false;
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        byte[] first = null;
        try {
            // первый кадр — формат
            while (current() && first == null) {
                first = nextFrame();
                if (first == null) {
                    synchronized (lock) {
                        if (ended && pending.size() < 4) break;
                        lock.wait(50);
                    }
                }
            }
            if (first == null) { finish(mySid, true); return; }
            rate = sampleRate(first[1], first[2]);
            channels = ((first[3] >> 6) & 3) == 3 ? 1 : 2;
            MediaFormat fmt = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_MPEG, rate, channels);
            codec = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_MPEG);
            codec.configure(fmt, null, null, 0);
            codec.start();
            int chMask = channels == 1 ? AudioFormat.CHANNEL_OUT_MONO : AudioFormat.CHANNEL_OUT_STEREO;
            int min = AudioTrack.getMinBufferSize(rate, chMask, AudioFormat.ENCODING_PCM_16BIT);
            track = new AudioTrack.Builder()
                    .setAudioAttributes(new AudioAttributes.Builder()
                            .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                    .setAudioFormat(new AudioFormat.Builder().setSampleRate(rate)
                            .setChannelMask(chMask).setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                    .setBufferSizeInBytes(Math.max(min * 4, rate * 2 * channels))   // ~1 с
                    .setTransferMode(AudioTrack.MODE_STREAM).build();
            synchronized (lock) {
                if (!current()) return;
                route.attach(track);
            }
            long startAt = (long) (rate * 0.15);          // буфер против рывков сети: 150 мс
            byte[] fr = first;
            long pts = 0;
            while (current() && !eosOut) {
                if (!eosQueued) {
                    if (fr == null) fr = nextFrame();
                    if (fr != null) {
                        int ix = codec.dequeueInputBuffer(5000);
                        if (ix >= 0) {
                            ByteBuffer ib = codec.getInputBuffer(ix);
                            ib.clear();
                            ib.put(fr);
                            codec.queueInputBuffer(ix, 0, fr.length, pts, 0);
                            pts += 1152L * 1_000_000 / rate;
                            fr = null;
                        }
                    } else {
                        boolean e;
                        synchronized (lock) { e = ended; }
                        if (e) {
                            int ix = codec.dequeueInputBuffer(5000);
                            if (ix >= 0) {
                                codec.queueInputBuffer(ix, 0, 0, pts, MediaCodec.BUFFER_FLAG_END_OF_STREAM);
                                eosQueued = true;
                            }
                        } else {
                            synchronized (lock) { lock.wait(10); }
                        }
                    }
                }
                int ox = codec.dequeueOutputBuffer(info, 5000);
                if (ox >= 0) {
                    if (info.size > 0) {
                        ByteBuffer ob = codec.getOutputBuffer(ox);
                        byte[] pcm = new byte[info.size];
                        ob.position(info.offset);
                        ob.get(pcm);
                        if (!current()) return;
                        track.write(pcm, 0, pcm.length);
                        written += pcm.length / (2L * channels);
                        if (!playing && written >= startAt) { track.play(); route.applyVolume(); playing = true; }
                    }
                    codec.releaseOutputBuffer(ox, false);
                    if ((info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0) eosOut = true;
                }
            }
            if (!current()) return;
            if (!playing && written > 0) { track.play(); route.applyVolume(); playing = true; }
            // доиграть до конца: позиция воспроизведения дошла до записанного
            long deadline = System.currentTimeMillis() + 2000 + written * 1000 / Math.max(rate, 1);
            while (current() && playing && track.getPlaybackHeadPosition() < written
                    && System.currentTimeMillis() < deadline) {
                Thread.sleep(20);
            }
            if (current()) finish(mySid, false);
        } catch (InterruptedException ignored) {
        } catch (Exception e) {
            Log.w(TAG, "голос: " + e);
            finish(mySid, true);
        } finally {
            if (track != null) route.detach(track);
            if (track != null) { try { track.pause(); track.flush(); track.release(); } catch (Exception ignored) { } }
            if (codec != null) { try { codec.stop(); codec.release(); } catch (Exception ignored) { } }
        }
    }

    private void finish(int s, boolean failed) {
        synchronized (lock) {
            if (!current() || sid != s) return;
            running = false;
            sid = -1;
        }
        done.onPlayed(s);
    }
}
