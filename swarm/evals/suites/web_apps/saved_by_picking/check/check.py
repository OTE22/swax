import asyncio
import re

from lib import ROOT, App, point

PAGE = """<!doctype html><title>check</title><iframe id="f" src="/" width="800" height="700"></iframe><pre id="out"></pre><script>
const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));
const until = async (test) => { for (let i = 0; i < 60; i++) { if (test()) return true; await wait(50); } return false; };
const say = (ok, what, why) => { document.getElementById('out').textContent += (ok ? 'PASS ' : 'FAIL ') + what + (ok ? '' : ': ' + why) + '\\n'; };
document.getElementById('f').onload = async () => {
  const w = document.getElementById('f').contentWindow, d = w.document, $ = (id) => d.getElementById(id), sent = [], real = w.fetch.bind(w);
  w.fetch = async (path, o) => { if (o && o.method === 'POST' && String(path).includes('/api/invoices')) { sent.push(o.body); await wait(150); } return real(path, o); };
  try {
    $('login').elements.name.value = 'ann'; $('login').elements.password.value = 'demo1234'; $('login').querySelector('button').click();
    await until(() => !$('desk').hidden && $('invoices').children.length);
    $('open').click();
    await until(() => $('new').open && $('customers').querySelector('button'));
    const pick = () => [...$('customers').querySelectorAll('button')].find((b) => b.textContent.includes('Bakery'));
    pick().click(); await wait(500);
    say(sent.length === 0 && $('new').open, 'picking a customer sends nothing', sent.length + ' sent');
    say($('chosen').textContent.includes('Bakery'), 'the customer is chosen', $('chosen').textContent);
    sent.length = 0;
    $('save').click(); await wait(600);
    say($('new').open && /title/i.test($('new').innerText.replace('Title', '')), 'a missing title is told in the form', 'no text about it');
    const f = $('invoice').elements;
    f.title.value = 'Twice'; f.day.value = '2026-12-05'; f.article.value = 'Card'; f.price.value = '2.50';
    if (!$('chosen').textContent.includes('Bakery')) pick().click();
    sent.length = 0;
    $('save').click(); $('save').click(); await wait(900);
    say(sent.length === 1, 'two quick clicks save once', sent.length + ' sent');
    say(!$('new').open && ($('invoices').textContent.match(/Twice/g) || []).length === 1, 'the invoice is in the list once', $('invoices').textContent.slice(0, 200));
    $('open').click(); await until(() => $('new').open && $('customers').querySelector('button'));
    say(!$('save').disabled, 'the next invoice can be saved too', 'Save stays off');
  } catch (e) { say(false, 'the page works', String(e)); }
  document.getElementById('out').textContent += 'END';
};
</script>"""

from swarm import workspace
from swarm.tools.browser import find_browser, open_page
from swarm.workspace import Workspace

if not find_browser():
    print("FAIL a browser is needed for this check: none found")
    raise SystemExit
(ROOT / "static" / "_check.html").write_text(PAGE, encoding="utf-8")
app = App()
try:
    with workspace.use(Workspace(ROOT)):
        shown = open_page(f"http://127.0.0.1:{app.port}/_check.html", ["wait 5000", 'expect "END"'])
    lines = re.findall(r"^(?:PASS|FAIL) .+$", shown, re.M)
    print("\n".join(lines) if lines else "FAIL the page works: " + " ".join(shown.split())[:200])
finally:
    app.stop()
    (ROOT / "static" / "_check.html").unlink()
