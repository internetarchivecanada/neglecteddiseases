"""Rebuild neglecteddiseases.gov as a static, read-only site from Wayback Machine copies.

    python -m ndg.mirror index      # capture index for the domain -> DATA/index.tsv
    python -m ndg.mirror fetch      # newest good copy (before the Jan 31, 2025 notice) of every page and file -> DATA/raw
    python -m ndg.mirror build      # rewrite links, add the archive banner -> PUBLIC, then Pagefind search

Only Wayback Machine copies are used (id_: the file as archived). Pages come from the WordPress site (Sept 2020 on).
Anything the site linked that we do not hold points to the Wayback Machine, never to the live web.
"""
import collections, hashlib, html, json, os, re, shutil, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit, unquote
import requests, surt
from bs4 import BeautifulSoup
from . import rebuilt_strip  # the shared "USAID, Rebuilt" bar; owned by the usaid-rebuilt repo, do not edit the copy here

DATA = os.environ.get("NDG_DATA", "data")
PUBLIC = os.environ.get("NDG_PUBLIC", "public")
BASE = os.environ.get("NDG_BASE", "/neglecteddiseases/")
CUTOFF = "20250131230000"          # the maintenance notice was first archived 2025-01-31 23:10 UTC
WP_FROM = "20200901000000"         # the WordPress site; earlier pages belong to the older site
UA = "WaybackMachineLabs-NeglectedDiseasesRebuild/1.0 (Internet Archive; +https://wayback-labs.sf.archive.org/neglecteddiseases/)"
RAW = "https://web.archive.org/web/{ts}id_/{url}"
WB = "https://web.archive.org/web/{ts}/{url}"
HOSTS = {"neglecteddiseases.gov", "www.neglecteddiseases.gov"}
DROP_SCRIPTS = re.compile(r"googletagmanager|google-analytics|gtag\(|dap\.digitalgov|Universal-Federated-Analytics|siteimproveanalytics|go-mpulse|BOOMR", re.I)
LEFT = re.compile(r"(https?://web\.archive\.org/web/\d+[a-z_]*/)?(https?:(?:\\?/){2}(?:www\.)?neglecteddiseases\.gov[^\s\"'()<>]*)", re.I)
ORIGIN = re.compile(r"https?:(\\?/){2}(www\.)?neglecteddiseases\.gov(\\?/)?", re.I)   # also JSON-escaped https:\/\/


JUNK = re.compile(r"(/\.well-known/|'|%27|/(app-)?ads\.txt$|/asdfghjkl)", re.I)
STUB = b"window.location.href = 'https://www.neglecteddiseases.gov'"


def valid(data, mime):
    """a real copy of the file, not a redirect stub served for a nearby capture"""
    if "html" in mime:
        return len(data) >= 1500 and STUB not in data
    return len(data) > 0


def key(u):
    try:
        return surt.surt(u)
    except Exception:
        return None


def own(u):
    h = (urlsplit(u).hostname or "").lower()
    return h in HOSTS


# ------------------------------------------------------------------ index
def index():
    os.makedirs(DATA, exist_ok=True)
    s = requests.Session(); s.headers["User-Agent"] = UA
    n = int(s.get("https://web.archive.org/cdx/search/cdx?url=neglecteddiseases.gov&matchType=domain&showNumPages=true").text)
    with open(os.path.join(DATA, "index.tsv"), "w") as out:
        for p in range(n):
            for attempt in range(6):
                r = s.get("https://web.archive.org/cdx/search/cdx", params=dict(url="neglecteddiseases.gov", matchType="domain",
                          fl="urlkey,timestamp,original,statuscode,mimetype,length", page=p), timeout=600)
                if r.ok:
                    break
                time.sleep(30)
            r.raise_for_status()
            for line in r.text.splitlines():
                out.write("\t".join(line.split(" ", 5)) + "\n")
            print("index page", p + 1, "of", n, flush=True)


def load_index():
    good = collections.defaultdict(list)          # urlkey -> [(ts, original, mime)] good copies before the cutoff
    for line in open(os.path.join(DATA, "index.tsv")):
        p = line.rstrip("\n").split("\t")
        if len(p) >= 5 and p[3] == "200" and p[1] < CUTOFF:
            good[p[0]].append((p[1], p[2], p[4].lower()))
    for v in good.values():
        v.sort()
    return good


# ------------------------------------------------------------------ fetch
def local_path(u, mime=""):
    """the file name a URL gets in the static site (without BASE)"""
    sp = urlsplit(u)
    path = unquote(sp.path) or "/"
    if sp.query:
        h = hashlib.sha1(sp.query.encode()).hexdigest()[:10]
        root, ext = os.path.splitext(path.rstrip("/") or "/index")
        if not ext or "html" in mime:
            return (path.rstrip("/") + "/q-" + h + "/index.html").lstrip("/")
        return (root + "-q" + h + ext).lstrip("/")
    if path.endswith("/"):
        return (path + "index.html").lstrip("/")
    root, ext = os.path.splitext(path)
    if not ext and ("html" in mime or not mime):
        return (path + "/index.html").lstrip("/")
    return path.lstrip("/")


def fetch():
    good = load_index()
    manifest_f = os.path.join(DATA, "manifest.json")
    manifest = json.load(open(manifest_f)) if os.path.exists(manifest_f) else {}
    # seeds: every WordPress-era page (no search terms) with a good copy
    queue = collections.deque()
    seen = set()
    for k, v in good.items():
        ts, orig, mime = v[-1]
        if "html" in mime and ts >= WP_FROM and "?" not in orig and not k.startswith("gov,neglecteddiseases,uat") and not JUNK.search(orig):
            queue.append(orig)
    # and every PDF the site ever served with a good copy (documents of all three site versions)
    for k, v in good.items():
        if any("pdf" in m for _, _, m in v) and not k.startswith("gov,neglecteddiseases,uat"):
            queue.append([x for x in v if "pdf" in x[2]][-1][1])
    queue.appendleft("https://www.neglecteddiseases.gov/")
    lock = threading.Lock()
    sess = threading.local()
    stats = collections.Counter()

    def get(u):
        k = key(u)
        if not k or k in seen:
            return []
        with lock:
            seen.add(k)
        if k in manifest:
            return discover(manifest[k], u)
        v = good.get(k)
        if not v:
            stats["not archived"] += 1
            return []
        if JUNK.search(u):
            stats["junk address, skipped"] += 1
            return []
        if not hasattr(sess, "s"):
            sess.s = requests.Session(); sess.s.headers["User-Agent"] = UA
        r = None
        if any("pdf" in m for _, _, m in v):
            v = [x for x in v if "pdf" in x[2]]
        for ts, orig, mime in reversed(v[-6:]):          # newest good copy first; older ones if it fails the check
            if "html" in mime and ts < WP_FROM:
                break
            for attempt in range(5):
                try:
                    r = sess.s.get(RAW.format(ts=ts, url=orig), timeout=(20, 180))
                except requests.RequestException:
                    time.sleep(10); continue
                if r.status_code == 429:
                    time.sleep(60); continue
                if r.status_code >= 500:
                    time.sleep(15); continue
                break
            if r is not None and r.status_code == 200 and valid(r.content, mime):
                break
            r = None
        if r is None:
            stats["no usable copy"] += 1
            return []
        lp = local_path(orig, mime)
        f = os.path.join(DATA, "raw", lp)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        open(f, "wb").write(r.content)
        rec = dict(url=orig, ts=ts, mime=mime, path=lp)
        with lock:
            manifest[k] = rec
            stats["fetched"] += 1
        return discover(rec, u)

    def discover(rec, u):
        f = os.path.join(DATA, "raw", rec["path"])
        out = []
        if "html" in rec["mime"]:
            soup = BeautifulSoup(open(f, "rb").read(), "html.parser")
            for tag in soup.find_all(True):
                for a in ("href", "src", "data-src", "poster"):
                    if tag.get(a):
                        out.append(urljoin(rec["url"], tag[a].strip()))
                for a in ("srcset", "data-srcset"):
                    for part in (tag.get(a) or "").split(","):
                        if part.strip():
                            out.append(urljoin(rec["url"], part.strip().split()[0]))
                if tag.get("style"):
                    out += [urljoin(rec["url"], m) for m in CSSURL.findall(tag["style"])]
            for st in soup.find_all("style"):
                out += [urljoin(rec["url"], m) for m in CSSURL.findall(st.get_text())]
        elif "css" in rec["mime"] or rec["path"].endswith(".css"):
            out += [urljoin(rec["url"], m) for m in CSSURL.findall(open(f, encoding="utf-8", errors="replace").read())]
        keep = []
        for x in out:
            x = x.split("#")[0]
            if own(x) and "?s=" not in x and "/wp-json/" not in x and "/feed" not in x and "/wp-admin" not in x:
                keep.append(x)
        return keep

    t0 = time.time()
    with ThreadPoolExecutor(6) as ex:
        while queue:
            batch = [queue.popleft() for _ in range(min(len(queue), 60))]
            for found in ex.map(get, batch):
                for x in found:
                    if key(x) not in seen:
                        queue.append(x)
            json.dump(manifest, open(manifest_f, "w"))
            print(time.strftime("%T"), "queue", len(queue), dict(stats), flush=True)
    print("done in %.0f min" % ((time.time() - t0) / 60), dict(stats), "held:", len(manifest))


CSSURL = re.compile(r"""url\(\s*['"]?([^'")]+?)['"]?\s*\)""")


# ------------------------------------------------------------------ build
BANNER = """<div id="ia-archive-banner" data-pagefind-ignore style="all:initial;display:block;background:#1d1f24;color:#eceef2;font:14px/1.45 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:9px 16px;position:relative;z-index:99999;border-bottom:4px solid #ba0c2f">
<span style="all:unset;display:block;max-width:1180px;margin:0 auto;font:inherit;color:inherit">
<b style="font:inherit;font-weight:700;color:#fff">Archived copy, read-only.</b> neglecteddiseases.gov was USAID's Neglected Tropical Disease Program site. It was replaced by a "maintenance" notice on Jan 31, 2025 and no longer resolves. This static copy is rebuilt from Wayback Machine captures; this page as archived {DATE} &middot;
<a style="all:unset;color:#8ab4ff;text-decoration:underline;cursor:pointer" href="{WB}">view in the Wayback Machine</a> &middot;
<a style="all:unset;color:#8ab4ff;text-decoration:underline;cursor:pointer" href="{BASE}about-this-archive/">about this archive</a> &middot;
<a style="all:unset;color:#8ab4ff;text-decoration:underline;cursor:pointer" href="{BASE}files/">files in this archive</a> &middot;
<a style="all:unset;color:#8ab4ff;text-decoration:underline;cursor:pointer" href="{BASE}search/">search</a>
</span></div>"""


def fmt(ts):
    return time.strftime("%b %-d, %Y", time.strptime(ts[:8], "%Y%m%d"))


def build():
    good = load_index()
    manifest = json.load(open(os.path.join(DATA, "manifest.json")))
    held = {k: r for k, r in manifest.items()}
    nxt = PUBLIC + ".next"
    shutil.rmtree(nxt, ignore_errors=True)
    os.makedirs(nxt)

    def rewrite(u, base_url):
        u = u.strip()
        if not u or u.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            return u
        full = urljoin(base_url, u)
        frag = ("#" + full.split("#", 1)[1]) if "#" in full else ""
        full = full.split("#")[0]
        sp = urlsplit(full)
        if sp.scheme not in ("http", "https"):
            return u
        k = key(full)
        if own(full):
            if "?s=" in full:
                return BASE + "search/"
            if k in held:
                p = held[k]["path"]
                if p.endswith("index.html"):
                    p = p[: -len("index.html")]
                return BASE + p + frag
            v = good.get(k)
            return WB.format(ts=(v[-1][0] if v else CUTOFF), url=full) + frag
        # other sites: the Wayback Machine's copy from the same time
        return WB.format(ts=CUTOFF, url=full) + frag

    # which pages go in the search index: one per document, its main content only
    titles = {}
    skip = set()
    names = {}                              # page title for the files list
    for k, rec in held.items():
        if "html" not in rec["mime"]:
            continue
        if "/embed/" in rec["path"] or rec["path"].startswith(("author/", "feed/", "wp-json/")):
            skip.add(k); continue
        head = open(os.path.join(DATA, "raw", rec["path"]), "rb").read(200000)
        m = re.search(rb'<link[^>]+rel=["\']canonical["\'][^>]*>', head)
        if m:
            c = re.search(rb'href=["\']([^"\']+)', m.group(0))
            if c and key(urljoin(rec["url"], c.group(1).decode("utf-8", "replace"))) != k:
                skip.add(k); continue
        t = re.search(rb"<title>(.*?)</title>", head, re.S)
        names[k] = html.unescape(t.group(1).decode("utf-8", "replace")).strip() if t else ""
        t = t.group(1).strip().lower() if t else b""
        if t in titles:                     # same page at an older address: keep the newest copy
            other = titles[t]
            if held[other]["ts"] >= rec["ts"]:
                skip.add(k); continue
            skip.add(other)
        titles[t] = k
    print("search index: %d pages, %d copies/duplicates left out" % (len(titles), len(skip)))

    pages = 0
    for k, rec in held.items():
        src = os.path.join(DATA, "raw", rec["path"])
        dst = os.path.join(nxt, rec["path"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if "html" in rec["mime"]:
            soup = BeautifulSoup(open(src, "rb").read(), "html.parser")
            for s in soup.find_all("script"):
                if DROP_SCRIPTS.search((s.get("src") or "") + s.get_text()):
                    s.decompose()
                elif s.string and ORIGIN.search(s.string):
                    # site settings inside scripts (e.g. ajax and logo addresses): point them here, not at the dead site
                    s.string = ORIGIN.sub(lambda m: BASE.replace("/", "\\/") if "\\" in m.group(0) else BASE, s.string)
            for l in soup.find_all("link", href=True):
                if DROP_SCRIPTS.search(l["href"]):
                    l.decompose()
            for tag in soup.find_all(True):
                for a in ("href", "src", "data-src", "poster", "action"):
                    if tag.get(a):
                        tag[a] = rewrite(tag[a], rec["url"])
                for a in ("srcset", "data-srcset"):
                    if tag.get(a):
                        parts = []
                        for part in tag[a].split(","):
                            bits = part.strip().split()
                            if bits:
                                parts.append(" ".join([rewrite(bits[0], rec["url"])] + bits[1:]))
                        tag[a] = ", ".join(parts)
                if tag.get("style"):
                    tag["style"] = CSSURL.sub(lambda m: "url(%s)" % rewrite(m.group(1), rec["url"]), tag["style"])
            for st in soup.find_all("style"):
                if st.string:
                    st.string = CSSURL.sub(lambda m: "url(%s)" % rewrite(m.group(1), rec["url"]), st.string)
            for form in soup.find_all("form"):
                if form.find("input", attrs={"name": "s"}):
                    form["action"] = BASE + "search/"
                    form["method"] = "get"
                    for i in form.find_all("input", attrs={"name": "s"}):
                        i["name"] = "q"
            main = soup.find("main") or soup.find(id="content")
            if main is not None and k not in skip:
                main["data-pagefind-body"] = ""
            foot = soup.find("footer", id="footer")
            pp = foot.find("a", string=re.compile(r"^\s*Privacy Policy\s*$")) if foot else None
            for sc in (foot.find_all("script") if foot else []):
                if "getFullYear" in sc.get_text():
                    sc.replace_with("2025")     # the footer printed the visitor's current year; show the year the site went down
            if pp is not None:          # the site's own footer line: Privacy Policy | Files in this archive | © ...
                pp.insert_after(BeautifulSoup(' | <a href="%sfiles/">Files in this archive</a>' % BASE, "html.parser"))
            if soup.body:
                soup.body.insert(0, BeautifulSoup(BANNER.format(DATE=fmt(rec["ts"]), WB=WB.format(ts=rec["ts"], url=rec["url"]), BASE=BASE), "html.parser"))
                # the shared "USAID, Rebuilt" bar goes above our banner; its style goes in <head>
                style = BeautifulSoup(rebuilt_strip.css_tag(), "html.parser")
                soup.body.insert(0, BeautifulSoup(rebuilt_strip.html("neglecteddiseases"), "html.parser"))
                (soup.head.append if soup.head else lambda t: soup.body.insert(0, t))(style)
            out = str(soup)
            # anything left (data-* attributes, inline filters, script settings): rewrite every remaining address on the site
            def fix(m):
                if m.group(1):
                    return m.group(0)                     # already a Wayback Machine address
                u = m.group(2)
                esc = "\\/" in u
                r = rewrite(html.unescape(u.replace("\\/", "/")), rec["url"])
                return r.replace("/", "\\/") if esc else r
            out = LEFT.sub(fix, out)
            open(dst, "w", encoding="utf-8").write(out)
            pages += 1
        elif "css" in rec["mime"] or rec["path"].endswith(".css"):
            css = open(src, encoding="utf-8", errors="replace").read()
            open(dst, "w", encoding="utf-8").write(CSSURL.sub(lambda m: "url(%s)" % rewrite(m.group(1), rec["url"]), css))
        else:
            shutil.copyfile(src, dst)
    for name in os.listdir(os.path.join(os.path.dirname(__file__), "..", "static")):
        d = os.path.join(nxt, name.replace(".html", ""), "index.html") if name.endswith(".html") and name != "404.html" else os.path.join(nxt, name)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        t = open(os.path.join(os.path.dirname(__file__), "..", "static", name), encoding="utf-8").read()
        t = t.replace("{BASE}", BASE).replace("{PAGES}", "{:,}".format(pages)).replace("{FILES}", "{:,}".format(len(held)))
        if name.endswith(".html"):
            t = rebuilt_strip.inject(t, "neglecteddiseases")
        open(d, "w", encoding="utf-8").write(t)
    files_page(nxt, held, names)
    subprocess.run([sys.executable, "-m", "pagefind", "--site", nxt, "--exclude-selectors", "#ia-archive-banner", "--exclude-selectors", "#ur-strip", "--force-language", "en"], check=True)
    if os.path.exists(PUBLIC):
        shutil.rmtree(PUBLIC + ".old", ignore_errors=True)
        os.rename(PUBLIC, PUBLIC + ".old")
    os.rename(nxt, PUBLIC)
    shutil.rmtree(PUBLIC + ".old", ignore_errors=True)
    print("built", pages, "pages,", len(held), "files ->", PUBLIC)


KINDS = [("pdf", "PDF documents"), ("page", "Web pages"), ("image", "Images"), ("other", "Style sheets, scripts, fonts and other files")]


def kind(rec):
    m, p = rec["mime"], rec["path"].lower()
    if "pdf" in m or p.endswith(".pdf"):
        return "pdf"
    if "html" in m:
        return "page"
    if m.startswith("image/") or p.endswith((".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico")):
        return "image"
    return "other"


def files_page(nxt, held, names):
    """files/index.html: every file in this copy, with the address it had on the live site and its Wayback Machine copy"""
    e = html.escape
    groups = {k: [] for k, _ in KINDS}
    for k, rec in held.items():
        groups[kind(rec)].append(rec)
    nav, body = [], []
    for g, label in KINDS:
        recs = sorted(groups[g], key=lambda r: r["url"].lower())
        if not recs:
            continue
        nav.append('<a href="#%s">%s (%s)</a>' % (g, label, "{:,}".format(len(recs))))
        rows = []
        for r in recs:
            here = r["path"][: -len("index.html")] if r["path"].endswith("index.html") else r["path"]
            name = names.get(key(r["url"])) if g == "page" else None
            rows.append('<tr><td><a href="%s%s">%s</a>%s</td><td class="u">%s</td><td class="d">%s</td><td><a href="%s">Wayback</a></td></tr>' % (
                BASE, e(here, True), e(here or "(home page)"), ('<div class="t">%s</div>' % e(name)) if name else "",
                e(r["url"]), fmt(r["ts"]), e(WB.format(ts=r["ts"], url=r["url"]), True)))
        body.append('<h2 id="%s">%s <span>%s</span></h2><table><thead><tr><th>In this copy</th><th>Original address on the live site</th>'
                    '<th>Archived</th><th></th></tr></thead><tbody>%s</tbody></table>' % (g, label, "{:,}".format(len(recs)), "".join(rows)))
    t = open(os.path.join(os.path.dirname(__file__), "..", "templates", "files.html"), encoding="utf-8").read()
    t = (t.replace("{BASE}", BASE).replace("{FILES}", "{:,}".format(len(held))).replace("{NAV}", " &middot; ".join(nav))
         .replace("{TABLES}", "\n".join(body)))
    os.makedirs(os.path.join(nxt, "files"), exist_ok=True)
    t = rebuilt_strip.inject(t, "neglecteddiseases")
    open(os.path.join(nxt, "files", "index.html"), "w", encoding="utf-8").write(t)


def repair():
    """drop held files that fail the check (redirect stubs, junk addresses) so fetch gets them again"""
    mf = os.path.join(DATA, "manifest.json")
    manifest = json.load(open(mf))
    bad = [k for k, r in manifest.items() if JUNK.search(r["url"]) or
           not valid(open(os.path.join(DATA, "raw", r["path"]), "rb").read(), r["mime"])]
    for k in bad:
        try:
            os.remove(os.path.join(DATA, "raw", manifest[k]["path"]))
        except OSError:
            pass
        del manifest[k]
    json.dump(manifest, open(mf, "w"))
    print("dropped", len(bad), "of", len(bad) + len(manifest))


if __name__ == "__main__":
    {"index": index, "fetch": fetch, "build": build, "repair": repair}.get((sys.argv[1:] or [""])[0], lambda: print(__doc__))()
