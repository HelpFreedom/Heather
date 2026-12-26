"""Проверка цикла Link на JVM. Вместо Android и сети используются локальные подмены."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import subprocess
import sys

jar = Path(sys.argv[1]).resolve()
if hashlib.sha256(jar.read_bytes()).hexdigest() != "3cf6cd6892e32e2b4c1c39e0f52f5248a2f5b37646fdfbb79a66b46b618414ed":
    raise SystemExit("Нужен org.json:json:20240303")
root = Path(__file__).resolve().parents[1]
stubs = {
    "android.content.Context": """public class Context {
        public final android.net.ConnectivityManager cm = new android.net.ConnectivityManager();
        public <T> T getSystemService(Class<T> type) {return type.cast(cm);}
    }""",
    "android.net.Network": """public class Network {
        public final int transport;
        public Network(int transport) {this.transport = transport;}
        public void bindSocket(java.net.DatagramSocket ds) throws java.io.IOException {
            throw new java.io.IOException("no discovery during test");
        }
    }""",
    "android.net.NetworkCapabilities": """public class NetworkCapabilities {
        public static final int TRANSPORT_WIFI=1, TRANSPORT_ETHERNET=3, TRANSPORT_VPN=4;
        private final Network n;
        NetworkCapabilities(Network n){this.n=n;}
        public boolean hasTransport(int t){return n.transport==t;}
    }""",
    "android.net.ConnectivityManager": """public class ConnectivityManager {
        public volatile Network[] networks = {new Network(0), new Network(4)};
        public Network[] getAllNetworks(){return networks;}
        public NetworkCapabilities getNetworkCapabilities(Network n){return new NetworkCapabilities(n);}
        public LinkProperties getLinkProperties(Network n){return null;}
    }""",
    "android.net.LinkAddress": """public class LinkAddress {
        public java.net.InetAddress getAddress(){return null;}
        public int getPrefixLength(){return 0;}
    }""",
    "android.net.LinkProperties": """public class LinkProperties {
        public java.util.List<LinkAddress> getLinkAddresses(){return java.util.List.of();}
    }""",
    "android.util.Log": "public class Log {public static int i(String tag,String text){return 0;}}",
    "io.github.helpfreedom.heather.Check": """
    import android.net.Network;
    import android.content.Context;
    import java.io.*;
    import java.util.concurrent.*;
    import org.json.JSONObject;
    class Prefs {
        volatile boolean internet;
        String fp(){return null;} // UDP не нужен, известен адрес компьютера
        boolean paired(){return true;}
        boolean internet(){return internet;}
        String ticket(){return "ticket";}
        String host(){return "home";}
        String nodeId(){return null;}
        String token(){return "test";}
        int port(){return 8795;}
        void setHost(String host){}
        void setInternet(boolean on){}
        void setTicket(String t){}
        void forget(){throw new AssertionError();}
    }
    class Tunnel {
        String path;
        boolean available(){return true;}
        int ensure(String ticket){return 4567;}
        void stop(){}
    }
    class Frames {
        static final byte A=1, J=2;
        static byte[] frame(byte kind, byte[] b, int at, int n){throw new AssertionError();}
        static byte[] read(DataInputStream in){throw new AssertionError();}
        static byte[] json(String s){throw new AssertionError();}
        static void write(OutputStream os, byte[] bytes){throw new AssertionError();}
        static javax.net.ssl.SSLSocket connect(String host, int port, String fp, String[] seen,
                                              int timeout, Network via) throws IOException {
            Check.events.add(via==null ? host+":"+port : "local "+via.transport);
            throw new IOException("нет соединения");
        }
    }
    public class Check implements Link.Sink {
        static final BlockingQueue<String> events=new LinkedBlockingQueue<>();
        public void onJson(JSONObject m){}
        public void onBinary(byte[] f){}
        public void onUnpaired(String s){throw new AssertionError();}
        public void onLink(boolean up, String text){
            if(text.contains("Жду домашнюю сеть"))events.add("wait");
        }
        static void expect(String expected) throws Exception {
            String value=events.poll(2, TimeUnit.SECONDS);
            if(!expected.equals(value)) throw new AssertionError(expected+" vs "+value);
        }
        public static void main(String[] argv) throws Exception {
            Context context=new Context();
            Prefs prefs=new Prefs();
            Link link=new Link(context,prefs,new Tunnel(),new Check());
            link.start();
            try {
                expect("wait");
                link.kick();
                assert events.poll(150, TimeUnit.MILLISECONDS)==null;
                for(int transport:new int[]{1,3}){
                    Network net=new Network(transport);
                    context.cm.networks=new Network[]{new Network(0),net};
                    link.kick();
                    expect("local "+transport);
                    context.cm.networks=new Network[]{new Network(0)};
                    link.lost(net);
                    expect("wait");
                }
                prefs.internet=true;
                link.reconnect();
                expect("127.0.0.1:4567");
                prefs.internet=false;
                link.reconnect();
                expect("wait");
                System.out.println("Link OK: mobile, VPN, Wi-Fi, Ethernet, tunnel, home");
            } finally {link.stop();}
        }
    }""",
}

with TemporaryDirectory() as tmp:
    path = Path(tmp)
    for name, code in stubs.items():
        dest = path / (name.replace(".", "/") + ".java")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("package " + name.rsplit(".", 1)[0] + ";\n" + code)
    source = root / "android/app/src/main/java/io/github/helpfreedom/heather/Link.java"
    subprocess.run(["javac", "-cp", jar, "-d", path, *path.rglob("*.java"), source], check=True)
    subprocess.run(["java", "-ea", "-cp", f"{jar}:{tmp}", "io.github.helpfreedom.heather.Check"], cwd=path, check=True, timeout=15)
