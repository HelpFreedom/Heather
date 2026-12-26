"""JVM-тест настоящей очереди. Аргумент — путь к org.json:json:20240303 из Maven Central."""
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
        public static final int MODE_PRIVATE=0;
        SharedPreferences data = new SharedPreferences();
        public SharedPreferences getSharedPreferences(String n,int mode){ return data; }
        public java.io.File getFilesDir(){return new java.io.File(".");}
    }""",
    "android.content.SharedPreferences": """public class SharedPreferences {
        java.util.Map<String,String> data=new java.util.HashMap<>();
        public java.util.Map<String,String> getAll(){return data;}
        public String getString(String k,String def){return data.getOrDefault(k,def);}
        public Editor edit(){return new Editor();}
        public class Editor {
            public Editor putString(String k,String value){data.put(k,value);return this;}
            public Editor remove(String k){data.remove(k);return this;}
            public void apply(){}
            public boolean commit(){return true;}
        }
    }""",
    "android.util.Base64": """public class Base64 {
        public static final int NO_WRAP=2;
        public static String encodeToString(byte[] bytes,int flags){return java.util.Base64.getEncoder().encodeToString(bytes);}
    }""",
    "io.github.helpfreedom.heather.Prefs": """class Prefs {
        String dev="a";
        String fp(){return "pc";}
        boolean paired(){return true;}
        String device(){return dev;}
    }""",
    "io.github.helpfreedom.heather.HeatherService": """class HeatherService { static class Obj extends org.json.JSONObject {} }""",
    "io.github.helpfreedom.heather.Check": """
    import org.json.*;
    import java.util.concurrent.*;
    class Check implements Outbox.Port {
        final BlockingQueue<JSONObject> wire=new LinkedBlockingQueue<>();
        public boolean send(JSONObject m){return wire.add(m);}
        public void changed(){}
        JSONObject message(String id) {
            return new JSONObject().put("cmd","send").put("draft",id).put("text","test");
        }
        JSONObject ack(String id,boolean ok){
            return new JSONObject().put("type","draft_result").put("draft",id).put("ok",ok);
        }
        JSONObject receive() throws Exception{
            JSONObject m=wire.poll(3,TimeUnit.SECONDS);
            assert m!=null; return m;
        }
        void run() throws Exception {
            android.content.Context context=new android.content.Context();
            Prefs p=new Prefs();
            Outbox q=new Outbox(context,p,this);
            try {
                q.draft("слова");
                assert q.enqueue(message("first"),true);
                assert q.draft().isEmpty();
                assert q.enqueue(message("second"),true);
                assert q.enqueue(message("second"),true);
                assert q.state().getInt("pending")==2 && wire.isEmpty();
                q.draft("ещё");
                q.close();
                q=new Outbox(context,p,this);
                assert q.draft().equals("ещё");
                p.dev="b";
                assert q.draft().isEmpty() && q.state().getInt("pending")==0;
                p.dev="a";
                q.link(true);
                assert receive().getString("draft").equals("first");
                assert wire.isEmpty();
                q.link(false);
                q.link(true);
                assert receive().getString("draft").equals("first");
                assert !q.receipt(ack("unknown",true));
                assert q.receipt(ack("first",true));
                assert receive().getString("draft").equals("second");
                assert q.receipt(ack("second",false)) && q.state().getBoolean("blocked");
                q.retry("second",false);
                assert receive().getString("draft").equals("second");
                q.receipt(ack("second",true));
                q.link(false);
                JSONObject att=q.stage(new java.io.ByteArrayInputStream(new byte[]{1,2,3}),"test","image/png");
                assert q.enqueue(message("photo").put("attachments",new JSONArray().put(att)),true);
                assert wire.isEmpty();
                q.link(true);
                JSONObject upload=receive();
                assert upload.getString("b64").equals("AQID");
                assert q.receipt(new JSONObject().put("type","attachment").put("token",upload.get("token"))
                        .put("att",new JSONObject().put("path","saved")));
                JSONObject photo=receive();
                assert photo.getJSONArray("attachments").getJSONObject(0).getString("path").equals("saved");
                q.close();
                q=new Outbox(context,p,this);
                q.link(true);
                assert receive().getString("draft").equals("photo");
                q.receipt(ack("photo",true));
                assert q.state().getInt("pending")==0 && wire.isEmpty();
            } finally {q.close();}
        }
        public static void main(String[] args) throws Exception {
            new Check().run(); System.out.println("Outbox OK");
        }
    }"""
}

with TemporaryDirectory() as tmp:
    path = Path(tmp)
    for name, code in stubs.items():
        dest = path / (name.replace(".", "/") + ".java")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("package " + name.rsplit(".", 1)[0] + ";\n" + code)
    source = root / "android/app/src/main/java/io/github/helpfreedom/heather/Outbox.java"
    subprocess.run(["javac", "-cp", jar, "-d", path, *path.rglob("*.java"), source], check=True)
    subprocess.run(["java", "-ea", "-cp", f"{jar}:{tmp}", "io.github.helpfreedom.heather.Check"], cwd=path, check=True, timeout=12)
