"""Query side of the unity-docs skill: search and read the Unity documentation.

Never rebuilds an index inline - a missing index is built by a detached
`indexer.py build` while the current call answers with whatever it can reach
(`api`, `members` and `exists` work straight off the docs site, so call #1 is
already useful).

Commands
    search  <query>            ranked hits across ScriptReference + Manual + packages
    api     <Symbol>           declarations, parameters, returns, obsolete state
    members <Type>             every member of a type, grouped, with summaries
    manual  <query>            paragraph-level hits in the Manual
    pkg     <package> [query]  package documentation (URP, Input System, ...)
    exists  <Symbol>           in which editor versions the symbol exists
    status                     index / cache diagnostics

Stdlib only.
"""
from __future__ import annotations

import html as htmllib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import indexer as ix                                          # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                              # noqa: BLE001
    pass

MAX_HITS = 6
DESC_CAP = 700
MEMBER_CAP = 90

EXIT_OK, EXIT_NOTFOUND, EXIT_INDEXING = 0, 3, 4


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def trunc(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 3].rstrip() + "..."


def one_line(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


_TAG_RE = re.compile(r"<[^>]+>")


def text_of(frag: str) -> str:
    """HTML fragment -> readable plain text, keeping paragraph breaks."""
    if not frag:
        return ""
    frag = frag.replace("\r\n", "\n").replace("\r", "\n")
    frag = re.sub(r"(?is)<(script|style).*?</\1>", " ", frag)
    frag = re.sub(r"(?i)<br\s*/?>", "\n", frag)
    frag = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", frag)
    frag = re.sub(r"(?i)<li[^>]*>", "- ", frag)
    frag = re.sub(r"<[^>]*$", "", frag)          # segment cut mid-tag
    frag = _TAG_RE.sub("", frag)
    frag = htmllib.unescape(frag)
    frag = re.sub(r"[ \t]+", " ", frag)
    frag = re.sub(r" *\n[ \n]*", "\n", frag)
    return frag.strip()


def tokens(q: str) -> list:
    return re.findall(r"[A-Za-z0-9_]+", q or "")


def looks_symbolic(q: str) -> bool:
    q = (q or "").strip()
    if not q or " " in q:
        return False
    return "." in q or any(c.isupper() for c in q)


# Pure grammar words only. `get`, `set`, `use`, `new`, `on`, `off`, `all`, `not`
# stay in: they carry meaning in Unity symbol names.
STOP = {
    "a", "about", "also", "am", "an", "and", "any", "are", "as", "at", "be", "been",
    "both", "but", "by", "can", "did", "do", "does", "for", "from", "had", "has",
    "have", "how", "i", "if", "in", "into", "is", "it", "its", "just", "me", "more",
    "most", "my", "of", "or", "our", "per", "so", "some", "than", "that", "the",
    "their", "then", "there", "these", "they", "this", "those", "to", "too", "upon",
    "very", "via", "was", "we", "were", "what", "when", "where", "which", "while",
    "why", "will", "with", "you", "your",
}


def content_tokens(q: str) -> list:
    """Query tokens worth matching on - stop words dropped unless nothing is left."""
    toks = [t for t in tokens(q) if len(t) > 1 or t.isdigit()]
    kept = [t for t in toks if t.lower() not in STOP]
    return kept or toks


def fts_match(q: str, mode: str = "and") -> str:
    """Build an FTS5 MATCH expression from free text."""
    toks = content_tokens(q)
    if not toks:
        return ""
    quoted = ['"%s"' % t.replace('"', "") for t in toks]
    if mode == "and":
        return " AND ".join(quoted)
    if mode == "or":
        return " OR ".join(quoted)
    if mode == "prefix":
        quoted[-1] = quoted[-1] + " * "
        return " AND ".join(q.strip() for q in quoted)
    return " ".join(quoted)


# --------------------------------------------------------------------------- #
# version / line resolution
# --------------------------------------------------------------------------- #

class Ctx:
    def __init__(self, opts: dict):
        self.opts = opts
        self.project = None
        self.editor_version = None
        self.notes = []

        line = opts.get("line")
        self.explicit = bool(line or opts.get("version"))
        if not line and opts.get("version"):
            self.editor_version = opts["version"]
            line = ix.doc_line(opts["version"])
        if not line:
            self.project = ix.find_project(opts.get("project"))
            if self.project:
                self.editor_version = ix.project_editor_version(self.project)
                line = ix.doc_line(self.editor_version)
        self.line = line or "latest"
        self.conn = ix.connect()

    # -- index availability -------------------------------------------------
    def has_api(self) -> bool:
        return bool(self.conn.execute(
            "SELECT 1 FROM api WHERE line=? LIMIT 1", (self.line,)).fetchone())

    def has_manual(self) -> bool:
        return bool(self.conn.execute(
            "SELECT 1 FROM man_page WHERE line=? LIMIT 1", (self.line,)).fetchone())

    def ensure_index(self, allow_spawn: bool = True) -> bool:
        """Kick off a background build when the line is missing or stale.

        `allow_spawn=False` for the exact-lookup commands on an explicitly named
        line: they answer straight off the docs site, and a cross-version sweep
        should not leave a 38 MB index behind per version it touched.
        """
        if self.opts.get("no_build") or not allow_spawn:
            return self.has_api()
        fresh = ix.is_fresh(self.conn, f"api:{self.line}") and \
            ix.is_fresh(self.conn, f"man:{self.line}")
        if not fresh:
            resolved = ix.resolve_line(self.line) if self.line != "latest" else "latest"
            if resolved != self.line:
                self.notes.append(f"no published docs for {self.line}, using latest")
                self.line = resolved
                if ix.is_fresh(self.conn, f"api:{self.line}"):
                    return True
            ix.spawn_build(self.line)
            if not self.has_api():
                self.notes.append(
                    f"index for {self.line} is building in the background; "
                    "this call used the docs site directly")
                return False
        return True

    # -- urls ---------------------------------------------------------------
    def sr(self) -> str:
        return ix.sr_base(self.line)

    def man(self) -> str:
        return ix.man_base(self.line)

    def sr_url(self, slug: str) -> str:
        return f"{self.sr()}/{slug}.html"

    def man_url(self, slug: str) -> str:
        return f"{self.man()}/{slug}.html"


# --------------------------------------------------------------------------- #
# symbol -> slug candidates
# --------------------------------------------------------------------------- #

ROOTS = ("UnityEngine.", "UnityEditor.", "Unity.")


def slug_candidates(symbol: str) -> list:
    """Every plausible ScriptReference slug for a written symbol name.

    Unity encodes members as `Type.Method` but properties/fields/events as
    `Type-property`, constructors as `Type-ctor`, indexers as `Type.Index_operator`.
    """
    sym = (symbol or "").strip().strip(".")
    bases = [sym]
    for root in ROOTS:
        if sym.startswith(root):
            bases.append(sym[len(root):])
    out = []
    for b in bases:
        if not b:
            continue
        out.append(b)
        if "." in b:
            head, tail = b.rsplit(".", 1)
            out.append(f"{head}-{tail}")
            if tail == head.rsplit(".", 1)[-1]:
                out.append(f"{head}-ctor")
    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


# --------------------------------------------------------------------------- #
# ScriptReference page parsing
# --------------------------------------------------------------------------- #

def _body(html: str) -> str:
    start = html.find('id="content-wrap"')
    body = html[start:] if start > 0 else html
    end = body.find('class="footer-wrapper"')
    if end > 0:
        body = body[:end]
    cut = body.find("Switch to Manual")
    if cut > 0:
        body = body[cut:]
    return body


def _section(seg: str, name: str) -> str:
    m = re.search(r"<h3>%s</h3>(.*?)(?=<h[23]>|\Z)" % name, seg, re.S)
    return m.group(1) if m else ""


_ROW_RE = re.compile(                    # parameter rows use "name lbl", member rows "lbl"
    r'<td class="(?:name )?lbl">(.*?)</td>\s*<td class="desc">(.*?)</td>', re.S)


def _param_rows(frag: str) -> list:
    return [(one_line(text_of(a)), one_line(text_of(b))) for a, b in _ROW_RE.findall(frag)]


def _obsolete_text(raw: str) -> str:
    """`Obsolete Foo has been deprecated...` -> `Foo has been deprecated...`"""
    return re.sub(r"(?i)^obsolete\b[:\s.-]*", "", one_line(raw)).strip()


def parse_api_page(html: str) -> dict:
    """Declarations, parameters, returns, description, examples, obsolete state."""
    if ix.is_new_doc_page(html):
        return _parse_api_page_new(html)
    body = _body(html)
    segs = re.split(r'<div class="signature-CS sig-block">', body)
    group_obsolete = None
    m = re.search(r'class="message[^"]*"[^>]*>(.*?)</div>', segs[0], re.S)
    if m and "obsolete" in text_of(m.group(1)).lower():
        group_obsolete = one_line(text_of(m.group(1)))

    overloads = []
    for seg in segs[1:]:
        obs = None
        mo = re.search(r'<span style="color:red;">(.*?)</span>', seg, re.S)
        if mo:
            t = _obsolete_text(text_of(mo.group(1)))
            if t:
                obs = t
        md = re.search(r"<h2>Declaration</h2>(.*?)</div>", seg, re.S)
        decl = one_line(text_of(md.group(1))) if md else ""
        params = _param_rows(_section(seg, "Parameters"))
        rets = one_line(text_of(_section(seg, "Returns")))
        code = [text_of(c) for c in
                re.findall(r'<pre[^>]*class="codeExampleCS"[^>]*>(.*?)</pre>', seg, re.S)]
        # the description runs on past the code samples on the page - drop them,
        # they are reported separately via --example
        desc = text_of(_section(re.sub(r"(?is)<pre[^>]*>.*?</pre>", " ", seg),
                                "Description"))
        if not any((decl, params, rets, desc, code, obs)):
            continue
        overloads.append({"declaration": decl, "obsolete": obs, "parameters": params,
                          "returns": rets, "description": desc, "examples": code})

    detail = next((o["obsolete"] for o in overloads if o["obsolete"]), None)
    return {"obsolete": detail or group_obsolete, "overloads": overloads}


_H3_TABLE_RE = re.compile(
    r'<h3>([^<]+)</h3>\s*(?:<div[^>]*>\s*)?<table class="list">(.*?)</table>', re.S)


def parse_member_tables(html: str) -> list:
    """[(section title, [(member, summary), ...]), ...] off a type page.

    Everything below the `Inherited Members` heading repeats the same section
    names, so those get an `Inherited ` prefix.
    """
    if ix.is_new_doc_page(html):
        return _parse_member_tables_new(html)
    own, _, inherited = _body(html).partition("<h3>Inherited Members</h3>")
    out = []
    for prefix, part in (("", own), ("Inherited ", inherited)):
        for title, tbl in _H3_TABLE_RE.findall(part):
            rows = _param_rows(tbl)
            if rows:
                out.append((prefix + title.strip(), rows))
    return out


# --- docs.unity.com layout (6000.x lines since late 2026) ------------------- #
#
# docs.unity3d.com/<line>/Documentation/ScriptReference/<slug>.html now answers
# with a redirect to docs.unity.com/en-us/engine/<line>/script-reference/...,
# a Next.js/MUI page. Older lines (2022.3 and before) still serve the classic
# layout above, so both parsers stay.
#
# One `<h2>` per overload, titled like a call (`AddForce(Vector3, ForceMode)`),
# with the summary, an optional deprecation admonition and the declaration in
# a `<pre data-code-block="true">` ahead of its `<h3>` subsections
# (Parameters, Returns, Remarks, Examples). Properties, fields and types carry
# their declaration in the `Definition` section instead.

_CODE_BLOCK_RE = re.compile(r'<pre\b[^>]*data-code-block="true"[^>]*>(.*?)</pre>', re.S)
_CODE_LINE_RE = re.compile(
    r'<span\b[^>]*MuiTypography-code[^>]*>(.*?)</span>\s*</span>', re.S)
_H2_NEW_RE = re.compile(r"<h2\b([^>]*)>(.*?)</h2>", re.S)
_H3_NEW_RE = re.compile(r"<h3\b([^>]*)>(.*?)</h3>", re.S)
_ALERT_RE = re.compile(r'<div\b[^>]*MuiAlert-root[^>]*>', re.S)
_TR_NEW_RE = re.compile(
    r"<tr\b[^>]*>\s*<td\b[^>]*>(.*?)</td>\s*<td\b[^>]*>(.*?)</td>\s*</tr>", re.S)
_ID_RE = re.compile(r'\bid="([^"]*)"')


_INLINE_CODE_RE = re.compile(
    r'<div\b[^>]*data-inline-code="true"[^>]*>\s*<pre\b[^>]*>(.*?)</pre>\s*</div>', re.S)


def _inline(frag: str) -> str:
    """Inline code is wrapped in a block <div><pre> - flatten it back into the text."""
    return _INLINE_CODE_RE.sub(lambda m: "<code>%s</code>" % m.group(1), frag)


def _new_body(html: str) -> str:
    start = html.find("<h1")
    body = html[start:] if start >= 0 else html
    end = body.find("<footer")
    return body[:end] if end > 0 else body


def _code_text(pre: str) -> str:
    """A `data-code-block` <pre> -> source text, one line per rendered line."""
    lines = _CODE_LINE_RE.findall(pre)
    if lines:
        text = "\n".join(htmllib.unescape(_TAG_RE.sub("", ln)) for ln in lines)
    else:
        text = text_of(re.sub(r"(?is)<button\b.*?</button>", "", pre))
    return text.strip("\n").rstrip()


def _split_headed(frag: str, rx) -> tuple:
    """-> (text before the first heading, [(id, title, content), ...])."""
    marks = list(rx.finditer(frag))
    if not marks:
        return frag, []
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(frag)
        mid = _ID_RE.search(m.group(1))
        out.append((mid.group(1) if mid else "", one_line(text_of(m.group(2))),
                    frag[m.end():end]))
    return frag[:marks[0].start()], out


def _alerts(frag: str) -> tuple:
    """-> (frag without admonitions, [admonition text, ...])."""
    texts, keep, pos = [], [], 0
    marks = list(_ALERT_RE.finditer(frag))
    for i, m in enumerate(marks):
        keep.append(frag[pos:m.start()])
        stop = len(frag)
        nxt = re.compile(r"<pre\b|<h[1-6]\b").search(frag, m.end())
        if nxt:
            stop = nxt.start()
        if i + 1 < len(marks):
            stop = min(stop, marks[i + 1].start())
        texts.append(one_line(text_of(_inline(frag[m.start():stop]))))
        pos = stop
    keep.append(frag[pos:])
    return "".join(keep), texts


def _deprecation(texts: list):
    for t in texts:
        t = re.sub(r"(?i)^(?:warning|caution|important|note)\s*", "", t)
        if re.search(r"(?i)deprecat|obsolete", t):
            return re.sub(r"(?i)^(?:deprecated|obsolete)\b[:\s.-]*", "", t).strip() or t
    return None


def _sub_key(sid: str, title: str) -> str:
    return re.sub(r"-\d+$", "", sid) if sid else title.lower()


def _new_params(frag: str) -> list:
    rows = []
    for chunk in re.split(r"<h4\b", frag)[1:]:
        head_html, _, rest = chunk.partition("</h4>")
        name = one_line(text_of(head_html.split(">", 1)[-1]))
        rest = _INLINE_CODE_RE.sub(" ", rest, count=1)      # the parameter's type
        desc = one_line(text_of(_inline(rest)))
        if name:
            rows.append((name, desc))
    return rows


def _new_returns(frag: str) -> str:
    rows = _TR_NEW_RE.findall(frag)
    if rows:
        return "; ".join(
            " - ".join(p for p in (one_line(text_of(_inline(a))),
                                   one_line(text_of(_inline(b)))) if p)
            for a, b in rows)
    return one_line(text_of(_inline(frag)))


def _prose(frag: str) -> str:
    """Readable text of a section, code blocks dropped (reported via --example)."""
    return text_of(re.sub(r"(?is)<pre\b.*?</pre>", " ", _inline(frag)))


def _parse_api_page_new(html: str) -> dict:
    body = _new_body(html)
    intro, sections = _split_headed(body, _H2_NEW_RE)
    md = re.search(r'data-page-description="true"[^>]*>(.*?)</div>', intro, re.S)
    page_desc = one_line(text_of(md.group(1))) if md else ""
    _, intro_alerts = _alerts(intro)
    group_obsolete = _deprecation(intro_alerts)
    page_remarks = next((_prose(c) for sid, _, c in sections if sid == "remarks"), "")

    overloads = []
    for sid, title, content in sections:
        is_def = sid == "definition"
        if not is_def and not re.search(r"[(\[]", title):
            continue                          # Remarks, Properties, Inheritance...
        lead, subs = _split_headed(content, _H3_NEW_RE)
        lead, alerts = _alerts(lead)
        blocks = _CODE_BLOCK_RE.findall(lead)
        if not blocks:
            continue                          # a method page's Definition: no decl
        decl = one_line(_code_text(blocks[0]))
        sub = {}
        for hid, htitle, hc in subs:
            sub.setdefault(_sub_key(hid, htitle), []).append(hc)
        summary = "" if is_def else _prose(re.sub(r"(?s)<ul\b.*?</ul>", " ", lead))
        remarks = "\n".join(_prose(c) for c in sub.get("remarks", []))
        if is_def:
            summary = page_desc
            remarks = remarks or page_remarks
        desc = "\n".join(p for p in (summary, remarks) if p.strip())
        examples = [_code_text(b) for c in sub.get("examples", [])
                    for b in _CODE_BLOCK_RE.findall(c)]
        params = [p for c in sub.get("parameters", []) for p in _new_params(c)]
        rets = " ".join(_new_returns(c) for c in sub.get("returns", [])).strip()
        overloads.append({"declaration": decl, "obsolete": _deprecation(alerts),
                          "parameters": params, "returns": rets,
                          "description": desc, "examples": examples})

    detail = next((o["obsolete"] for o in overloads if o["obsolete"]), None)
    return {"obsolete": detail or group_obsolete, "overloads": overloads}


def _parse_member_tables_new(html: str) -> list:
    body = _new_body(html)
    _, sections = _split_headed(body, _H2_NEW_RE)
    out = []
    for sid, title, content in sections:
        if sid == "inheritance":
            _, subs = _split_headed(content, _H3_NEW_RE)
            for _, sub_title, sc in subs:
                rows = [(one_line(text_of(_inline(a))), one_line(text_of(_inline(b))))
                        for a, b in _TR_NEW_RE.findall(sc)]
                if not rows:
                    rows = [(one_line(text_of(li)), "") for li in
                            re.findall(r"<li\b[^>]*>(.*?)</li>", sc, re.S)]
                rows = [r for r in rows if r[0]]
                if rows:
                    label = sub_title if sub_title.lower().startswith("inherited") \
                        else "Inherited " + sub_title
                    out.append((label, rows))
            continue
        rows = [(one_line(text_of(_inline(a))), one_line(text_of(_inline(b))))
                for a, b in _TR_NEW_RE.findall(content)]
        rows = [r for r in rows if r[0]]
        if rows and not re.search(r"[(\[]", title):
            out.append((title, rows))
    return out


def page_url(html, fallback: str) -> str:
    """The canonical URL a page names for itself (docs.unity.com after the move)."""
    m = re.search(r'<link\b[^>]*rel="canonical"[^>]*href="([^"]+)"', html or "")
    return m.group(1) if m else fallback


def is_api_page(html) -> bool:
    """A real ScriptReference detail page, in either the classic or the new layout."""
    if not html:
        return False
    if "signature-CS sig-block" in html:
        return True
    return ix.is_new_doc_page(html) and (
        'data-code-block="true"' in html or "<table" in html)


def fetch_api_page(ctx: Ctx, slug: str):
    return ix.fetch_page(ctx.conn, ctx.sr_url(slug))


def probe_slug(ctx: Ctx, symbol: str):
    """Resolve a symbol to (slug, html) by trying its plausible slugs online."""
    for cand in slug_candidates(symbol):
        html = fetch_api_page(ctx, cand)
        if is_api_page(html):
            return cand, html
    return None, None


# --------------------------------------------------------------------------- #
# index lookups
# --------------------------------------------------------------------------- #

def resolve_symbol(ctx: Ctx, symbol: str) -> list:
    """Rows from the API index matching a written symbol, best first."""
    sym = symbol.strip().strip(".")
    variants = [sym]
    for root in ROOTS:
        if sym.startswith(root):
            variants.append(sym[len(root):])
    q = ("SELECT * FROM api WHERE line=? AND lower(title) IN (%s)"
         % ",".join("?" * len(variants)))
    rows = ctx.conn.execute(q, [ctx.line] + [v.lower() for v in variants]).fetchall()
    if rows:
        return rows
    # bare member name, e.g. "AddForce" -> every type that declares it
    rows = ctx.conn.execute(
        "SELECT * FROM api WHERE line=? AND lower(member)=? ORDER BY length(title) LIMIT 12",
        (ctx.line, sym.lower())).fetchall()
    if rows:
        return rows
    # trailing-match, e.g. "AI.NavMeshAgent.SetDestination" written with namespace
    rows = ctx.conn.execute(
        "SELECT * FROM api WHERE line=? AND lower(title) LIKE ? "
        "ORDER BY length(title) LIMIT 12", (ctx.line, "%" + sym.lower())).fetchall()
    return rows


def search_api(ctx: Ctx, query: str, limit: int) -> list:
    if not ctx.has_api():
        return []
    expr = fts_match(query, "and")
    if not expr:
        return []
    sql = ("SELECT a.*, bm25(api_fts, 12.0, 5.0, 1.0) AS r "
           "FROM api_fts JOIN api a ON a.id = api_fts.rowid "
           "WHERE api_fts MATCH ? AND a.line = ? ORDER BY r LIMIT 300")
    rows = ctx.conn.execute(sql, (expr, ctx.line)).fetchall()
    if len(rows) < limit:
        expr_or = fts_match(query, "or")
        if expr_or and expr_or != expr:
            rows = ctx.conn.execute(sql, (expr_or, ctx.line)).fetchall()

    # A query like "instantiate prefab at position" names the member but adds
    # words that are not in its summary, so the AND match drops it. Pull in any
    # symbol whose own name equals one of the query tokens.
    # Only for tokens that are a distinctive symbol name: `position` is declared
    # by hundreds of types and matching it that way is pure noise, `instantiate`
    # by a handful and matching it is the answer.
    direct = {}
    for tok in content_tokens(query):
        hits = ctx.conn.execute(
            "SELECT * FROM api WHERE line=? AND (lower(member)=? OR "
            "lower(type_name)=? OR lower(title)=?) ORDER BY length(title) LIMIT 7",
            (ctx.line, tok.lower(), tok.lower(), tok.lower())).fetchall()
        if len(hits) >= 7:
            continue
        for row in hits:
            direct[row["id"]] = row

    ql = query.strip().lower()
    qjoin = "".join(t.lower() for t in content_tokens(query))
    last = (tokens(query) or [""])[-1].lower()
    seen_ids = {row["id"] for row in rows}
    rows = list(rows) + [r for i, r in direct.items() if i not in seen_ids]
    scored = []
    for row in rows:
        s = -float(row["r"]) if "r" in row.keys() else 0.0
        if row["id"] in direct:
            s += 16.0
        title = (row["title"] or "").lower()
        if title == ql:
            s += 60
        elif title.endswith("." + ql):
            s += 30
        if (row["type_name"] or "").lower() == ql:
            s += 22
        # "navmesh agent set destination" tokenizes apart from `NavMeshAgent`,
        # so compare against the query with its separators removed
        tn = (row["type_name"] or "").lower()
        if len(tn) > 3 and tn in qjoin:
            s += 10
        mem = (row["member"] or "").lower()
        if len(mem) > 3 and mem in qjoin:
            s += 6
        if (row["member"] or "").lower() == last:
            s += 9
        if ql and ql in title:
            s += 3
        if row["mkind"] == "type":
            s += 1.5
        s -= 0.02 * len(row["title"] or "")
        scored.append((s, row))
    scored.sort(key=lambda t: -t[0])
    return [r for _, r in scored[:limit]]


DF_PROBE_CAP = 4000


def token_df(ctx: Ctx, tok: str) -> int:
    """How many Manual paragraphs contain a token, capped - rarity, not exactness."""
    row = ctx.conn.execute(
        "SELECT COUNT(*) c FROM (SELECT rowid FROM man_fts WHERE man_fts MATCH ? "
        "LIMIT ?)", ('"%s"' % tok.replace('"', ""), DF_PROBE_CAP)).fetchone()
    return row["c"] if row else 0


def search_manual(ctx: Ctx, query: str, limit: int) -> list:
    """Paragraph hits, collapsed to the best paragraph per page.

    A whole natural-language question rarely sits on one page, but plain OR
    drowns in the common words: "bake navmesh at runtime" then ranks lightmap
    pages, because `bake` is everywhere and `navmesh` is what the user meant.
    So the tokens are ordered by rarity and the query is relaxed step by step,
    keeping the rarest token mandatory for as long as possible.
    """
    if not ctx.has_manual() or limit <= 0:
        return []
    toks = []
    for t in content_tokens(query):
        if t.lower() not in toks:
            toks.append(t.lower())
    if not toks:
        return []

    dfs = {t: token_df(ctx, t) for t in toks}
    order = sorted(toks, key=lambda t: (dfs[t], -len(t)))
    weight = {t: (1.0 if dfs[t] < DF_PROBE_CAP // 2 else 0.35) for t in toks}

    ladder = [" AND ".join('"%s"' % t for t in order)]
    if len(order) >= 3:
        ladder.append(" AND ".join('"%s"' % t for t in order[:2]))
    if len(order) >= 2:
        ladder.append('"%s"' % order[0])
        ladder.append(" OR ".join('"%s"' % t for t in order))

    sql = ("SELECT p.slug slug, p.title title, c.text text, "
           "snippet(man_fts, 0, '<<', '>>', '...', 18) snip, bm25(man_fts) r "
           "FROM man_fts JOIN man_chunk c ON c.id = man_fts.rowid "
           "JOIN man_page p ON p.id = c.page_id "
           "WHERE man_fts MATCH ? AND c.line = ? ORDER BY r LIMIT 250")

    # score per page, not per paragraph: a page that keeps coming back across
    # several paragraphs is about the topic, a lone dense sentence often is not
    pages: dict = {}
    for expr in ladder:
        for row in ctx.conn.execute(sql, (expr, ctx.line)):
            chunk = -float(row["r"]) + min(4.0, len(row["text"] or "") / 120.0)
            acc = pages.get(row["slug"])
            if acc is None:
                head = sum(
                    6.0 * weight[t] for t in toks
                    if t in {w.lower() for w in tokens(row["title"])}) + sum(
                    2.0 * weight[t] for t in toks
                    if t in {w.lower() for w in tokens(row["slug"])})
                pages[row["slug"]] = {"best": chunk, "row": row, "extra": 0.0,
                                      "head": head}
            elif chunk > acc["best"]:
                acc["extra"] += min(3.0, acc["best"])
                acc["best"], acc["row"] = chunk, row
            else:
                acc["extra"] += min(3.0, chunk)
        if len(pages) >= limit:
            break

    ranked = sorted(pages.values(),
                    key=lambda a: -(a["best"] + a["head"] + min(9.0, a["extra"] * 0.4)))
    return [a["row"] for a in ranked[:limit]]


def indexed_packages(ctx: Ctx) -> list:
    return [(r["pkg"], r["pver"]) for r in ctx.conn.execute(
        "SELECT DISTINCT pkg, pver FROM pkg_page")]


def search_pkg(ctx: Ctx, query: str, limit: int, pkg=None, pver=None) -> list:
    expr = fts_match(query, "and") if query else ""
    where, args = [], []
    if pkg:
        where.append("p.pkg=?")
        args.append(pkg)
    if pver:
        where.append("p.pver=?")
        args.append(pver)
    if not expr:
        sql = ("SELECT p.pkg, p.pver, p.href, p.title, substr(p.body,1,240) snip "
               "FROM pkg_page p" + (" WHERE " + " AND ".join(where) if where else "") +
               " ORDER BY length(p.href) LIMIT ?")
        return list(ctx.conn.execute(sql, args + [limit]))
    sql = ("SELECT p.pkg, p.pver, p.href, p.title, "
           "snippet(pkg_fts, 1, '<<', '>>', '...', 18) snip, bm25(pkg_fts, 8.0, 1.0) r "
           "FROM pkg_fts JOIN pkg_page p ON p.id = pkg_fts.rowid "
           "WHERE pkg_fts MATCH ?" + ("" if not where else " AND " + " AND ".join(where)) +
           " ORDER BY r LIMIT ?")
    rows = list(ctx.conn.execute(sql, [expr] + args + [limit * 6]))
    if not rows:
        expr_or = fts_match(query, "or")
        if expr_or and expr_or != expr:
            rows = list(ctx.conn.execute(sql, [expr_or] + args + [limit * 6]))

    # The page that *declares* a symbol must outrank the pages that merely
    # inherit from it, so an exact title / xrefmap name match wins outright.
    exact = set()
    if pkg:
        for r in ctx.conn.execute(
                "SELECT href FROM pkg_xref WHERE pkg=? AND (name=? OR uid=? OR full_name=?)",
                (pkg, query.strip(), query.strip(), query.strip())):
            exact.add((r["href"] or "").split("#")[0])
    qtoks = {t.lower() for t in content_tokens(query)}
    scored = []
    for row in rows:
        s = -float(row["r"])
        ttoks = {t.lower() for t in tokens(row["title"])}
        s += 12.0 * len(qtoks & ttoks)
        if (row["href"] or "").split("#")[0] in exact:
            s += 100.0
        scored.append((s, row))
    scored.sort(key=lambda t: -t[0])
    return [r for _, r in scored[:limit]]


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #

def head(ctx: Ctx, extra: str = "") -> None:
    bits = [f"docs {ctx.line}"]
    if ctx.editor_version:
        bits.append(f"editor {ctx.editor_version}")
    if extra:
        bits.append(extra)
    print(" | ".join(bits))
    for n in ctx.notes:
        print(f"note: {n}")


def dump(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def cmd_search(ctx: Ctx, args: list) -> int:
    query = " ".join(args).strip()
    if not query:
        print("search needs a query", file=sys.stderr)
        return 2
    ctx.ensure_index()
    limit = ctx.opts.get("max_hits", MAX_HITS)
    scope = ctx.opts.get("scope", "auto")
    symbolic = looks_symbolic(query)

    api = search_api(ctx, query, limit) if scope in ("auto", "api", "all") else []
    man_limit = limit if scope in ("manual",) else max(2, limit - len(api)) \
        if not symbolic else max(0, min(2, limit - len(api)))
    man = search_manual(ctx, query, man_limit) \
        if scope in ("auto", "manual", "all") else []
    pkg = search_pkg(ctx, query, 3) if scope in ("auto", "pkg", "all") \
        and indexed_packages(ctx) else []

    if ctx.opts.get("format") == "json":
        dump({"line": ctx.line, "query": query, "notes": ctx.notes,
              "api": [{"title": r["title"], "slug": r["slug"], "kind": r["mkind"],
                       "namespace": r["ns"], "summary": r["summary"],
                       "url": ctx.sr_url(r["slug"])} for r in api],
              "manual": [{"title": r["title"], "slug": r["slug"], "excerpt": r["snip"],
                          "url": ctx.man_url(r["slug"])} for r in man],
              "packages": [{"pkg": r["pkg"], "version": r["pver"], "title": r["title"],
                            "url": f"{ix.pkg_base(r['pkg'], r['pver'])}/{r['href']}",
                            "excerpt": r["snip"]} for r in pkg]})
        return EXIT_OK if (api or man or pkg) else EXIT_NOTFOUND

    head(ctx, f"{len(api) + len(man) + len(pkg)} hits")
    if not (api or man or pkg):
        if not ctx.has_api():
            print("index not ready yet - retry, or use: api <Symbol> / members <Type>")
            return EXIT_INDEXING
        print("no hits. try fewer words, or the plain symbol name")
        return EXIT_NOTFOUND

    if api:
        print(f"\nAPI  {ctx.sr()}/<slug>.html")
        for r in api:
            kind = r["mkind"] if r["mkind"] != "type" else (r["kind"] or "type")
            print(f"  {r['title']:<44} {kind:<8} {trunc(one_line(r['summary']), 96)}")
    if man:
        print(f"\nMANUAL  {ctx.man()}/<slug>.html")
        for r in man:
            print(f"  {r['title']}  [{r['slug']}]")
            print(f"      {trunc(one_line(r['snip'] or r['text']), 150)}")
    if pkg:
        print("\nPACKAGES")
        for r in pkg:
            print(f"  {r['title']}  [{r['pkg']}@{r['pver']} {r['href']}]")
            print(f"      {trunc(one_line(r['snip'] or ''), 150)}")
    if api:
        print(f"\nnext: api {api[0]['title']}   (declarations + parameters)")
    for p in pkg_hints(ctx, query):
        print(f'hint: this subject lives in a package - try: pkg {p} "{query}"')
    return EXIT_OK


def cmd_api(ctx: Ctx, args: list) -> int:
    if not args:
        print("api needs a symbol", file=sys.stderr)
        return 2
    symbol = args[0]
    ctx.ensure_index(allow_spawn=not ctx.explicit)

    row, slug = None, None
    if ctx.has_api():
        rows = resolve_symbol(ctx, symbol)
        if len(rows) > 1 and not any(
                (r["title"] or "").lower() == symbol.strip().lower() for r in rows):
            head(ctx, "ambiguous")
            print(f"\n'{symbol}' matches several pages - pick one:")
            for r in rows[:12]:
                print(f"  {r['title']:<44} {r['mkind']:<8} "
                      f"{trunc(one_line(r['summary']), 90)}")
            return EXIT_NOTFOUND
        if rows:
            row = rows[0]
            slug = row["slug"]

    html = fetch_api_page(ctx, slug) if slug else None
    if html is None:
        slug, html = probe_slug(ctx, symbol)
    if html is None:
        head(ctx, "not found")
        print(f"\nno ScriptReference page for '{symbol}' in {ctx.line}.")
        if ctx.has_api():
            near = search_api(ctx, symbol, 6)
            if near:
                print("closest names:")
                for r in near:
                    print(f"  {r['title']:<44} {trunc(one_line(r['summary']), 80)}")
        print("if it is a package API (URP, Input System, ...), use: pkg <package> "
              f"'{symbol}'")
        return EXIT_NOTFOUND

    parsed = parse_api_page(html)
    url = page_url(html, ctx.sr_url(slug))
    title = row["title"] if row else symbol
    meta = []
    if row:
        if row["mkind"]:
            meta.append(row["mkind"])
        if row["ns"]:
            meta.append(row["ns"])
        if row["kind"] and row["type_name"]:
            meta.append(f"{row['kind']} {row['type_name']}")

    if ctx.opts.get("format") == "json":
        dump({"line": ctx.line, "symbol": title, "slug": slug, "url": url,
              "namespace": row["ns"] if row else None,
              "kind": row["mkind"] if row else None,
              "obsolete": parsed["obsolete"], "overloads": parsed["overloads"],
              "notes": ctx.notes})
        return EXIT_OK

    head(ctx, ", ".join(meta) if meta else "")
    print(f"\n{title}")
    print(url)
    if parsed["obsolete"]:
        print(f"\n!! OBSOLETE  {parsed['obsolete']}")

    full = ctx.opts.get("full")
    cap = 100000 if full else DESC_CAP
    overloads = parsed["overloads"]
    if not overloads:
        print("\n(no declaration on the page - see the URL)")
    for i, o in enumerate(overloads, 1):
        label = f"\n[{i}/{len(overloads)}]" if len(overloads) > 1 else ""
        if label:
            print(label)
        if o["declaration"]:
            print(f"  {o['declaration']}")
        if o["obsolete"] and o["obsolete"] != parsed["obsolete"]:
            print(f"  !! OBSOLETE  {o['obsolete']}")
        for name, desc in o["parameters"]:
            print(f"    {name:<20} {trunc(desc, 110)}")
        if o["returns"]:
            print(f"    returns: {trunc(o['returns'], 200)}")
        if o["description"]:
            body = trunc(o["description"], cap)
            for para in body.split("\n"):
                if para.strip():
                    print(f"  {para.strip()}")
        if ctx.opts.get("example") and o["examples"]:
            print("  --- example ---")
            for line in o["examples"][0].split("\n"):
                print(f"  {line}")
    if not ctx.opts.get("example") and any(o["examples"] for o in overloads):
        print("\n(code example available: add --example)")
    if row and row["mkind"] == "type":
        print(f"next: members {title}   (all properties and methods)")
    return EXIT_OK


def cmd_members(ctx: Ctx, args: list) -> int:
    if not args:
        print("members needs a type", file=sys.stderr)
        return 2
    symbol = args[0]
    ctx.ensure_index(allow_spawn=not ctx.explicit)

    slug, row = None, None
    if ctx.has_api():
        for r in resolve_symbol(ctx, symbol):
            if r["mkind"] == "type":
                row, slug = r, r["slug"]
                break
    if slug is None:
        slug, html = probe_slug(ctx, symbol)
    else:
        html = fetch_api_page(ctx, slug)

    sections = parse_member_tables(html) if html else []
    if not sections and ctx.has_api():
        sections = _members_from_index(ctx, row["type_name"] if row else symbol)
    if not sections:
        head(ctx, "not found")
        print(f"\nno type page for '{symbol}' in {ctx.line}.")
        return EXIT_NOTFOUND

    filt = (ctx.opts.get("filter") or "").lower()
    kind = (ctx.opts.get("kind") or "").lower()
    show_inherited = ctx.opts.get("inherited")

    name = row["title"] if row else symbol
    url = page_url(html, ctx.sr_url(slug))
    if ctx.opts.get("format") == "json":
        dump({"line": ctx.line, "type": name, "slug": slug, "url": url,
              "sections": [{"section": s, "members": [
                  {"name": n, "summary": d} for n, d in rows]} for s, rows in sections]})
        return EXIT_OK

    meta = []
    if row:
        if row["kind"]:
            meta.append(row["kind"])
        if row["ns"]:
            meta.append(row["ns"])
    head(ctx, ", ".join(meta))
    print(f"\n{name}   {url}")

    printed = 0
    for section, rows in sections:
        inherited = "inherited" in section.lower()
        if inherited and not show_inherited:
            continue
        if kind and kind not in section.lower():
            continue
        rows = [(n, d) for n, d in rows if not filt or filt in n.lower()]
        if not rows:
            continue
        print(f"\n{section}  ({len(rows)})")
        for n, d in rows:
            if printed >= MEMBER_CAP and not ctx.opts.get("all"):
                print(f"  ... {len(rows)} more in this section (use --all or --filter)")
                break
            if inherited:
                print(f"  {n}")
            else:
                print(f"  {n:<30} {trunc(d, 100)}")
            printed += 1
    if not show_inherited and any("inherited" in s.lower() for s, _ in sections):
        print("\n(inherited members hidden: add --inherited)")
    return EXIT_OK


def _members_from_index(ctx: Ctx, type_name: str) -> list:
    rows = ctx.conn.execute(
        "SELECT title, member, mkind, summary FROM api WHERE line=? AND type_name=? "
        "AND member<>'' ORDER BY mkind, member", (ctx.line, type_name)).fetchall()
    groups: dict = {}
    label = {"prop": "Properties", "method": "Methods", "ctor": "Constructors",
             "operator": "Operators"}
    for r in rows:
        groups.setdefault(label.get(r["mkind"], "Members"), []).append(
            (r["member"], one_line(r["summary"])))
    return list(groups.items())


def cmd_manual(ctx: Ctx, args: list) -> int:
    query = " ".join(args).strip()
    if not query:
        print("manual needs a query", file=sys.stderr)
        return 2
    ctx.ensure_index()
    limit = ctx.opts.get("max_hits", MAX_HITS)
    rows = search_manual(ctx, query, limit)

    if ctx.opts.get("format") == "json":
        dump({"line": ctx.line, "query": query, "hits": [
            {"title": r["title"], "slug": r["slug"], "excerpt": r["snip"],
             "text": r["text"], "url": ctx.man_url(r["slug"])} for r in rows]})
        return EXIT_OK if rows else EXIT_NOTFOUND

    head(ctx, f"{len(rows)} manual hits")
    if not rows:
        if not ctx.has_manual():
            print("manual index not ready yet - retry in a moment")
            return EXIT_INDEXING
        print("no hits")
        return EXIT_NOTFOUND
    print(f"\n{ctx.man()}/<slug>.html")
    for r in rows:
        print(f"\n{r['title']}  [{r['slug']}]")
        body = r["text"] if ctx.opts.get("full") else one_line(r["snip"] or r["text"])
        print(f"  {trunc(body, 100000 if ctx.opts.get('full') else 400)}")
    return EXIT_OK


def cmd_pkg(ctx: Ctx, args: list) -> int:
    if not args:
        pkgs = indexed_packages(ctx)
        head(ctx, "indexed packages")
        if ctx.project:
            print(f"\nproject packages ({ctx.project}):")
            for name, ver in sorted(ix.project_packages(ctx.project).items()):
                print(f"  {name:<52} {ver}")
        print("\nindexed:" if pkgs else "\nnothing indexed yet")
        for name, ver in pkgs:
            print(f"  {name}@{ver}")
        print("\nusage: pkg <package> [query]")
        return EXIT_OK

    pkg = args[0]
    query = " ".join(args[1:]).strip()
    if not pkg.startswith("com."):                       # allow "urp", "inputsystem"
        pkg = _pkg_alias(ctx, pkg)

    pver = ctx.opts.get("pkg_version")
    if not pver:
        row = ctx.conn.execute(
            "SELECT pver FROM pkg_page WHERE pkg=? LIMIT 1", (pkg,)).fetchone()
        pver = row["pver"] if row else None
    if not pver:
        declared = ix.project_packages(ctx.project).get(pkg) if ctx.project else None
        pver = ix.resolve_pkg_doc_version(pkg, declared, ctx.line)
        if not pver:
            head(ctx, "not found")
            print(f"\nno published docs for package '{pkg}'")
            return EXIT_NOTFOUND

    fresh = ix.is_fresh(ctx.conn, f"pkg:{pkg}@{pver}")
    if not fresh and not ctx.opts.get("no_build"):
        has_any = ctx.conn.execute(
            "SELECT 1 FROM pkg_page WHERE pkg=? AND pver=? LIMIT 1",
            (pkg, pver)).fetchone()
        if has_any:
            ix.spawn_build(f"pkg:{pkg}@{pver}")
        else:
            ix.build_target(f"pkg:{pkg}@{pver}")         # small: build inline

    limit = ctx.opts.get("max_hits", MAX_HITS)
    rows = search_pkg(ctx, query, limit, pkg=pkg, pver=pver)
    base = ix.pkg_base(pkg, pver)

    if ctx.opts.get("format") == "json":
        dump({"package": pkg, "version": pver, "query": query, "hits": [
            {"title": r["title"], "href": r["href"], "url": f"{base}/{r['href']}",
             "excerpt": r["snip"]} for r in rows]})
        return EXIT_OK if rows else EXIT_NOTFOUND

    print(f"{pkg}@{pver} | {len(rows)} hits")
    for n in ctx.notes:
        print(f"note: {n}")
    if not rows:
        print("no hits")
        return EXIT_NOTFOUND
    print(f"\n{base}/<href>")
    for r in rows:
        print(f"\n{r['title']}  [{r['href']}]")
        print(f"  {trunc(one_line(r['snip'] or ''), 400)}")
    return EXIT_OK


ALIASES = {
    "urp": "com.unity.render-pipelines.universal",
    "hdrp": "com.unity.render-pipelines.high-definition",
    "srp": "com.unity.render-pipelines.core",
    "input": "com.unity.inputsystem",
    "inputsystem": "com.unity.inputsystem",
    "addressables": "com.unity.addressables",
    "netcode": "com.unity.netcode.gameobjects",
    "entities": "com.unity.entities",
    "burst": "com.unity.burst",
    "cinemachine": "com.unity.cinemachine",
    "timeline": "com.unity.timeline",
    "shadergraph": "com.unity.shadergraph",
    "tmp": "com.unity.textmeshpro",
    "textmeshpro": "com.unity.textmeshpro",
    "ugui": "com.unity.ugui",
    "localization": "com.unity.localization",
    "splines": "com.unity.splines",
    "ai": "com.unity.ai.navigation",
    "navigation": "com.unity.ai.navigation",
    "test": "com.unity.test-framework",
    "mathematics": "com.unity.mathematics",
    "collections": "com.unity.collections",
    "physics": "com.unity.physics",
}


# Subject words that live in a package's docs rather than in the editor Manual.
# Unity keeps moving whole areas out of the Manual (NavMesh, input, UI toolkit
# extras), so a weak Manual hit often just means "wrong corpus".
PKG_KEYWORDS = {
    "navmesh": "com.unity.ai.navigation",
    "navmeshagent": "com.unity.ai.navigation",
    "navmeshsurface": "com.unity.ai.navigation",
    "offmeshlink": "com.unity.ai.navigation",
    "pathfinding": "com.unity.ai.navigation",
    "inputaction": "com.unity.inputsystem",
    "inputactions": "com.unity.inputsystem",
    "addressable": "com.unity.addressables",
    "addressables": "com.unity.addressables",
    "urp": "com.unity.render-pipelines.universal",
    "hdrp": "com.unity.render-pipelines.high-definition",
    "shadergraph": "com.unity.shadergraph",
    "rendergraph": "com.unity.render-pipelines.core",
    "ecs": "com.unity.entities",
    "dots": "com.unity.entities",
    "entities": "com.unity.entities",
    "burst": "com.unity.burst",
    "cinemachine": "com.unity.cinemachine",
    "timeline": "com.unity.timeline",
    "tmp": "com.unity.textmeshpro",
    "textmeshpro": "com.unity.textmeshpro",
    "localization": "com.unity.localization",
    "spline": "com.unity.splines",
    "splines": "com.unity.splines",
    "netcode": "com.unity.netcode.gameobjects",
    "multiplayer": "com.unity.netcode.gameobjects",
}


def pkg_hints(ctx: Ctx, query: str) -> list:
    """Packages whose docs probably own this subject, best guess first."""
    toks = [t.lower() for t in tokens(query)]
    joined = "".join(toks)
    out = []
    for tok in toks:
        pkg = PKG_KEYWORDS.get(tok)
        if pkg and pkg not in out:
            out.append(pkg)
    for key, pkg in PKG_KEYWORDS.items():
        if len(key) > 5 and key in joined and pkg not in out:
            out.append(pkg)
    indexed = {p for p, _ in indexed_packages(ctx)}
    return [p for p in out if p not in indexed][:2]


def _pkg_alias(ctx: Ctx, name: str) -> str:
    key = name.lower().replace("-", "").replace("_", "")
    if key in ALIASES:
        return ALIASES[key]
    if ctx.project:
        for full in ix.project_packages(ctx.project):
            if key in full.lower().replace(".", "").replace("-", ""):
                return full
    return name


def cmd_exists(ctx: Ctx, args: list) -> int:
    """Which editor lines publish this symbol - the deprecation question."""
    if not args:
        print("exists needs a symbol", file=sys.stderr)
        return 2
    symbol = args[0]
    lines = ctx.opts.get("versions")
    if lines:
        lines = [ix.doc_line(v) if re.match(r"^\d+\.\d+\.\d+", v) else v
                 for v in lines.split(",") if v.strip()]
    else:
        lines = sorted({r["k"][4:] for r in ctx.conn.execute(
            "SELECT k FROM meta WHERE k LIKE 'api:%'")} | {ctx.line})

    results = []
    for line in lines:
        sub = Ctx({"line": line, "no_build": True})
        slug = html = None
        row = None
        if sub.has_api():
            rows = resolve_symbol(sub, symbol)
            if rows:
                row = rows[0]
                slug = row["slug"]
        if slug is None:
            slug, html = probe_slug(sub, symbol)
        elif not ctx.opts.get("fast"):
            html = fetch_api_page(sub, slug)
        obsolete = None
        if html:
            obsolete = parse_api_page(html)["obsolete"]
        results.append({
            "line": line, "present": bool(slug), "slug": slug,
            "title": row["title"] if row else None, "obsolete": obsolete,
            "url": page_url(html, sub.sr_url(slug)) if slug else None,
        })
        sub.conn.close()

    if ctx.opts.get("format") == "json":
        dump({"symbol": symbol, "results": results})
        return EXIT_OK
    print(f"{symbol}")
    for r in results:
        state = "present" if r["present"] else "MISSING"
        note = f"  !! OBSOLETE  {trunc(r['obsolete'], 120)}" if r["obsolete"] else ""
        print(f"  {r['line']:<10} {state}{note}")
    if not any(r["present"] for r in results):
        print("\nnot in any checked line - wrong name, or a package API "
              "(try: pkg <package> ...)")
        return EXIT_NOTFOUND
    return EXIT_OK


def cmd_status(ctx: Ctx, args: list) -> int:
    print(f"line:    {ctx.line}")
    print(f"project: {ctx.project or '-'}  editor: {ctx.editor_version or '-'}")
    ix._status()
    for name in os.listdir(ix.cache_dir()):
        if name.endswith(".lock"):
            print(f"  building: {name[6:-5]}")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

FLAGS = {"--example", "--full", "--all", "--inherited", "--no-build", "--fast"}
VALUED = {"--project", "--version", "--line", "--max-hits", "--format", "--scope",
          "--filter", "--kind", "--versions", "--pkg-version"}

COMMANDS = {
    "search": cmd_search, "api": cmd_api, "members": cmd_members,
    "manual": cmd_manual, "pkg": cmd_pkg, "exists": cmd_exists,
    "status": cmd_status,
}


def parse_args(argv: list):
    opts: dict = {"format": "text"}
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in FLAGS:
            opts[a[2:].replace("-", "_")] = True
        elif a in VALUED:
            i += 1
            if i >= len(argv):
                raise SystemExit(f"{a} needs a value")
            key = a[2:].replace("-", "_")
            opts[key] = int(argv[i]) if key == "max_hits" else argv[i]
        elif a.startswith("--") and "=" in a:
            k, v = a[2:].split("=", 1)
            key = k.replace("-", "_")
            opts[key] = int(v) if key == "max_hits" else v
        else:
            rest.append(a)
        i += 1
    return opts, rest


def main(argv: list) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = argv[1]
    if cmd not in COMMANDS:
        print(f"unknown command: {cmd}\n", file=sys.stderr)
        print(__doc__)
        return 2
    opts, rest = parse_args(argv[2:])
    ctx = Ctx(opts)
    try:
        return COMMANDS[cmd](ctx, rest)
    finally:
        ctx.conn.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
