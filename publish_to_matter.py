#!/usr/bin/env python3
"""Publish a morning brief to an unlisted GitHub Pages URL and save it to Matter's queue.

Usage:
  publish_to_matter.py [YYYY-MM-DD]      # default: today (America/Los_Angeles)
  publish_to_matter.py --all            # backfill every brief, oldest first
  publish_to_matter.py --render-only D  # render + push only
Needs env MATTER_API_TOKEN (never printed). Exit 0 on success.
"""
import datetime, fcntl, html, json, os, re, secrets, shutil, subprocess, sys, time, urllib.request, urllib.error
from zoneinfo import ZoneInfo

SRC = "/workspace/morning-briefs-repo"
PAGES = "/workspace/morning-brief-pages"
REPO = "GeneticAlgorithms/morning-brief-pages"
BASE = "https://geneticalgorithms.github.io/morning-brief-pages"
MAP = os.path.join(PAGES, "mapping.json")
API = "https://api.getmatter.com/public/v1"
LOCK = "/tmp/publish_to_matter.lock"

def log(*a):
    print(*a, flush=True)

def sh(cmd, cwd=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"cmd failed: {cmd}\n{r.stdout}\n{r.stderr}")
    return r

def title_for(d):
    dt = datetime.date.fromisoformat(d)
    return f"Morning Brief — {dt.strftime('%A')}, {dt.strftime('%b')} {dt.day}, {dt.year}"

def find_brief(d):
    y, m, _ = d.split("-")
    for ext in ("txt", "md"):
        p = os.path.join(SRC, "briefs", y, m, f"{d}.{ext}")
        if os.path.exists(p):
            return p
    p = os.path.join("/workspace/brief", f"{d}.txt")
    return p if os.path.exists(p) else None

def all_dates():
    out = set()
    for root, _, files in os.walk(os.path.join(SRC, "briefs")):
        for f in files:
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.(txt|md)", f)
            if m:
                out.add(m.group(1))
    return sorted(out)

# ---------- rendering ----------
URL_RE = re.compile(r"(https?://[^\s<>\)\]]+)")
MDLINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

def inline(s):
    s = html.escape(s, quote=False)
    links = []
    def keep(h):
        links.append(h); return f"\x00{len(links)-1}\x00"
    s = MDLINK_RE.sub(lambda m: keep(f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>'), s)
    def bare(m):
        u = m.group(1); tail = ""
        while u and u[-1] in ".,;:!?":
            tail = u[-1] + tail; u = u[:-1]
        return keep(f'<a href="{u}">{u}</a>') + tail
    s = URL_RE.sub(bare, s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], s)
    return s

SEP_RE = re.compile(r"^\s*[=\-_*]{3,}\s*$")
BULLET_RE = re.compile(r"^(\s*)([-*•]|\d+[.)])\s+(.*)$")

def is_heading(line):
    t = line.strip()
    if not t or len(t) > 60 or BULLET_RE.match(line):
        return False
    letters = [c for c in t if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters) and "http" not in t

def render_body(text):
    lines = text.replace("\r", "").split("\n")
    out = []
    stack = []  # list of [indent, tag]
    para = []
    def close_para():
        if para:
            out.append("<p>" + "<br>\n".join(inline(p) for p in para) + "</p>")
            para.clear()
    def close_lists(to=-1):
        while stack and stack[-1][0] > to:
            out.append(f"</li></{stack.pop()[1]}>")
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            close_para(); continue
        if SEP_RE.match(line):
            close_para(); continue
        m = re.match(r"^\s*(#{1,6})\s+(.*)$", line)
        if m:
            close_para(); close_lists()
            lvl = min(len(m.group(1)) + 1, 4)
            out.append(f"<h{lvl}>{inline(m.group(2).strip('* '))}</h{lvl}>"); continue
        if is_heading(line) and not line.startswith(" "):
            close_para(); close_lists()
            out.append(f"<h2>{inline(line.strip())}</h2>"); continue
        b = BULLET_RE.match(line)
        if b:
            close_para()
            ind = len(b.group(1).expandtabs(4))
            tag = "ol" if b.group(2)[0].isdigit() else "ul"
            if stack and ind > stack[-1][0]:
                stack.append([ind, tag]); out.append(f"<{tag}>")
            else:
                close_lists(ind)
                if stack and stack[-1][0] == ind or (stack and ind >= stack[-1][0]):
                    out.append("</li>")
                else:
                    stack.append([ind, tag]); out.append(f"<{tag}>")
            out.append(f"<li>{inline(b.group(3))}")
            continue
        if stack:
            # continuation line inside a list item, or an indented source line
            ind = len(line) - len(line.lstrip())
            if ind == 0:
                close_lists(); para.append(line.strip())
            else:
                out.append("<br>" + inline(line.strip()))
            continue
        para.append(line.strip())
    close_para(); close_lists()
    return "\n".join(out)

CSS = """body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;max-width:760px;margin:0 auto;padding:24px 18px 60px;line-height:1.55;color:#1d1d1f;background:#fff}
h1{font-size:1.7em;margin:.2em 0 .6em}h2{font-size:1.25em;margin:1.6em 0 .5em;border-bottom:1px solid #e5e5ea;padding-bottom:.2em}
h3{font-size:1.1em}li{margin:.25em 0}ul ul,ol ul{margin-top:.3em}a{color:#0a66c2;word-break:break-all}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}a{color:#6cb4ff}h2{border-color:#333}}"""

def render_html(d, text):
    t = title_for(d)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(t)}</title>
<style>{CSS}</style></head>
<body><article>
<h1>{html.escape(t)}</h1>
{render_body(text)}
</article></body></html>
"""

# ---------- git / pages ----------
def ensure_pages_repo():
    if not os.path.isdir(os.path.join(PAGES, ".git")):
        os.makedirs(PAGES, exist_ok=True)
        sh(f"git clone -q https://github.com/{REPO}.git {PAGES}")
    sh("git pull -q --rebase origin main", cwd=PAGES, check=False)
    os.makedirs(os.path.join(PAGES, "docs"), exist_ok=True)
    rt = os.path.join(PAGES, "docs", "robots.txt")
    if not os.path.exists(rt):
        open(rt, "w").write("User-agent: *\nDisallow: /\n")
    nj = os.path.join(PAGES, "docs", ".nojekyll")
    if not os.path.exists(nj):
        open(nj, "w").write("")

def load_map():
    return json.load(open(MAP)) if os.path.exists(MAP) else {}

def save_map(m):
    json.dump(dict(sorted(m.items())), open(MAP, "w"), indent=2)

def publish(d, mp):
    src = find_brief(d)
    if not src:
        raise RuntimeError(f"no brief file for {d}")
    text = open(src, encoding="utf-8").read()
    ent = mp.get(d)
    if not ent:
        ent = {"slug": secrets.token_urlsafe(18).replace("-", "x").replace("_", "y")}
        mp[d] = ent
    path = f"b/{ent['slug']}/"
    ent["url"] = f"{BASE}/{path}"
    ent["source"] = os.path.relpath(src, SRC) if src.startswith(SRC) else src
    ent["title"] = title_for(d)
    full = os.path.join(PAGES, "docs", path)
    os.makedirs(full, exist_ok=True)
    new = render_html(d, text)
    idx = os.path.join(full, "index.html")
    changed = not os.path.exists(idx) or open(idx, encoding="utf-8").read() != new
    if changed:
        open(idx, "w", encoding="utf-8").write(new)
    save_map(mp)
    sh("git add -A", cwd=PAGES)
    if sh("git status --porcelain", cwd=PAGES).stdout.strip():
        sh(f'git -c user.name="Morning Brief" -c user.email="morningbrief-alex@mail.grokbot.com" commit -q -m "Publish brief {d}"', cwd=PAGES)
        for i in range(3):
            r = sh("git push -q origin main", cwd=PAGES, check=False)
            if r.returncode == 0:
                break
            sh("git pull -q --rebase origin main", cwd=PAGES, check=False)
        else:
            raise RuntimeError("git push failed: " + r.stderr)
    return ent["url"]

def http_get(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "morning-brief-publisher"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""

def wait_for_200(url, title, timeout=900):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st, body = http_get(url + ("&" if "?" in url else "?") + f"v={int(time.time())}")
        if st == 200 and f"<title>{html.escape(title)}</title>" in body:
            return True
        time.sleep(10)
    return False

# ---------- Matter ----------
_last_post = [0.0]
def matter(method, path, body=None):
    tok = os.environ.get("MATTER_API_TOKEN")
    if not tok:
        raise RuntimeError("MATTER_API_TOKEN not set")
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(6):
        req = urllib.request.Request(API + path, data=data, method=method,
              headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429:
                wait = int(e.headers.get("Retry-After") or 30)
                log(f"  rate limited, waiting {wait}s"); time.sleep(wait); continue
            return e.code, {"error": txt}
    return 429, {"error": "rate limited"}

def matter_items():
    items, cur = [], None
    while True:
        q = "/items?limit=100" + (f"&cursor={cur}" if cur else "")
        st, d = matter("GET", q)
        if st != 200:
            raise RuntimeError(f"list items failed {st} {d}")
        items += d.get("results", [])
        if not d.get("has_more"):
            return items
        cur = d.get("next_cursor")

def tnorm(t):
    return re.sub(r"\s+", " ", (t or "").replace("\u2014", "-").replace("\u2013", "-")).strip()

def norm(u):
    return (u or "").split("?")[0].rstrip("/")

def save_to_matter(d, url, existing):
    want = title_for(d)
    hit = [i for i in existing if norm(i.get("url")) == norm(url) or tnorm(i.get("title")) == tnorm(want)]
    if hit:
        log(f"  already in Matter: {hit[0].get('id')} status={hit[0].get('status')}")
        return hit[0], "skipped"
    gap = time.time() - _last_post[0]
    if gap < 6.5:
        time.sleep(6.5 - gap)
    _last_post[0] = time.time()
    st, it = matter("POST", "/items", {"url": url, "status": "queue"})
    if st not in (200, 201):
        raise RuntimeError(f"save failed {st} {it}")
    iid = it.get("id")
    for _ in range(30):
        if it.get("processing_status") != "processing" and it.get("title"):
            break
        time.sleep(5)
        s2, it2 = matter("GET", f"/items/{iid}")
        if s2 == 200:
            it = it2
            iid = it.get("id", iid)
    existing.append(it)
    return it, "saved"

def do_date(d, mp, existing, render_only=False):
    url = publish(d, mp)
    log(f"{d}: {url}")
    if not wait_for_200(url, title_for(d)):
        raise RuntimeError(f"page not served (200) within timeout: {url}")
    log("  page served: 200")
    if render_only:
        return True
    it, how = save_to_matter(d, url, existing)
    ok_title = tnorm(it.get("title")) == tnorm(title_for(d))
    log(f"  matter: {how} id={it.get('id')} status={it.get('status')} processing={it.get('processing_status')} title={it.get('title')!r} title_ok={ok_title}")
    return it.get("status") in ("queue", "archive", "inbox", None) and how

def main():
    args = sys.argv[1:]
    lockf = open(LOCK, "w"); fcntl.flock(lockf, fcntl.LOCK_EX)
    render_only = "--render-only" in args
    args = [a for a in args if a != "--render-only"]
    sh("git pull -q", cwd=SRC, check=False)
    ensure_pages_repo()
    mp = load_map()
    existing = [] if render_only else matter_items()
    if args and args[0] == "--all":
        dates = all_dates()
    else:
        dates = [args[0] if args else datetime.datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()]
    fails = []
    for d in dates:
        try:
            do_date(d, mp, existing, render_only)
        except Exception as e:
            log(f"{d}: FAILED {e}"); fails.append(d)
    if not render_only:
        final = matter_items()
        briefs = [i for i in final if tnorm(i.get("title")).startswith("Morning Brief - ")]
        q = [i for i in briefs if i.get("status") == "queue"]
        log(f"Matter library: {len(final)} items; Morning Brief items: {len(briefs)} ({len(q)} in queue)")
    if fails:
        log("FAILED dates: " + ", ".join(fails)); sys.exit(1)

if __name__ == "__main__":
    main()
