"""xvfb-run -a python3 -B scripts/test-activity-ui.py — автономный тест WebKitGTK."""
import gi
from pathlib import Path
import shutil
import sys
import tempfile

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gtk, WebKit2, GLib

passed = False
window = Gtk.Window()
phone = "--phone" in sys.argv
window.set_default_size(320 if "--compact" in sys.argv else 360 if phone or "--narrow" in sys.argv else 650,
                        550 if "--compact" in sys.argv else 860)
view = WebKit2.WebView()
window.add(view)
window.show_all()
window.present()
view.grab_focus()


def finished(web, result):
    global passed
    try:
        text = web.evaluate_javascript_finish(result).to_string()
        print(text)
        passed = text == "OK"
    finally:
        Gtk.main_quit()


def loaded(web, stage):
    if stage != WebKit2.LoadEvent.FINISHED:
        return
    web.evaluate_javascript("""
        (() => {
          let req = [];
          send = data => req.push(data);
          setView("chat");
          H.receive({type:"auto", on:true, running:false, waiting:true, paused:"Жду твоего поручения",
                     next_ms:0, step:1, study:false});
          if (!document.querySelector("#auto-timer").hidden ||
              document.querySelector("#auto-detail-text").textContent !== "Жду твоего поручения" ||
              document.querySelector("#auto-phase").textContent.includes("шаг")) return "idle autorun";
          H.receive({type:"auto", on:false, waiting:false, paused:""});
          Activity.init(send, () => {});
          document.querySelector('#btn-activity').click();
          if (req.at(-1)?.cmd !== 'activity') return 'no command';
          const sample = {type:'activity', status:'проверяет', busy:true, auto:{on:true}, device:window.HEATHER_PHONE ? 'pc' : 'phone',
              jobs:[{id:4, title:'<img onerror=alert(1)> Собери список книг', label:'В работе', phase:'active'}],
              reminders:[{id:8,title:'Проверить почту',when:'Когда вернёшься'}],
              attempts:[{action:'image', status:'partial', updated:1},
                        {action:'music_next', label:'Музыкальный плеер', status:'ok', updated:2},
                        {action:'other', label:'Итог фоновой проверки', status:'ok', updated:3},
                        {action:'timer', label:'Просмотр таймеров', status:'unknown', updated:4}],
              session_tokens:97205, tokens:2100, categories:{'Сон':2100}, cached:{'Сон':1800},
              quota:{state:'ready',checked:1797103600,limits:[
                {period:'5 ч',percent:3,remaining:11631,total:12000,unit:'кредитов',reset:1797107225},
                {period:'Неделя',percent:17,remaining:49364,total:60000,unit:'кредитов',reset:1797283793}]},
              expenses:{rubles:'1.05', frames:2,unknown:1}, modules:['Плеер'],broken:[]};
          H.receive(sample);
          const pane = document.getElementById('act-content');
          const quota = pane.querySelector('.act-quota');
          if (!quota || !quota.textContent.includes('Использовано 3%') ||
              !quota.textContent.includes('Использовано 17%') || !quota.textContent.includes('Сброс') ||
              !quota.textContent.includes((11631).toLocaleString("ru")) ||
              Array.from(quota.querySelectorAll('progress'), el => el.value).join() !== '3,17') return 'quota';
          const local = pane.querySelector('[data-key="costs"]');
          if (!local?.textContent.includes('Из кэша') || !local.textContent.includes('Сон')) return 'local';
          local.open = true;
          H.receive({...sample, quota:{state:'unavailable'}});
          if (pane.querySelector('progress') || !pane.textContent.includes('недоступны')) return 'quota offline';
          H.receive(sample);
          if (!pane.querySelector('[data-key="costs"]').open) return 'details lost';
          if (!pane.textContent.includes('Проверить почту') || pane.querySelector('img')) return 'render';
          if (!pane.textContent.includes('Музыкальный плеер') || pane.textContent.includes('music_next')) return 'action label';
          if (!pane.textContent.includes('Итог фоновой проверки') || !pane.textContent.includes('Просмотр таймеров') ||
              pane.textContent.includes('Инструмент')) return 'missing label';
          if (!pane.textContent.includes('Текущая сессия') ||
              !pane.textContent.includes((97205).toLocaleString("ru"))) return 'activity tokens';
          if (getComputedStyle(document.querySelector('#log')).display !== 'none') return 'overlap';
          if (window.HEATHER_PHONE) {
            const bar = document.getElementById('phone-bar');
            if (!bar || !document.body.classList.contains('phone')) return 'missing phone shell';
            if (window.readyCalls?.length !== 1 || !window.readyCalls[0]) return 'early or missing phone ready';
            bar.hidden = false;
            if (!bar.clientHeight || bar.getBoundingClientRect().bottom > window.innerHeight) return 'bar hidden';
          }
          if (pane.clientWidth < 250 || pane.scrollWidth > pane.clientWidth) return 'size';
          pane.querySelector('.act-controls button').click();
          if (req.at(-1).action !== 'pause' || req.at(-1).id !== 4) return 'pause';
          pane.querySelector('.act-line button').click();
          if (req.at(-1).action !== 'here') return 'switch';
          const jobs = Array.from({length:20}, (_,i)=>({...sample.jobs[0],id:i+1,phase:"queued"}));
          H.receive({...sample, jobs, jobs_total:21, jobs_offset:0, jobs_page_size:20});
          if (!pane.textContent.includes("1–20 из 21")) return "total jobs";
          pane.querySelector(".act-controls button").click();
          if (req.at(-1).jobs_offset !== 20) return "next jobs";
          H.receive({...sample, jobs:[{...jobs[0],id:21}], jobs_total:21, jobs_offset:20, jobs_page_size:20});
          if (!pane.textContent.includes("21–21 из 21") || pane.textContent.includes("Запустить")) return "last jobs";
          pane.querySelector(".act-controls button").click();
          if (req.at(-1).jobs_offset !== 0) return "previous jobs";
          H.receive(sample);
          const first = pane.querySelector(".act-event");
          first.click();
          if (!first.parentElement.open) return "details";
          document.querySelector("#act-library").click();
          if (req.at(-1)?.cmd !== "library") return "open history";
          H.receive({type:"library", seq:req.at(-1).seq, messages:[
            {role:"user", text:"тест <svg onload=x>", id:24, ts:1, attachments:[]}]});
          const library = document.querySelector("#library");
          if (library.clientWidth < 1 || library.scrollWidth > library.clientWidth || library.querySelector("svg"))
              return "history width or unsafe text";
          library.querySelector(".lib-star").click();
          if (req.at(-1)?.mode !== "favorite" || req.at(-1)?.id !== 24 || !req.at(-1)?.value) return "star";
          library.querySelector(".lib-answer").click();
          if (!library.hidden || S.quote?.id !== 24 || document.querySelector("#reply-ref").hidden) return "quote";
          document.querySelector("#reply-ref").click();
          if (S.quote) return "cancel quote";
          document.querySelector('#act-close').click();
          if (getComputedStyle(document.querySelector('#log')).display === 'none') return 'chat hidden';
          if (window.HEATHER_PHONE) {
            const usage = document.querySelector('#status-usage');
            H.receive({type:'usage', session_tokens:123456, text:'desktop usage'});
            if (usage.hidden || !usage.textContent.includes((123456).toLocaleString('ru')) ||
                usage.scrollWidth > usage.clientWidth) return 'phone tokens clipped';
            const gear = document.querySelector('#btn-settings');
            if (gear.hidden || !gear.clientWidth) return 'gear hidden';
            gear.click();
            const panel = document.querySelector('.phone-settings');
            if (!panel || panel.scrollWidth > panel.clientWidth || panel.clientHeight > innerHeight) return 'sheet size ' + [panel?.scrollWidth,panel?.clientWidth,panel?.clientHeight,innerHeight, ...Array.from(panel.children).map(e=>e.tagName+' '+e.getBoundingClientRect().right)];
            const current = () => document.querySelector('#voice-outputs button[aria-pressed=true]')?.dataset.output;
            if (current() !== 'auto') return 'initial audio';
            const volume = document.querySelector("#voice-volume");
            volume.value = 52;
            volume.oninput();
            if (req.at(-1).cmd !== "voice_volume" || req.at(-1).value !== 52) return "volume";
            for (const mode of ['speaker', 'earpiece', 'auto', 'earpiece']) {
              document.querySelector('[data-output='+mode+']').click();
              if (req.at(-1)?.cmd !== 'voice_output' || req.at(-1)?.value !== mode) return 'speaker command';
              window.testPhone.output = mode;
              H.receive({type:'voice_output'});
              if (current() !== mode) return 'wrong selection';
            }
            window.testPhone.talk = true;
            window.testPhone.route = 'разговорный динамик';
            H.receive({type:'talk', on:true});
            if (!document.querySelector('#phone-route').textContent.includes('разговорный')) return 'live output';
            document.querySelector("#phone-bar .mic-dot").click();
            if (req.at(-1).cmd !== "mute_mic" || !req.at(-1).value) return "mic";
            window.testPhone.muted = true;
            H.receive({type:"voice_output"});
            if (!document.querySelector("#phone-bar").textContent.includes("выключен")) return "mic state";
            if (document.querySelector("#phone-bar").scrollWidth > innerWidth) return "voice bar overflow";
            H.receive({type:'usage', session_tokens:0});
            if (!document.querySelector('#phone-context').textContent.endsWith('0')) return 'session reset';
            HEATHER_BACK();
            gear.click();
            if (current() !== 'earpiece') return 'selection lost';
            H.receive({type:"shared_text", text:"проверка"});
            if (document.querySelector("#input").value !== "проверка" || !window.savedDraft?.value) return "share draft";
            submit();
            if (!window.testOutgoing?.draft || window.testOutgoing?.text !== "проверка" || window.savedDraft.value)
              return "enqueue";
            H.receive({type:"outbox",pending:1,head:"first",blocked:true});
            document.querySelector("#outbox button").click();
            if (req.at(-1).cmd !== "retry_outbox") return "retry";
            HEATHER_BACK();
            document.querySelector('#btn-modes').click();
            if (!document.querySelector('#sheet .row')) return 'modes broken';
            HEATHER_BACK();
          }
          if (!window.HEATHER_PHONE) {
            const css = document.createElement('style');
            css.textContent = '.fan-item, .fan-label {transition: none !important}';
            document.head.appendChild(css);
            setView("fan");
            for (const mode of ['text', 'voice', 'walk']) {
              for (const count of [0, 4]) {
                S.mode = mode;
                S.fanExtra = Array.from({length:count}, (_,i) => ({id:String(i), module:'test', title:'Щ'.repeat(60)}));
                for (const tray of [12, 190, window.innerWidth - 12]) {
                  document.documentElement.style.setProperty('--tray-x', tray + 'px');
                  buildFan();
                  const items = Array.from(document.querySelectorAll('.fan-item'));
                  const boxes = items.map(b => b.getBoundingClientRect());
                  const bottom = Math.max(...boxes.map(b => b.bottom));
                  for (const [i, button] of items.entries()) {
                    const rect = boxes[i];
                    if (rect.left < 0 || rect.right > window.innerWidth) return 'button clipped';
                    for (const other of boxes.slice(i + 1)) {
                      const distance = Math.hypot(rect.x + rect.width/2 - other.x - other.width/2,
                                                  rect.y + rect.height/2 - other.y - other.height/2);
                      if (distance < (rect.width + other.width) / 2) return 'buttons collide';
                    }
                    button.dispatchEvent(new MouseEvent('mouseenter'));
                    const tip = document.querySelector('.fan-label.visible');
                    if (!tip || tip.textContent !== button.getAttribute('aria-label')) return 'wrong label';
                    const box = tip.getBoundingClientRect();
                    if (box.left < 7 || box.right > window.innerWidth - 7 || box.top < bottom + 5 ||
                        box.bottom > window.innerHeight || tip.scrollWidth > tip.clientWidth) return 'clipped label ' + i;
                    button.dispatchEvent(new MouseEvent('mouseleave'));
                    if (tip.classList.contains('visible')) return 'stale label';
                  }
                  items[1].blur();
                  items[1].focus();
                  if (!document.querySelector('.fan-label.visible')) return 'keyboard label ' + [mode, count, tray, document.hasFocus(), document.activeElement.tagName];
                }
              }
            }
          }
          return 'OK';
        })()
    """, -1, None, None, None, finished)


view.connect("load-changed", loaded)
project = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as temp:
    page = project / "ui/index.html"
    if phone:
        target = Path(temp) / "web"
        shutil.copytree(page.parent, target)
        shutil.copytree(project / "android/app/src/main/assets/phone", target / "phone")
        (target / "native-stub.js").write_text("""
          window.readyCalls = [];
          window.testPhone = {up: true, output: 'auto'};
          window.HeatherNative = {
            state: () => JSON.stringify(window.testPhone),
            draft: () => "",
            saveDraft: raw => window.savedDraft = JSON.parse(raw),
            enqueue: raw => {window.testOutgoing = JSON.parse(raw); return true;},
            post: raw => {
              if (JSON.parse(raw).cmd === 'ready') {
                window.readyCalls.push(!!(window.H?.receive && document.querySelector('#phone-bar')));
              }
            }
          };
        """)
        page = target / "index.html"
        html = page.read_text().replace("</head>", '<link rel="stylesheet" href="phone/phone.css"></head>')
        html = html.replace('<script src="markdown.js">', '<script src="native-stub.js"></script><script src="phone/phone-pre.js"></script><script src="markdown.js">')
        html = html.replace('</body>', '<script src="phone/phone.js"></script></body>')
        page.write_text(html)
    view.load_uri(page.as_uri())
    GLib.timeout_add_seconds(12, Gtk.main_quit)
    Gtk.main()
sys.exit(0 if passed else 1)
