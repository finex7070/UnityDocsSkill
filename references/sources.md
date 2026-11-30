# Data sources and their quirks

Everything is public, unauthenticated HTTP on `docs.unity3d.com`. No API keys, no
scraping of rendered search pages: Unity publishes the same search index its own
docs site uses client-side, which is what this skill indexes.

## URL shapes

| What | URL |
|---|---|
| ScriptReference page | `https://docs.unity3d.com/<line>/Documentation/ScriptReference/<slug>.html` |
| ScriptReference search index | `.../ScriptReference/docdata/index.js` |
| ScriptReference TOC | `.../ScriptReference/docdata/toc.json` |
| Manual page | `https://docs.unity3d.com/<line>/Documentation/Manual/<slug>.html` |
| Manual search index | `.../Manual/docdata/index.js` |
| Package docs page | `https://docs.unity3d.com/Packages/<pkg>@<major.minor>/<href>` |
| Package full-text index | `.../Packages/<pkg>@<major.minor>/index.json` |
| Package symbol map | `.../Packages/<pkg>@<major.minor>/xrefmap.yml` |
| Package registry metadata | `https://packages.unity.com/<pkg>` |

Since late 2026 the ScriptReference and Manual *pages* of the 6000.x lines (and
`latest`) answer with a 301/302 to `https://docs.unity.com/en-us/engine/<line>/...`
(`script-reference/unityengine/rigidbody/addforce`, `manual/<section>/.../<slug>`).
The old URLs stay the stable way in: the redirect maps the slug, the new paths
cannot be derived from it, and `docdata/` plus the package docs still live on
`docs.unity3d.com`. Older lines (2022.3 and before) are not redirected. Pages that
did not exist answer 404 on `docs.unity3d.com` directly, without a redirect.

`<line>` is `major.minor` of the editor version: `6000.3.23f1` -> `6000.3`,
`2022.3.62f2` -> `2022.3`. Verified published: 2020.3 through 6000.4. Dropping the
version segment entirely (`docs.unity3d.com/ScriptReference/...`) serves the latest
line; that is the `latest` fallback when a line has no published docs.

## `docdata/index.js`

A JavaScript file with four top-level assignments. Two shapes are in the wild and
both must be handled:

```
var pages = \n[...]      # ScriptReference: newline between = and the literal
pages=[...]              # Manual: same line
```

| Variable | Content |
|---|---|
| `pages` | `[[slug, displayTitle], ...]` |
| `info` | `[[text, pageIndex], ...]` |
| `common` | stop-word map used by Unity's own search |
| `searchIndex` | inverted index `token -> [pageIndex, ...]` |

Two traps:

- `json.JSONDecoder.raw_decode` does **not** skip leading whitespace, so the regex
  that finds the assignment has to consume the newline after `=`.
- Some summary strings contain raw control characters. `strict=False` is required
  or the whole `info` array fails to decode (this silently produced an API index
  with 35k rows and zero summaries during development).

`info` is **not** shaped the same for the two corpora:

- ScriptReference: one entry per page, the one-line member summary. 6000.3 has
  35,616 pages.
- Manual: many entries per page, one per paragraph or heading. 6000.3 has 3,122
  pages and ~110,800 chunks. Paragraph-level retrieval comes free from this - the
  Manual never needs a page fetch.

`searchIndex` is ignored: it maps to Unity's own ranking, and FTS5 over the same
text gives better control (stop words, rarity, page aggregation).

## `docdata/toc.json`

Nested `{link, title, children}`. Roots are `UnityEngine`, `UnityEditor`, `Unity`.
Inside a namespace the children are kind groups - `Classes`, `Enumerations`,
`Interfaces`, `Attributes`, `Assemblies` - whose leaves are the types. That is the
only source for a type's namespace and kind; member pages inherit both from their
owning type.

## Slug encoding

The slug is not derivable from the display title alone, which is why the index is
consulted first and URL probing is only the fallback:

| Kind | Slug | Title |
|---|---|---|
| type | `AI.NavMeshAgent` | `NavMeshAgent` |
| method | `AI.NavMeshAgent.SetDestination` | `NavMeshAgent.SetDestination` |
| property / field / event | `AI.NavMeshAgent-speed` | `NavMeshAgent.speed` |
| constructor | `AI.NavMeshData-ctor` | `NavMeshData.NavMeshData` |
| operator | `Animations.BoundProperty-operator_eq` | `BoundProperty.operator ==` |
| indexer | `AnimationCurve.Index_operator` | `AnimationCurve.this[int]` |

The namespace prefix in the slug omits the root (`UnityEngine.AI.NavMeshAgent` is
`AI.NavMeshAgent`), so a symbol written with the root has to be tried both ways.

## ScriptReference page markup

Two layouts are live at once, so `unity_docs.parse_api_page` and
`parse_member_tables` dispatch on `indexer.is_new_doc_page` (the page carries
`data-page-description="true"` / `data-code-block="true"`).

### Classic layout (docs.unity3d.com, 2022.3 and older)

- one `<div class="signature-CS sig-block">` per overload; splitting the body on it
  gives one segment per overload, each followed by its own subsections
- `<h2>Declaration</h2>` then the signature text, up to the closing `</div>`
- `<span style="color:red;">Obsolete <message></span>` inside the sig-block is the
  deprecation marker; a `class="message"` div above says only
  "Method group is Obsolete", so the red span is the useful one
- `<h3>Parameters|Returns|Description</h3>`; the description runs on into sibling
  `<div class="subsection">` blocks with no heading, so it ends at the next `<h3>`
- code samples: `<pre class="codeExampleCS">`. They sit *inside* the description
  region and must be removed from it before rendering
- table rows: parameters use `<td class="name lbl">`, member tables on type pages
  use `<td class="lbl">`. Both, or member listings come back empty
- on a type page, every heading below `<h3>Inherited Members</h3>` repeats the
  section names (`Properties`, `Public Methods`, ...), so the body is split there

### docs.unity.com layout (6000.x after the redirect)

A Next.js/MUI page of ~1 MB, nearly all of it sidebar and Next.js payload.
`indexer.slim_page` keeps the canonical link plus `<h1>` .. `<footer>` (scripts,
SVGs and `data-sentry-*` attributes dropped), ~10-100 KB, before it goes into
`page_cache`. It also slims rows cached raw by an older version on read, so no
cache flush is needed.

- the article is split on `<h2>`: `Definition` (Type / Namespace / Assembly) and
  then one `<h2>` per overload, titled like a call: `AddForce(Vector3, ForceMode)`
- the declaration is the first `<pre data-code-block="true">` before the first
  `<h3>` of a segment. Each source line is a `<span class="MuiTypography-code">`
  inside a skeleton span, so lines are joined with newlines, not tag-stripped
- properties, fields and types have no overload `<h2>`: their declaration sits in
  `Definition`; for a type, the description is the page description plus the
  `<h2 id="remarks">` section
- deprecation is a `MuiAlert` admonition ("Warning" + `<strong>Deprecated.</strong>
  ...`) before the declaration, per overload
- subsections are `<h3 id="parameters|returns|remarks|examples">`, suffixed `-1`,
  `-2`, ... for the later overloads
- parameters: `<h4>name</h4>`, then the type as inline code, then the description,
  separated by `<hr/>`. Returns is a two-column table (type, description)
- inline code is `<div data-inline-code="true"><pre><code>x</code></pre></div>`:
  a block element inside a sentence, so it must be flattened before tag stripping
  or the words vanish / the sentence breaks
- type pages: `<h2>Properties|Methods|...</h2>` each with a plain `<table>` of
  `<td>name</td><td>summary</td>`; `<h2 id="inheritance">` holds an
  `Inherited Members` list (`<li>`, names only) and inherited operator tables
- `<link rel="canonical">` is the docs.unity.com URL the tool prints

## Package docs

DocFX output, not Unity's own generator.

- `index.json` is `{href: {href, title, keywords}}` where `keywords` is the whole
  page text. Both manual pages and API pages are in it, so one fetch covers a
  package completely (URP 17.3: ~940 KB).
- `title` reads `Class ScriptableRenderPass | Universal Render Pipeline | 17.0.4`;
  only the part before the first `|` is the page name.
- `xrefmap.yml` maps `uid` / `name` / `fullName` -> `href`. Used to make the page
  that *declares* a symbol outrank the pages that merely inherit from it - a
  full-text match alone ranks subclasses first, because their pages repeat the
  base name in every inherited-member row.
- Package docs are published per `major.minor`, so `17.0.4` -> `17.0`.

### Resolving a package doc version

In order, first one that actually serves `index.json` wins:

1. the version resolved in the project (`Packages/packages-lock.json`, else
   `manifest.json`)
2. the editor line's Manual landing page `Manual/<pkg>.html`, which links to
   `/Packages/<pkg>@<major.minor>/...` - this is the only reliable source for
   editor-bundled packages
3. `https://packages.unity.com/<pkg>` -> `dist-tags.latest`

Step 3 alone is not enough: the registry reports URP `latest` as `10.10.1` because
URP 17.x ships with the editor and is never published there. There is no
`@latest` alias on the docs site (it 404s).

## Cache

`~/.claude/cache/unity-docs/docs.sqlite`, WAL, FTS5 with external-content tables
(`content='api'` etc.) so the indexed text is not stored twice. Override the
location with `UNITY_DOCS_CACHE`. Roughly 38 MB per editor line, most of it the
Manual chunks. Detail HTML pages are cached separately for 14 days; index lines are
rebuilt after 30 days. A build takes a `build-<target>.lock` file in the cache dir,
stale after 15 minutes.
