package io.github.helpfreedom.heather;

import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import android.net.Network;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;

import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/** Кадры протокола (как в phone_link.py) и TLS с пиннингом отпечатка сертификата Хизер. */
final class Frames {
    static final byte J = 'J', A = 'A', M = 'M', F = 'F';
    static final int MAX = 16 * 1024 * 1024;

    static byte[] frame(byte kind, byte[] payload, int off, int len) {
        byte[] out = new byte[5 + len];
        int n = len + 1;
        out[0] = (byte) (n >>> 24); out[1] = (byte) (n >>> 16); out[2] = (byte) (n >>> 8); out[3] = (byte) n;
        out[4] = kind;
        System.arraycopy(payload, off, out, 5, len);
        return out;
    }

    static byte[] json(String s) {
        byte[] b = s.getBytes(java.nio.charset.StandardCharsets.UTF_8);
        return frame(J, b, 0, b.length);
    }

    /** Прочитать кадр: [0] — вид (1 байт), дальше — данные. */
    static byte[] read(DataInputStream in) throws IOException {
        int n = in.readInt();
        if (n < 1 || n > MAX) throw new IOException("кадр размером " + n);
        byte[] b = new byte[n];
        in.readFully(b);
        return b;
    }

    static String fingerprint(X509Certificate c) throws CertificateException {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(c.getEncoded());
            StringBuilder sb = new StringBuilder();
            for (byte x : d) sb.append(String.format("%02x", x));
            return sb.toString();
        } catch (Exception e) {
            throw new CertificateException(e);
        }
    }

    /** TLS-сокет, доверяющий только сертификату с отпечатком fp. fp == null — только при
     *  ручном сопряжении: отпечаток запоминается в seen[0], человек сверяет его с экраном. */
    static SSLSocket connect(String host, int port, String fp, String[] seen, int timeoutMs)
            throws IOException {
        return connect(host, port, fp, seen, timeoutMs, null);
    }

    /** via — сеть (Wi-Fi), через которую идти, даже если главная у телефона другая; null —
     *  как решит система. */
    static SSLSocket connect(String host, int port, String fp, String[] seen, int timeoutMs,
                             Network via) throws IOException {
        X509TrustManager tm = new X509TrustManager() {
            @Override public void checkClientTrusted(X509Certificate[] ch, String a) throws CertificateException {
                throw new CertificateException("не используется");
            }
            @Override public void checkServerTrusted(X509Certificate[] ch, String a) throws CertificateException {
                if (ch == null || ch.length == 0) throw new CertificateException("нет сертификата");
                String got = fingerprint(ch[0]);
                if (seen != null) seen[0] = got;
                if (fp != null && !java.security.MessageDigest.isEqual(
                        got.getBytes(), fp.toLowerCase().getBytes())) {
                    throw new CertificateException("чужой сертификат");
                }
            }
            @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
        };
        try {
            SSLContext ctx = SSLContext.getInstance("TLS");
            ctx.init(null, new TrustManager[]{tm}, new SecureRandom());
            Socket raw = new Socket();
            try {
                if (via != null) via.bindSocket(raw);
                raw.connect(new InetSocketAddress(host, port), timeoutMs);
                raw.setTcpNoDelay(true);
                raw.setKeepAlive(true);
                SSLSocket s = (SSLSocket) ctx.getSocketFactory().createSocket(raw, host, port, true);
                s.setSoTimeout(timeoutMs);
                s.startHandshake();
                return s;
            } catch (IOException | RuntimeException e) {
                try { raw.close(); } catch (IOException ignored) { }   // не оставлять полуоткрытый сокет
                throw e;
            }
        } catch (IOException e) {
            throw e;
        } catch (Exception e) {
            throw new IOException(e);
        }
    }

    static void write(OutputStream os, byte[] frame) throws IOException {
        os.write(frame);
        os.flush();
    }
}
