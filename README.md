# unity-docs

A Claude Code skill that stops the model from recalling the Unity API and makes it read
the real one instead:

> **Does this member exist, in this project's editor version, with this signature - and is
> it still the one to use?**

Unity's API is large, version-dependent and full of renamed members. Recalled code compiles
against the wrong editor version, calls members that never existed, or uses something Unity
deprecated two releases ago. This skill answers from the published documentation of the
project's own version.

```
$ python scripts/unity_docs.py api Object.FindObjectOfType --line 6000.3
docs 6000.3 | method, UnityEngine, class Object

Object.FindObjectOfType
https://docs.unity.com/en-us/engine/6000.3/script-reference/unityengine/object/findobjectoftype

!! OBSOLETE  Object.FindObjectOfType has been deprecated. Use Object.FindFirstObjectByType
             instead or if finding any instance is acceptable the faster Object.FindAnyObjectByType.

[1/4]
  public static T FindObjectOfType<T>() where T : Object
...
```

```
$ python scripts/unity_docs.py exists Rigidbody.velocity --versions 2021.3,2022.3,6000.3
Rigidbody.velocity
  2021.3     present
  2022.3     present
  6000.3     MISSING
```

## Install

```powershell
.\install.ps1                 # -> ~/.claude/skills/unity-docs
.\install.ps1 -WhatIf         # dry run
python scripts\indexer.py build 6000.3   # optional: warm the index up front (~40 s)
```

Requirements: Python 3.9+ with stdlib `sqlite3` built with FTS5 (checked by the installer).
No pip packages, no config.

## Update

The installed skill is a copy, so updating means pulling the repo and installing again.
From your clone:

```powershell
git pull origin main
.\install.ps1 -Force          # overwrite without asking
# project-scoped install: pass the same target as before
.\install.ps1 -Force -Target D:\game\.claude\skills\unity-docs
```

- No restart needed when only `scripts/` changed: they are loaded fresh on every call.
  If `SKILL.md` changed, start a new Claude Code session so it picks up the new version.
- Keep the cache (`~/.claude/cache/unity-docs`). The index and the cached pages stay
  valid across updates unless the release notes say otherwise; a schema change rebuilds
  the index automatically.
- Check it worked:

```powershell
python "$HOME\.claude\skills\unity-docs\scripts\unity_docs.py" api Rigidbody.AddForce --line 6000.3
```

## How it works

Unity publishes the same search index its own docs site uses client-side. That is what this
skill indexes - no HTML scraping of rendered search pages, no API keys.

| | |
|---|---|
| **ScriptReference** | `docdata/index.js` per editor line: `[[slug, title], ...]` plus a one-line summary per page. 6000.3 has **35,616** API pages, `UnityEditor` included. |
| **Manual** | `docdata/index.js` carries the **full page text**, chunked per paragraph: 3,122 pages and **110,803** chunks on 6000.3. Paragraph-level retrieval comes free; the Manual never needs a page fetch. |
| **Package docs** | DocFX `index.json` per package (`@major.minor`) holds the full text of every manual and API page, and `xrefmap.yml` maps each symbol to its page. |
| **Detail pages** | Fetched only for `api` and `members`, then cached: declarations per overload, parameter tables, returns, obsolete markers, code samples. |

Everything network-bound happens in a **build**, never in a query:

```
build (once per editor line, ~40 s, background)  ->  SQLite FTS5 index  ->  query (~30 ms)
```

- The index lives in `~/.claude/cache/unity-docs/docs.sqlite` (~38 MB per editor line) and
  refreshes itself after 30 days. FTS5 external-content tables keep the text from being
  stored twice.
- A **cold cache never blocks a lookup**: `api`, `members` and `exists` derive the page URL
  from the symbol and answer straight off the docs site, so call #1 is already useful. Only
  `search` and `manual` need the index.
- An explicit `--line` **suppresses** the background build, so a cross-version sweep does
  not leave a 38 MB index behind per version it touched.
- Ranking is tuned against the failure modes of a plain FTS match:
  - Manual tokens are ordered by **rarity** and the rarest stays mandatory as the query is
    relaxed - `bake navmesh at runtime` reaches NavMesh pages instead of lightmap pages.
  - Scoring is **per page**, not per paragraph: a page that keeps matching across several
    paragraphs beats one dense sentence.
  - CamelCase is split at index time, so `set destination` finds `SetDestination`.
  - A symbol whose own name is a **distinctive** query token is pulled in even when the
    summary lacks the other words - that is how `instantiate prefab at position` reaches
    `Object.Instantiate`. Common member names like `position` are excluded from that path.
  - For packages, an `xrefmap` hit outranks full-text: the page that *declares*
    `ScriptableRenderPass` wins over the dozen subclasses that repeat the name in every
    inherited-member row.

## Commands

| Command | Answers |
|---|---|
| `api <Symbol>` | every overload declaration, parameters, return, obsolete state, description |
| `members <Type>` | every member grouped by section, with summaries; `--inherited` for the base classes |
| `search <query>` | ranked across ScriptReference + Manual + indexed packages |
| `manual <query>` | engine behaviour and workflows, paragraph-level |
| `pkg <package> [query]` | package docs, version resolved from the project or the editor line |
| `exists <Symbol>` | which editor lines publish the symbol, and whether it is obsolete |

```
unity_docs.py api     <Symbol>  [--example] [--full] [--format text|json]
unity_docs.py members <Type>    [--inherited] [--filter s] [--kind properties] [--all]
unity_docs.py search  <query>   [--scope api|manual|pkg|all] [--max-hits 6]
unity_docs.py manual  <query>   [--full] [--max-hits 6]
unity_docs.py pkg     <pkg>     [query] [--pkg-version 17.3]
unity_docs.py exists  <Symbol>  [--versions 2021.3,6000.3] [--fast]
unity_docs.py status

common: [--project P | --version 6000.3.23f1 | --line 6000.3] [--no-build] [--format json]
```

The editor version is auto-detected from `ProjectSettings/ProjectVersion.txt` by walking up
from the working directory; package versions come from `Packages/packages-lock.json`.
`UNITY_DOCS_CACHE` overrides the index location (used by the tests).

Package aliases: `urp`, `hdrp`, `srp`, `input`, `navigation`, `addressables`, `netcode`,
`entities`, `burst`, `shadergraph`, `cinemachine`, `timeline`, `tmp`, `splines`,
`localization`, `mathematics`, `collections`.

## Manual vs package docs

Unity keeps moving whole subjects out of the Manual into package docs. NavMesh, Input
System, URP/HDRP rendering, Addressables and Entities are not in the Manual any more, so a
weak `manual` result for those is not "undocumented", it is the wrong corpus. `search`
recognises such subjects and prints a `hint:` naming the package to query instead.

## Layout

```
SKILL.md                     trigger + workflow Claude follows
references/sources.md        endpoints, index formats, markup quirks, version resolution
references/query-guide.md    which command to use, query tactics, worked examples
scripts/indexer.py           fetching, docdata/DocFX parsing, SQLite FTS5 index, background build
scripts/unity_docs.py        CLI, ranking, ScriptReference page parser, output
tests/smoke.ps1              62 end-to-end assertions against real published Unity data
tests/fixtures/FakeProject   minimal Unity project (ProjectVersion.txt + packages-lock.json)
```

## Tests

```powershell
tests/smoke.ps1              # full run, needs network (62 assertions, ~2 min)
tests/smoke.ps1 -Keep        # same, but keeps the test index
tests/smoke.ps1 -Offline     # re-check the logic without network (needs a -Keep run first)
```

Assertions are pinned to verified public facts - `Rigidbody.AddForce(Vector3, ForceMode)` is
the first overload on 6000.3, `Object.FindObjectOfType` is obsolete there and names
`FindFirstObjectByType`, `Rigidbody.velocity` exists on 2022.3 and is gone on 6000.3 - so a
failure means the skill regressed or Unity changed something worth knowing about. The test
uses its own index under `%TEMP%`, never the developer's cache.

## Gotchas worth knowing

**`json.JSONDecoder.raw_decode` does not skip leading whitespace.** The ScriptReference
`index.js` writes `var pages =` and then a newline before the literal, the Manual writes
`pages=[...]` on one line. Miss the newline and only one of the two corpora parses.

**Unity ships raw control characters inside those JSON strings.** Without `strict=False` the
entire `info` array fails to decode. During development this silently produced an API index
with 35k rows and **zero summaries** - it looked like a working index until the summaries
were checked.

**The package registry does not know the version of a bundled package.**
`packages.unity.com/com.unity.render-pipelines.universal` reports `dist-tags.latest` as
`10.10.1`, because URP 17.x ships with the editor and is never published there. There is no
`@latest` alias on the docs site either (it 404s). The reliable source is the editor line's
own Manual landing page `Manual/<pkg>.html`, which links to
`/Packages/<pkg>@<major.minor>/...`.

**Two table markups.** Parameter rows use `<td class="name lbl">`, member rows on type pages
use `<td class="lbl">`. Handle only the first and every member listing comes back empty.

More of these in `references/sources.md`.
