"""Notes when the server can't be reached: kept on the device, written offline, saved when it's back.

1. The note store and the hub: a new note may bring its own id and created time (a note written offline keeps its
   link); sending it again changes nothing and says it existed.
2. In a browser (Edge through Playwright; skipped when that isn't installed), with the real web server and hub
   stopped and started again:
   - the app opens with the server down (sw.js), shows the note list kept on the device and opens a note opened before;
   - a new note written with the server down, and a change to an older one, are saved when it's back;
   - with only the hub down (the web server answers 502), the editor keeps the text and saves it when the hub is back;
   - a note changed elsewhere while this device was offline waits for a choice instead of being overwritten.
"""
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub", "enrich"):
    (ROOT / n).mkdir(parents=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


HUB_PORT, WEB_PORT = free_port(), free_port()
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="UTC", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="", HUB_URL=f"http://127.0.0.1:{HUB_PORT}")

from starlette.testclient import TestClient  # noqa: E402

from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.notes import NoteError, NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

ADMIN = "a" * 40
ME = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def refused(fn, *args, words=""):
    try:
        fn(*args)
    except NoteError as e:
        return words in str(e)
    return False


# ------------------------------------------------------------------ 1. the store and the hub

store = NoteStore(ROOT / "hub-notes", ZoneInfo("UTC"))
when = time.time() - 3600
n = store.create({"id": "n_20261211_a1b2c3", "created": when, "title": "Written offline", "body": "- buy stamps"})
ok(n["id"] == "n_20261211_a1b2c3" and abs(n["created"] - when) < 1e-6 and "existed" not in n,
   "a new note keeps the id and created time the page chose")
again = store.create({"id": "n_20261211_a1b2c3", "created": when, "title": "Changed", "body": "other"})
ok(again.get("existed") and again["title"] == "Written offline" and len(store.list()) == 1,
   "sending it again changes nothing and says it existed")
ok(refused(store.create, {"id": "../etc/passwd"}, words="id must look like"), "an id in another form is refused")
ok(refused(store.create, {"id": "n_20261211_ffffff", "created": time.time() - 400 * 86400}, words="created"),
   "a created time more than a year back is refused")
ok(refused(store.create, {"created": True}, words="created"), "so is one that isn't a number")
plain = store.create({"title": "No id"})
ok(plain["id"].startswith("n_") and plain["id"] != n["id"], "without an id the server makes one, as before")

db = HubDB(ROOT / "hub" / "hub.db")
client = TestClient(build_app(db, store, Publisher(db, store, ROOT / "hub-pub"), ADMIN, "i" * 40))
r = client.post("/notes", headers=ME, json={"id": "n_20261211_0d0d0d", "title": "Via the hub"})
ok(r.status_code == 201, "the hub creates it (201)")
r = client.post("/notes", headers=ME, json={"id": "n_20261211_0d0d0d", "title": "Via the hub"})
ok(r.status_code == 200 and r.json()["existed"], "sent again: 200 with existed")

# ------------------------------------------------------------------ 2. in a browser, with the servers going down

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skipped: playwright is not installed (py -m pip install playwright)")
    sys.exit(0)

import uvicorn  # noqa: E402

from notesearch import server  # noqa: E402

notes = NoteStore(ROOT / "browser-notes", ZoneInfo("UTC"))
hub_db = HubDB(ROOT / "browser-hub.db")
svc = SimpleNamespace(notes=notes, reviews=None, priorities=None, ask=None, day=None, metrics=None, documents=None)
hub_app = build_app(hub_db, notes, Publisher(hub_db, None, ROOT / "hub-pub", notes_for=lambda u: notes), ADMIN, "i" * 40,
                    for_user=lambda u: svc)
web_app = lambda: server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token=ADMIN)  # new each start


class Running:
    """A server that can be stopped and started again on the same port (the server going down and coming back)."""

    def __init__(self, make, port):
        self.make, self.port, self.srv, self.thread = make, port, None, None  # make: a function returning the ASGI app
        self.start()

    def start(self):
        self.srv = uvicorn.Server(uvicorn.Config(self.make(), host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.srv.started:
                return
            time.sleep(0.05)
        raise RuntimeError(f"server on {self.port} didn't start")

    def stop(self):
        self.srv.should_exit = True
        self.thread.join(10)


hub = Running(lambda: hub_app, HUB_PORT)
web = Running(web_app, WEB_PORT)
URL = f"http://127.0.0.1:{WEB_PORT}/"
by_title = lambda t: next((x for x in notes.list() if x["title"] == t), None)

with sync_playwright() as p:
    try:
        browser = p.chromium.launch(channel="msedge", headless=True)
    except Exception as e:  # noqa: BLE001
        print(f"skipped: Edge didn't start for Playwright ({type(e).__name__})")
        sys.exit(0)
    ctx = browser.new_context()
    ctx.add_init_script("localStorage.setItem('noteMode', 'edit')")  # the Markdown box: simplest to type into
    page = ctx.new_page()
    page.on("dialog", lambda d: d.accept())
    page.goto(URL + "#/notes")
    page.wait_for_selector(".note-list")
    ok(page.evaluate("navigator.serviceWorker.ready.then(() => true)"), "the service worker is installed")

    # a note made and saved while everything is up
    page.click("button:text-is(\"New note\")")
    page.wait_for_selector(".ed-title")
    page.fill(".ed-title", "Packing list")
    page.fill(".ed-body", "- passport")
    page.wait_for_selector("text=/Saved \\d/", timeout=10000)
    packing = by_title("Packing list")
    ok(packing and packing["id"] in page.url, "online: the note is on the server with the id the page made")

    # ---- the whole server goes down
    web.stop()
    hub.stop()
    page.goto(URL + "#/today")
    page.reload()
    page.wait_for_selector("text=Notes still work without the server", timeout=15000)
    ok(True, "with the server down the app still opens (from sw.js) and points to Notes")
    page.goto(URL + "#/notes")
    page.wait_for_selector(".offline-note", timeout=10000)
    ok(page.is_visible(f'.note-item[data-id="{packing["id"]}"]'), "the note list kept on this device is shown")

    page.click("button:text-is(\"New note\")")
    page.wait_for_selector(".ed-title")
    ok("Not on the server yet" in page.inner_text(".ed-toolbar"), "a new note starts on this device")
    page.fill(".ed-title", "Written offline")
    page.fill(".ed-body", "- buy stamps\n- call the plumber")
    page.wait_for_selector("text=Kept on this device")
    offline_id = page.url.split("id=")[1]

    page.click(f'.note-item[data-id="{packing["id"]}"]')
    page.wait_for_function("document.querySelector('.ed-title')?.value === 'Packing list'")
    ok("copy kept on this device" in page.inner_text(".ed-offline"), "a note opened before opens from this device")
    ok(page.input_value(".ed-body") == "- passport", "with its text")
    page.fill(".ed-body", "- passport\n- charger")
    page.wait_for_timeout(300)

    page.goto(URL + "#/today")
    page.wait_for_selector("#sync:not([hidden])")
    ok(page.inner_text("#sync") == "2 notes waiting to sync", "the top bar counts what's waiting")
    page.reload()  # the browser closed and opened again
    page.wait_for_selector("#sync:not([hidden])", timeout=15000)
    ok(page.inner_text("#sync") == "2 notes waiting to sync", "still waiting after a reload: nothing was lost")
    ok(by_title("Written offline") is None, "nothing reached the server while it was down")

    # ---- the server comes back
    hub.start()
    web.start()
    page.wait_for_selector("#sync", state="hidden", timeout=30000)
    w = notes.get(offline_id)
    ok(w["title"] == "Written offline" and w["body"] == "- buy stamps\n- call the plumber",
       "the note written offline is on the server, with the id it had")
    ok(notes.get(packing["id"])["body"] == "- passport\n- charger", "the change to the older note too")

    # ---- only the hub goes down: the web server answers 502
    page.goto(URL + f"#/notes?id={packing['id']}")
    page.wait_for_selector(".ed-body")
    page.wait_for_timeout(500)
    hub.stop()
    page.fill(".ed-body", "- passport\n- charger\n- umbrella")
    page.wait_for_selector("text=Can't reach the server: kept on this device", timeout=10000)
    ok(True, "hub down (502): the editor says the text is kept on this device")
    hub.start()
    page.wait_for_selector("text=/Saved \\d/", timeout=20000)
    ok(notes.get(packing["id"])["body"].endswith("- umbrella"), "and saves it by itself when the hub is back")

    # ---- changed elsewhere while this device was offline: a choice, not an overwrite
    hub.stop()
    web.stop()
    page.fill(".ed-body", "- passport\n- charger\n- umbrella\n- my offline line")
    page.wait_for_selector("text=Can't reach the server: kept on this device", timeout=10000)
    page.goto(URL + "#/today")
    notes.update(packing["id"], {"body": "- passport\n- changed on the phone"})
    hub.start()
    web.start()
    page.wait_for_selector("#sync.warn", timeout=30000)
    ok(page.inner_text("#sync") == "1 note needs you", "the top bar says a note needs a choice")
    ok(notes.get(packing["id"])["body"] == "- passport\n- changed on the phone", "the other change wasn't overwritten")
    page.goto(URL + "#/notes")
    page.wait_for_selector("text=needs a choice")
    page.click(f'.note-item[data-id="{packing["id"]}"]')
    page.wait_for_function("document.querySelector('.ed-title')?.value === 'Packing list'")
    page.wait_for_selector(".ed-conflict:not([hidden])", timeout=10000)
    ok(page.input_value(".ed-body").endswith("- my offline line"), "opening it shows the conflict, with this device's text")
    page.click("text=Keep mine")
    page.wait_for_selector("text=/Saved \\d/", timeout=10000)
    ok(notes.get(packing["id"])["body"].endswith("- my offline line"), "Keep mine saves it")
    ok(page.evaluate("Object.keys(JSON.parse(localStorage.getItem('notesPending.v1') || '{}')).length") == 0,
       "nothing is left waiting on the device")

    # your own text is never "someone else's": a save whose answer was lost in a restart, and another tab of the same
    # browser that sent what this one had kept. Text this editor didn't write still asks.
    page.click('button[data-mode="edit"]')
    lost = []

    def lose(route):
        if route.request.method == "PUT" and not lost:
            lost.append(route.fetch().status)
            return route.abort()  # the server saved it and went away before answering
        route.continue_()

    page.route("**/api/v1/hub/notes/*", lose)
    page.focus(".ed-body")
    page.keyboard.press("Control+End")
    page.keyboard.type(" A")
    page.wait_for_selector("text=/kept on this device/i", timeout=10000)
    ok(lost == [200] and notes.get(packing["id"])["body"].endswith(" A"), "a save reached the server but its answer was lost")
    page.keyboard.type("B")
    page.evaluate("dispatchEvent(new Event('online'))")
    page.wait_for_function("document.querySelector('.ed-conflict:not([hidden])') || /Saved \\d/.test(document.body.innerText)", timeout=60000)
    ok(page.is_hidden(".ed-conflict") and notes.get(packing["id"])["body"].endswith(" AB"), "what was typed after it is saved without asking")
    page.unroute("**/api/v1/hub/notes/*")
    two = page.context.new_page()
    two.goto(URL + "#/today")
    two.wait_for_selector("#sync", state="attached")
    web.stop()
    page.keyboard.type("C")
    page.wait_for_selector("text=/kept on this device/i", timeout=20000)
    web.start()
    two.evaluate("dispatchEvent(new Event('online'))")
    for _ in range(100):
        if notes.get(packing["id"])["body"].endswith("ABC"):
            break
        two.wait_for_timeout(100)
    ok(notes.get(packing["id"])["body"].endswith("ABC"), "the other tab sent the text kept here")
    page.keyboard.type("D")
    page.evaluate("dispatchEvent(new Event('online'))")
    page.wait_for_function("document.querySelector('.ed-conflict:not([hidden])') || /Saved \\d/.test(document.body.innerText)", timeout=60000)
    ok(page.is_hidden(".ed-conflict") and notes.get(packing["id"])["body"].endswith("ABCD"), "and this one goes on without asking")
    two.goto(URL + f"#/notes?id={packing['id']}")
    two.wait_for_selector(".ed-title")
    two.click('button[data-mode="edit"]')
    page.focus(".ed-body")
    page.keyboard.type("E")
    page.wait_for_timeout(2500)
    ok(notes.get(packing["id"])["body"].endswith("ABCDE"), "one tab moves on")
    two.focus(".ed-body")
    two.keyboard.press("Control+Home")
    two.keyboard.type("older tab ")
    two.wait_for_selector(".ed-conflict:not([hidden])", timeout=10000)
    ok(notes.get(packing["id"])["body"].endswith("ABCDE"), "a tab left behind still asks before saving over it")
    two.click("text=Use theirs")
    two.wait_for_timeout(500)
    two.close()

    # a long note: the toolbar stays in view while you work far down, in both editors, on a computer and a phone
    for i in range(40):
        notes.create({"title": f"Filler {i}", "body": "x"})
    long = notes.create({"title": "Long note", "body": "\n\n".join(f"Line {i}" for i in range(250))})
    for size in ({"width": 1280, "height": 720}, {"width": 400, "height": 800}):
        page.set_viewport_size(size)
        for mode, editor in (("edit", ".ed-body"), ("visual", '[contenteditable="true"]')):
            page.goto(URL + "#/today")
            page.goto(URL + f"#/notes?id={long['id']}")
            page.wait_for_function("document.querySelector('.ed-title')?.value === 'Long note'")
            page.click(f'button[data-mode="{mode}"]')
            page.wait_for_selector(editor, timeout=20000)
            page.click(editor)
            page.keyboard.press("Control+End")
            page.mouse.move(size["width"] / 2 if size["width"] < 900 else 900, 500)
            for _ in range(12):
                page.mouse.wheel(0, 3000)
                page.wait_for_timeout(40)
            at = page.evaluate('''() => { const b = document.querySelector('.ed-toolbar [title="Bold"]'), r = b.getBoundingClientRect();
                return { top: r.top, shown: document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === b,
                         caret: document.activeElement.matches('.ed-body, [contenteditable="true"]') }; }''')
            ok(at["shown"] and 0 <= at["top"] < 260, f"{mode}, {size['width']}px wide: Bold is in view at the end of a long note ({at})")
            page.focus(editor)
            page.keyboard.type("z")
            page.wait_for_function("document.querySelector('.ed-status').textContent === 'Editing…'", timeout=3000)
            page.wait_for_function("/^Saved \\d/.test(document.querySelector('.ed-status').textContent)", timeout=10000)
            seen = page.evaluate('''() => { const r = document.querySelector('.ed-status > *').getBoundingClientRect(), t = document.querySelector('.ed-toolbar').getBoundingClientRect();
                return { top: r.top, right: r.right, shown: !!document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)?.closest('.ed-status'), tall: t.height }; }''')
            ok(seen["shown"] and 0 <= seen["top"] < 300 and seen["right"] <= size["width"] and seen["tall"] < 130, f"{mode}, {size['width']}px wide: so is whether it's saved ({seen})")
            if size["width"] > 900 and mode == "visual":
                side = "() => [document.querySelector('.notes-side .btn.primary').getBoundingClientRect().top, document.querySelector('.note-list').scrollTop]"
                top, was = page.evaluate(side)
                ok(0 < top < 200 and was == 0, f"the note list stays put while the note scrolls ({top}, {was})")
                text = page.evaluate("document.querySelector('.ed-visual').getBoundingClientRect().top")
                page.mouse.move(150, 500)
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(300)
                ok(page.evaluate(side)[1] > 0 and page.evaluate("document.querySelector('.ed-visual').getBoundingClientRect().top") == text,
                   "and scrolls by itself, leaving the note where it was")
    page.keyboard.type(" end")
    page.click('.ed-toolbar [title="Bold"]')
    page.keyboard.type("strong")
    page.wait_for_timeout(2500)
    ok("**strong**" in notes.get(long["id"])["body"][-40:], "and it works there: " + repr(notes.get(long["id"])["body"][-30:]))
    page.set_viewport_size({"width": 1280, "height": 720})
    page.goto(URL + f"#/notes?id={packing['id']}")
    page.wait_for_function("document.querySelector('.ed-title')?.value === 'Packing list'")

    # "/" opens search, except while typing: in the Visual editor (not a text box) it is just a character
    page.click('.ed button[data-mode="visual"], button[data-mode="visual"]')
    page.wait_for_selector('[contenteditable="true"]', timeout=20000)
    page.click('[contenteditable="true"]')
    page.keyboard.press("Control+End")
    page.keyboard.type(" due 12/14")
    ok("#/notes" in page.url and "due 12/14" in page.inner_text('[contenteditable="true"]'), "/ can be typed in the Visual editor")
    page.evaluate("document.activeElement.blur()")
    page.keyboard.press("Control+/")
    ok("#/notes" in page.url, "Ctrl+/ is left to the browser")
    # quick search: the header box, over whatever page is open (search itself is stood in for: there's no index here)
    asked = []

    def answer(route):
        asked.append(route.request.url)
        hit = lambda i: {"note_id": f"hub:n_2026120{i}_aaaaaa", "section_id": f"s{i}", "title": f"Result {i}", "heading": "", "kind": "note",
                         "date": "2026-12-01", "notebook": "Work", "snippet": "the **match** here", "people": [], "summary": ""}
        route.fulfill(json={"results": [hit(1), hit(2)], "total": 2, "more": False, "facets": {}})

    page.route("**/api/v1/search?*", answer)
    before = page.url
    page.keyboard.press("/")
    ok(page.evaluate("document.activeElement.id") == "quick-q" and page.url == before, "/ goes to the quick search, the page stays")
    page.keyboard.type("match")
    page.wait_for_selector("#quick-1", timeout=5000)
    ok(len(asked) == 1 and page.inner_text("#quick-0 mark") == "match", "results as you type, one request per pause")
    page.keyboard.press("Escape")
    ok(page.is_hidden("#quick-drop"), "Escape closes it")
    page.click('[contenteditable="true"]')
    page.keyboard.press("Control+k")
    ok(page.evaluate("document.activeElement.id") == "quick-q", "Ctrl+K works while typing in a note")
    page.keyboard.press("Escape")
    ok(page.evaluate("document.activeElement.isContentEditable"), "and Escape goes back to the note")
    page.keyboard.press("Control+k")
    page.wait_for_selector("#quick-drop:not([hidden])", timeout=5000)
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash.includes('note=hub%3An_20261202_aaaaaa')", timeout=5000)
    ok("#/notes" in page.url and "due 12/14" in page.inner_text('[contenteditable="true"]'), "Enter opens the chosen result beside the page")
    page.keyboard.press("Control+k")
    page.keyboard.press("Control+Enter")
    page.wait_for_function("location.hash.startsWith('#/search?q=match')", timeout=5000)
    ok(True, "Ctrl+Enter opens the Search page with the words")
    ok(page.get_attribute("#quick-1 a", "href") == "#/search?q=match&note=hub%3An_20261202_aaaaaa&s=s2", "results are links: right-click opens a new window")
    page.wait_for_selector(".card-link", timeout=5000)
    with page.context.expect_page() as tab:
        page.click(".card-link", modifiers=["Control"])
    ok("note=hub%3An_20261201_aaaaaa" in tab.value.url and "note=" not in page.url, "Ctrl+click on the Search page opens a new tab, this one stays")
    tab.value.close()
    page.keyboard.press("Control+k")
    page.fill("#quick-q", "")
    page.wait_for_selector("#quick-list >> text=Recent searches", timeout=5000)
    page.fill("#quick-q", "foc")
    page.wait_for_selector("#quick-list >> text=Go to", timeout=5000)
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash === '#/focus'", timeout=5000)
    ok(True, "recent searches before typing, and a page opens by its name")
    page.unroute("**/api/v1/search?*")
    page.route("**/api/v1/search?*", lambda r: None)  # the search never answers: menu items must not wait for it
    page.keyboard.press("Control+k")
    page.fill("#quick-q", "models")
    page.wait_for_selector("#quick-list >> text=AI models", timeout=5000)
    ok(page.inner_text("#quick-0") .startswith("AI models"), "a menu item shows at once, by any word of its name, before the search answers")
    page.fill("#quick-q", ">set")
    page.wait_for_selector("#quick-list >> text=Display", timeout=5000)
    names = page.eval_on_selector_all("#quick-list .quick-item .quick-title", "els => els.map(e => e.textContent)")
    ok(len(names) == 8 and "Today" not in names, f"> lists only menu items: 'set' finds every Settings item ({names})")
    page.fill("#quick-q", ">dis")
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash === '#/admin?section=display'", timeout=5000)
    ok(True, "Enter opens the menu item")
    page.unroute("**/api/v1/search?*")
    page.keyboard.press("Escape")
    page.keyboard.press("Control+Shift+K")
    page.wait_for_selector("#drawer:not([hidden])", timeout=5000)
    ok(page.evaluate("document.activeElement.id") == "menu-filter", "Ctrl+Shift+K opens the menu with its filter")
    page.keyboard.type("rev")
    shown = page.eval_on_selector_all("#drawer a[data-view]:not([hidden])", "els => els.map(e => e.firstChild.textContent.trim())")
    groups = page.eval_on_selector_all("#drawer .drawer-group:not([hidden])", "els => els.map(e => e.textContent)")
    ok(shown == ["PR reviews"] and groups == ["Daily"], f"typing hides what doesn't match, and empty group names ({shown}, {groups})")
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash === '#/reviews'", timeout=5000)
    ok(page.is_hidden("#drawer"), "Enter opens it and closes the menu")
    page.keyboard.press("Control+Shift+K")
    page.keyboard.type("set")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_function("location.hash === '#/admin?section=system'", timeout=5000)
    ok(True, "arrow keys move through what's left")
    page.keyboard.press("Control+Shift+K")
    page.keyboard.type("zzz")
    ok(page.is_visible("#menu-none"), "says when nothing matches")
    page.keyboard.press("Escape")
    ok(page.input_value("#menu-filter") == "" and page.is_visible("#drawer"), "Escape clears the filter first")
    page.keyboard.press("Escape")
    ok(page.is_hidden("#drawer"), "then closes the menu")
    page.click("#menu-btn")
    ok(page.evaluate("document.activeElement.id") != "menu-filter" and page.eval_on_selector_all("#drawer a[hidden]", "e => e.length") == 0,
       "the ☰ button opens it whole, with no keyboard popping up on phones")
    page.keyboard.press("Escape")
    hub_slash = page.evaluate("""async () => { const r = await fetch('/api/v1/hub/admin/settings', {method: 'PATCH', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({display: {slash: 'off'}})}); return (await r.json()).settings?.display; }""")
    ok(hub_slash and hub_slash["slash"] == "off" and hub_slash["time"] == "12h", f"the / key can be turned off ({hub_slash})")
    page.reload()
    page.wait_for_selector("#quick", timeout=10000)
    page.wait_for_function("typeof DISPLAY === 'undefined' || DISPLAY.slash === 'off'", timeout=10000)
    page.wait_for_timeout(500)
    page.keyboard.press("/")
    ok(page.evaluate("document.activeElement.id") != "quick-q", "then / does nothing")
    page.set_viewport_size({"width": 400, "height": 800})
    ok(page.is_hidden("#quick"), "phones keep to the Search page")

    # a desktop alert for new Focus items, when the server says there are some (the browser's alerts are stood in for)
    desk = page.context.new_page()
    desk.add_init_script("""window.shown = []; localStorage.setItem('deskAlerts', 'on');
        window.Notification = class { constructor(t, o) { shown.push([t, o.body]); } static permission = 'granted'; close() {} };
        window.EventSource = class { constructor() { window.es = this; } };""")
    say = {"details": False}
    desk.route("**/hub/priorities/new?*", lambda r: r.fulfill(json={"now": time.time(), "notify": ["P1"], "details": say["details"],
               "items": [{"key": "a", "band": "P1", "first_seen": 1}, {"key": "b", "band": "P3", "first_seen": 1}]}))
    desk.route("**/hub/priorities", lambda r: r.fulfill(json={"items": [{"key": k, "band": b, "title": "Sign the contract", "note_id": ""} for k, b in (("a", "P1"), ("b", "P3"))]}))
    desk.goto(URL + "#/search")
    desk.wait_for_function("!!window.es?.onmessage", timeout=10000)
    for on, want in ((False, "P1"), (True, "P1 · Sign the contract")):
        say["details"] = on
        desk.evaluate("shown.length = 0; es.onmessage({ data: JSON.stringify({ topic: 'focus' }) })")
        desk.wait_for_function("shown.length > 0", timeout=10000)
        ok(desk.evaluate("shown") == [["New in Focus", want]], f"a desktop alert for the chosen priorities, titles {'on' if on else 'off'}")
    desk.evaluate("localStorage.setItem('deskAlerts', 'off'); shown.length = 0; es.onmessage({ data: JSON.stringify({ topic: 'focus' }) })")
    desk.wait_for_timeout(800)
    ok(desk.evaluate("shown.length") == 0, "none when they're off in this browser")
    browser.close()

print("all notes-offline checks passed")
