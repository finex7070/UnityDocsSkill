"""Fetching, parsing and indexing of the Unity documentation.

Everything network- and disk-bound lives here. Queries never touch the network
for indexed content (see unity_docs.py): they run against the local SQLite FTS5
index this module builds.

Three corpora are indexed:

  * ScriptReference  - ~32k API pages per editor line (title + one-line summary)
  * Manual           - ~3k pages, ~107k paragraph chunks per editor line
  * Package docs     - DocFX full text per page, plus an xrefmap for symbols

Stdlib only. Requires SQLite with FTS5.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

SCHEMA_VERSION = 1
UA = "unity-docs-skill/1.0 (+claude-code)"

DOCS = "https://docs.unity3d.com"
PKG_DOCS = DOCS + "/Packages"
PKG_REGISTRY = "https://packages.unity.com"

INDEX_TTL = 30 * 24 * 3600      # a built line is considered fresh this long
PAGE_TTL = 14 * 24 * 3600       # cached detail HTML
LOCK_TTL = 900                  # a build lock older than this is stale

KIND_GROUPS = {
    "Classes", "Enumerations", "Interfaces", "Attributes", "Assemblies",
    "Structs", "Delegates",
}
KIND_SHORT = {
    "Classes": "class", "Enumerations": "enum", "Interfaces": "interface",
    "Attributes": "attribute", "Assemblies": "assembly", "Structs": "struct",
    "Delegates": "delegate",
}


# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #

def cache_dir() -> str:
    base = os.environ.get("UNITY_DOCS_CACHE")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".claude", "cache", "unity-docs")
    os.makedirs(base, exist_ok=True)
    return base


def db_path() -> str:
    return os.path.join(cache_dir(), "docs.sqlite")


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #

def http_get(url: str, timeout: int = 120, tries: int = 3) -> bytes:
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept-Encoding": "gzip",
            "Accept": "*/*",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
                return raw
        except urllib.error.HTTPError as e:
            if e.code in (404, 403):
                raise
            last = e
        except Exception as e:                      # noqa: BLE001 - network is best effort
            last = e
        time.sleep(0.6 * (attempt + 1))
    raise last if last else RuntimeError("unreachable")


def http_text(url: str, **kw) -> str:
    return http_get(url, **kw).decode("utf-8", "replace")


def url_ok(url: str, timeout: int = 25) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:                               # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# version / project detection
# --------------------------------------------------------------------------- #

_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def find_project(start: str | None = None) -> str | None:
    """Walk up from `start` looking for a Unity project root."""
    cur = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.isfile(os.path.join(cur, "ProjectSettings", "ProjectVersion.txt")):
            return cur
        if os.path.isdir(os.path.join(cur, "Assets")) and \
           os.path.isdir(os.path.join(cur, "ProjectSettings")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def project_editor_version(root: str) -> str | None:
    p = os.path.join(root, "ProjectSettings", "ProjectVersion.txt")
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("m_EditorVersion:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def doc_line(version: str | None) -> str:
    """`6000.3.23f1` -> `6000.3`. Unknown input -> the unversioned (latest) docs."""
    if not version:
        return "latest"
    m = _VER_RE.match(version.strip())
    if not m:
        return "latest"
    return f"{m.group(1)}.{m.group(2)}"


def sr_base(line: str) -> str:
    return f"{DOCS}/ScriptReference" if line == "latest" \
        else f"{DOCS}/{line}/Documentation/ScriptReference"


def man_base(line: str) -> str:
    return f"{DOCS}/Manual" if line == "latest" \
        else f"{DOCS}/{line}/Documentation/Manual"


def resolve_line(line: str) -> str:
    """Fall back to the unversioned docs when a line has no published docs."""
    if line == "latest":
        return line
    return line if url_ok(sr_base(line) + "/docdata/toc.json") else "latest"


# --------------------------------------------------------------------------- #
# packages
# --------------------------------------------------------------------------- #

def project_packages(root: str) -> dict:
    """Resolved package versions from packages-lock.json, else manifest.json."""
    out: dict = {}
    lock = os.path.join(root, "Packages", "packages-lock.json")
    man = os.path.join(root, "Packages", "manifest.json")
    try:
        if os.path.isfile(lock):
            with open(lock, encoding="utf-8", errors="replace") as f:
                for name, entry in (json.load(f).get("dependencies") or {}).items():
                    v = entry.get("version") if isinstance(entry, dict) else None
                    if v and not str(v).startswith(("file:", "http")):
                        out[name] = str(v)
        elif os.path.isfile(man):
            with open(man, encoding="utf-8", errors="replace") as f:
                for name, v in (json.load(f).get("dependencies") or {}).items():
                    out[name] = str(v)
    except (OSError, ValueError):
        pass
    return out


def pkg_doc_version(version: str) -> str:
    """`17.0.4` -> `17.0` - package docs are published per minor."""
    m = re.match(r"^(\d+)\.(\d+)", version.strip())
    return f"{m.group(1)}.{m.group(2)}" if m else version.strip()


def pkg_base(pkg: str, pver: str) -> str:
    return f"{PKG_DOCS}/{pkg}@{pver}"


# --------------------------------------------------------------------------- #
# docdata (index.js) parsing
# --------------------------------------------------------------------------- #

_ASSIGN_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:var[ \t]+)?(pages|info|searchIndex|common)[ \t]*=\s*")


def loads_lenient(text: str):
    """Unity ships raw control characters inside JSON strings - accept them."""
    return json.JSONDecoder(strict=False).decode(text)


def parse_docdata(text: str, want=("pages", "info")) -> dict:
    """Extract the JSON literals out of a Unity `docdata/index.js`.

    Both published shapes are handled: `var pages =\\n[...]` (ScriptReference)
    and `pages=[...]` on one line (Manual). `strict=False` because some pages
    carry literal control characters inside their summary strings.
    """
    out: dict = {}
    dec = json.JSONDecoder(strict=False)
    for m in _ASSIGN_RE.finditer(text):
        name = m.group(1)
        if name not in want or name in out:
            continue
        try:
            out[name], _ = dec.raw_decode(text, m.end())
        except ValueError:
            continue
        if len(out) == len(want):
            break
    return out


_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+")


def split_words(s: str) -> str:
    """`NavMeshAgent.SetDestination` -> `Nav Mesh Agent Set Destination`.

    Lets a natural-language query ("set destination") reach a CamelCase symbol.
    """
    return " ".join(_WORD_RE.findall(s))


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS api(
  id INTEGER PRIMARY KEY,
  line TEXT NOT NULL, slug TEXT NOT NULL, title TEXT NOT NULL,
  type_name TEXT, member TEXT, ns TEXT, kind TEXT, mkind TEXT,
  words TEXT, summary TEXT,
  UNIQUE(line, slug)
);
CREATE INDEX IF NOT EXISTS api_type ON api(line, type_name);
CREATE INDEX IF NOT EXISTS api_title ON api(line, title);
CREATE VIRTUAL TABLE IF NOT EXISTS api_fts USING fts5(
  title, words, summary, content='api', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2");

CREATE TABLE IF NOT EXISTS man_page(
  id INTEGER PRIMARY KEY, line TEXT NOT NULL, slug TEXT NOT NULL,
  title TEXT, UNIQUE(line, slug));
CREATE TABLE IF NOT EXISTS man_chunk(
  id INTEGER PRIMARY KEY, line TEXT NOT NULL, page_id INTEGER NOT NULL,
  ord INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS man_chunk_page ON man_chunk(page_id);
CREATE VIRTUAL TABLE IF NOT EXISTS man_fts USING fts5(
  text, content='man_chunk', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2");

CREATE TABLE IF NOT EXISTS pkg_page(
  id INTEGER PRIMARY KEY, pkg TEXT NOT NULL, pver TEXT NOT NULL,
  href TEXT NOT NULL, title TEXT, body TEXT, UNIQUE(pkg, pver, href));
CREATE VIRTUAL TABLE IF NOT EXISTS pkg_fts USING fts5(
  title, body, content='pkg_page', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2");

CREATE TABLE IF NOT EXISTS pkg_xref(
  pkg TEXT NOT NULL, pver TEXT NOT NULL, uid TEXT, name TEXT,
  full_name TEXT, href TEXT);
CREATE INDEX IF NOT EXISTS pkg_xref_name ON pkg_xref(pkg, pver, name);

CREATE TABLE IF NOT EXISTS page_cache(
  url TEXT PRIMARY KEY, fetched INTEGER, html TEXT);
"""


def connect(read_only: bool = False) -> sqlite3.Connection:
    path = db_path()
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    if not read_only:
        conn.executescript(DDL)
        cur = conn.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
        if cur is None:
            conn.execute("INSERT INTO meta(k,v) VALUES('schema',?)", (str(SCHEMA_VERSION),))
            conn.commit()
        elif int(cur["v"]) != SCHEMA_VERSION:
            conn.close()
            os.replace(path, path + ".old")
            return connect()
    return conn


def meta_get(conn, k: str):
    r = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def meta_set(conn, k: str, v: str) -> None:
    conn.execute(
        "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (k, v))


def stamp(conn, key: str) -> None:
    meta_set(conn, key, str(int(time.time())))


def is_fresh(conn, key: str, ttl: int = INDEX_TTL) -> bool:
    v = meta_get(conn, key)
    try:
        return v is not None and (time.time() - int(v)) < ttl
    except ValueError:
        return False


# --------------------------------------------------------------------------- #
# ScriptReference index
# --------------------------------------------------------------------------- #

def _toc_types(toc: dict) -> dict:
    """slug -> (namespace, kind) for every type in the ScriptReference TOC."""
    types: dict = {}

    def walk(node, ns, kind):
        for child in node.get("children") or []:
            title = child.get("title") or ""
            link = child.get("link") or "null"
            if child.get("children"):
                if title in KIND_GROUPS:
                    walk(child, ns, KIND_SHORT.get(title, title.lower()))
                else:
                    walk(child, title or ns, kind)
            elif link and link != "null":
                types[link] = (ns, kind)

    walk(toc, "", "")
    return types


def _type_slug(slug: str, types: dict) -> str:
    """Strip the member off a page slug to get the owning type's slug."""
    head = slug
    tail = head.rsplit(".", 1)[-1]
    if "-" in tail:
        head = head[: len(head) - len(tail)] + tail.rsplit("-", 1)[0]
    while head not in types and "." in head:
        head = head.rsplit(".", 1)[0]
    return head


def _member_kind(slug: str, member: str) -> str:
    if not member:
        return "type"
    tail = slug.rsplit(".", 1)[-1]
    if tail.endswith("-ctor"):
        return "ctor"
    if "operator" in tail:
        return "operator"
    return "prop" if "-" in tail else "method"


def build_api(conn: sqlite3.Connection, line: str) -> int:
    base = sr_base(line)
    toc = loads_lenient(http_text(base + "/docdata/toc.json", timeout=90))
    types = _toc_types(toc)

    data = parse_docdata(http_text(base + "/docdata/index.js", timeout=180))
    pages = data.get("pages") or []
    info = data.get("info") or []

    summaries: dict = {}
    for entry in info:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        text, idx = entry[0], entry[1]
        if isinstance(idx, int) and idx not in summaries:
            summaries[idx] = (text or "").strip()

    type_title = {slug: None for slug in types}
    for entry in pages:
        if isinstance(entry, list) and len(entry) >= 2:
            slug, title = entry[0], entry[1]
            if slug in type_title and type_title[slug] is None:
                type_title[slug] = title

    rows = []
    for i, entry in enumerate(pages):
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        slug, title = entry[0], entry[1]
        tslug = _type_slug(slug, types)
        ns, kind = types.get(tslug, ("", ""))
        tname = type_title.get(tslug) or (title.split(".")[0] if title else "")
        member = ""
        if title and tname and title != tname:
            member = title[len(tname) + 1:] if title.startswith(tname + ".") else title
        rows.append((
            line, slug, title, tname, member, ns, kind, _member_kind(slug, member),
            split_words(title), summaries.get(i, ""),
        ))

    with conn:
        conn.execute("DELETE FROM api WHERE line=?", (line,))
        conn.executemany(
            "INSERT OR REPLACE INTO api(line,slug,title,type_name,member,ns,kind,mkind,"
            "words,summary) VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute("INSERT INTO api_fts(api_fts) VALUES('rebuild')")
        stamp(conn, f"api:{line}")
    return len(rows)


# --------------------------------------------------------------------------- #
# Manual index
# --------------------------------------------------------------------------- #

def build_manual(conn: sqlite3.Connection, line: str) -> int:
    base = man_base(line)
    data = parse_docdata(http_text(base + "/docdata/index.js", timeout=240))
    pages = data.get("pages") or []
    info = data.get("info") or []

    with conn:
        conn.execute("DELETE FROM man_chunk WHERE line=?", (line,))
        conn.execute("DELETE FROM man_page WHERE line=?", (line,))
        page_ids = []
        for entry in pages:
            if isinstance(entry, list) and len(entry) >= 2:
                slug, title = entry[0], entry[1]
            else:
                slug, title = str(entry), ""
            cur = conn.execute(
                "INSERT INTO man_page(line,slug,title) VALUES(?,?,?)", (line, slug, title))
            page_ids.append(cur.lastrowid)

        seen: dict = {}
        chunks = []
        for entry in info:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            text, idx = entry[0], entry[1]
            if not isinstance(idx, int) or idx >= len(page_ids):
                continue
            text = (text or "").strip()
            if len(text) < 3:
                continue
            ordinal = seen.get(idx, 0)
            seen[idx] = ordinal + 1
            chunks.append((line, page_ids[idx], ordinal, text))
        conn.executemany(
            "INSERT INTO man_chunk(line,page_id,ord,text) VALUES(?,?,?,?)", chunks)
        conn.execute("INSERT INTO man_fts(man_fts) VALUES('rebuild')")
        stamp(conn, f"man:{line}")
    return len(chunks)


# --------------------------------------------------------------------------- #
# Package docs
# --------------------------------------------------------------------------- #

def _parse_xrefmap(yml: str, pkg: str, pver: str) -> list:
    """Cheap line scanner for DocFX xrefmap.yml (uid/name/fullName/href)."""
    out, cur = [], None

    def flush(entry):
        if entry and entry.get("uid"):
            out.append((pkg, pver, entry.get("uid"), entry.get("name"),
                        entry.get("fullName"), entry.get("href")))

    for raw in yml.splitlines():
        if raw.startswith("- uid: "):
            flush(cur)
            cur = {"uid": raw[7:].strip()}
        elif cur is not None and raw.startswith("  ") and ": " in raw:
            k, v = raw.strip().split(": ", 1)
            if k in ("name", "fullName", "href"):
                cur[k] = v.strip()
    flush(cur)
    return out


def build_package(conn: sqlite3.Connection, pkg: str, pver: str) -> int:
    base = pkg_base(pkg, pver)
    idx = loads_lenient(http_text(base + "/index.json", timeout=120))

    rows = []
    for href, entry in idx.items():
        if not isinstance(entry, dict):
            continue
        title = (entry.get("title") or "").split(" | ")[0].strip()
        rows.append((pkg, pver, entry.get("href") or href, title,
                     (entry.get("keywords") or "").strip()))

    xrows = []
    try:
        xrows = _parse_xrefmap(http_text(base + "/xrefmap.yml", timeout=180), pkg, pver)
    except Exception:                               # noqa: BLE001 - xrefmap is optional
        pass

    with conn:
        conn.execute("DELETE FROM pkg_page WHERE pkg=? AND pver=?", (pkg, pver))
        conn.executemany(
            "INSERT OR REPLACE INTO pkg_page(pkg,pver,href,title,body) VALUES(?,?,?,?,?)",
            rows)
        conn.execute("INSERT INTO pkg_fts(pkg_fts) VALUES('rebuild')")
        conn.execute("DELETE FROM pkg_xref WHERE pkg=? AND pver=?", (pkg, pver))
        if xrows:
            conn.executemany(
                "INSERT INTO pkg_xref(pkg,pver,uid,name,full_name,href) "
                "VALUES(?,?,?,?,?,?)", xrows)
        stamp(conn, f"pkg:{pkg}@{pver}")
    return len(rows)


def pkg_version_from_manual(pkg: str, line: str):
    """The editor Manual has a landing page per package that names its doc version.

    `Manual/com.unity.render-pipelines.universal.html` on the 6000.3 line links to
    `/Packages/com.unity.render-pipelines.universal@17.3/...` - that is the version
    shipped with that editor, which the registry does not know for built-in packages.
    """
    try:
        html = http_text(f"{man_base(line)}/{pkg}.html", timeout=40)
    except Exception:                               # noqa: BLE001
        return None
    m = re.search(re.escape(pkg) + r"@(\d+\.\d+)", html)
    return m.group(1) if m else None


def pkg_version_from_registry(pkg: str):
    try:
        data = json.loads(http_text(f"{PKG_REGISTRY}/{pkg}", timeout=40))
    except Exception:                               # noqa: BLE001
        return None
    latest = (data.get("dist-tags") or {}).get("latest")
    if latest:
        return pkg_doc_version(latest)
    versions = [v for v in (data.get("versions") or {}) if re.match(r"^\d+\.\d+\.\d+$", v)]
    if not versions:
        return None
    versions.sort(key=lambda v: [int(x) for x in v.split(".")])
    return pkg_doc_version(versions[-1])


def resolve_pkg_doc_version(pkg: str, version=None, line: str = "latest"):
    """Pick a package docs version that actually exists, best source first."""
    for cand in (pkg_doc_version(version) if version else None,
                 pkg_version_from_manual(pkg, line),
                 pkg_version_from_registry(pkg)):
        if cand and url_ok(pkg_base(pkg, cand) + "/index.json"):
            return cand
    return None


# --------------------------------------------------------------------------- #
# detail page cache
# --------------------------------------------------------------------------- #

def is_new_doc_page(html) -> bool:
    """A page in the docs.unity.com layout the old ScriptReference URLs redirect to."""
    return bool(html) and ('data-page-description="true"' in html
                           or 'data-code-block="true"' in html)


def slim_page(html):
    """Keep only the article of a docs.unity.com page.

    The raw page is ~1 MB, almost all of it the sidebar tree and the Next.js
    payload; the article is a few dozen KB. The canonical link is kept so the
    query side can still print the page's real URL. Idempotent; pages in the
    classic layout are returned unchanged.
    """
    if not is_new_doc_page(html):
        return html
    start = html.find("<h1")
    if start < 0:
        return html
    end = html.find("<footer", start)
    body = html[start:end] if end > 0 else html[start:]
    body = re.sub(r"(?is)<(script|style|svg)\b.*?</\1>", "", body)
    body = re.sub(r'\s(?:data-sentry-[\w-]+|style|aria-[\w-]+|tabindex)="[^"]*"', "", body)
    canon = re.search(r'<link\b[^>]*rel="canonical"[^>]*>', html[:start])
    return (canon.group(0) if canon else "") + body


def fetch_page(conn: sqlite3.Connection, url: str, ttl: int = PAGE_TTL):
    row = conn.execute("SELECT fetched, html FROM page_cache WHERE url=?", (url,)).fetchone()
    if row and (time.time() - row["fetched"]) < ttl:
        return slim_page(row["html"])               # rows cached before slimming existed
    try:
        html = slim_page(http_text(url, timeout=60))
    except Exception:                               # noqa: BLE001
        return slim_page(row["html"]) if row else None
    try:
        with conn:
            conn.execute(
                "INSERT INTO page_cache(url,fetched,html) VALUES(?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET fetched=excluded.fetched, "
                "html=excluded.html", (url, int(time.time()), html))
    except sqlite3.Error:
        pass                                        # a read-only cache is still useful
    return html


# --------------------------------------------------------------------------- #
# build orchestration + locking
# --------------------------------------------------------------------------- #

def lock_path(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._@-]", "_", name)
    return os.path.join(cache_dir(), f"build-{safe}.lock")


def take_lock(name: str) -> bool:
    p = lock_path(name)
    try:
        if os.path.exists(p) and (time.time() - os.path.getmtime(p)) < LOCK_TTL:
            return False
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {int(time.time())}\n")
        return True
    except OSError:
        return False


def release_lock(name: str) -> None:
    try:
        os.remove(lock_path(name))
    except OSError:
        pass


def build_locked(name: str) -> bool:
    p = lock_path(name)
    return os.path.exists(p) and (time.time() - os.path.getmtime(p)) < LOCK_TTL


def spawn_build(target: str) -> None:
    """Start `indexer.py build <target>` detached, so a query can answer now."""
    if build_locked(target):
        return
    cmd = [sys.executable, os.path.abspath(__file__), "build", target]
    kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x08000000   # DETACHED_PROCESS | NO_WINDOW
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kw)                     # noqa: S603
    except Exception:                                   # noqa: BLE001
        pass


def build_target(target: str, force: bool = False) -> list:
    """`target` is an editor doc line (`6000.3`, `latest`) or `pkg:name@ver`."""
    done = []
    if not take_lock(target):
        return ["locked"]
    conn = connect()
    try:
        if target.startswith("pkg:"):
            pkg, _, pver = target[4:].partition("@")
            pver = pver or "latest"
            if force or not is_fresh(conn, f"pkg:{pkg}@{pver}"):
                done.append(f"pkg {pkg}@{pver}: {build_package(conn, pkg, pver)} pages")
        else:
            line = target
            if force or not is_fresh(conn, f"api:{line}"):
                done.append(f"api {line}: {build_api(conn, line)} pages")
            if force or not is_fresh(conn, f"man:{line}"):
                done.append(f"manual {line}: {build_manual(conn, line)} chunks")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
        release_lock(target)
    return done or ["fresh"]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _status() -> None:
    conn = connect()
    print(f"cache: {cache_dir()}")
    try:
        print(f"db:    {os.path.getsize(db_path()) / 1e6:.1f} MB")
    except OSError:
        pass
    for row in conn.execute(
            "SELECT k, v FROM meta WHERE k LIKE 'api:%' OR k LIKE 'man:%' "
            "OR k LIKE 'pkg:%' ORDER BY k"):
        age = (time.time() - int(row["v"])) / 3600
        print(f"  {row['k']:<46} built {age:.1f} h ago")
    for tbl, label in (("api", "api rows"), ("man_chunk", "manual chunks"),
                       ("pkg_page", "package pages"), ("page_cache", "cached pages")):
        n = conn.execute(f"SELECT COUNT(*) c FROM {tbl}").fetchone()["c"]
        print(f"  {label:<46} {n}")
    conn.close()


def main(argv: list) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print("usage: indexer.py build <line|pkg:name@ver> [--force]\n"
              "       indexer.py status\n"
              "       indexer.py detect [path]")
        return 0
    cmd = argv[1]
    if cmd == "status":
        _status()
        return 0
    if cmd == "detect":
        root = find_project(argv[2] if len(argv) > 2 else None)
        ver = project_editor_version(root) if root else None
        print(json.dumps({
            "project": root, "editor_version": ver, "line": doc_line(ver),
            "packages": project_packages(root) if root else {},
        }, indent=2))
        return 0
    if cmd == "build":
        if len(argv) < 3:
            print("build needs a target", file=sys.stderr)
            return 2
        for msg in build_target(argv[2], force="--force" in argv):
            print(msg)
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
