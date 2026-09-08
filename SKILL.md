---
name: unity-docs
description: "Look up the real Unity API and Manual instead of recalling it. Use WHENEVER Unity code is written, read or reviewed and any detail is not certain: which method or property exists on a type, the exact signature, parameter order, overloads, return type, enum members, whether a member is obsolete or was renamed (FindObjectOfType, Object.Destroy overloads, Input vs Input System), which member to use in this project's editor version, what a UnityEngine/UnityEditor symbol does, and 'how do I X in Unity' questions about the Manual (build settings, physics, lighting, animation, UI Toolkit, addressables, rendering). Also covers package APIs and package manuals - URP, HDRP, Shader Graph, Input System, AI Navigation/NavMesh, Addressables, Netcode, Entities/DOTS, Burst, Cinemachine, Timeline, Localization, Splines, TextMeshPro. Searches a local full-text index of the ScriptReference (~35k API pages), the Manual (~110k paragraphs) and the package docs for the project's Unity version. Do NOT use for bugs in the user's own C# game logic, and not for 'is this a known Unity bug' (that is unity-changelog)."
---

# unity-docs

Unity's API is large, version-dependent and full of renamed members. Recalling it
produces code that compiles in the wrong editor version, calls members that never
existed, or uses a member Unity deprecated two releases ago. This skill answers from
the published documentation of **the project's own editor version**.

## 1. When to look it up

Look it up **before** writing the call, not after the compile error:

- writing or editing any Unity API call whose exact shape is not certain
- "does `X` have a `Y`" / "what is the signature of" / "which overload"
- anything named `Find*`, `Input*`, `*Async`, `SetParent`, `Instantiate`, `Destroy`
  - the classic renames and overload traps live there
- a member that "should exist" but the compiler rejects
- "how do I X in Unity" where X is engine behaviour, not the user's own logic
- reviewing Unity code: check the members before trusting them

Skip it for plain C# logic, the user's own classes, and non-Unity code.

## 2. Commands

```bash
python <skill>/scripts/unity_docs.py <command> [args] [--line 6000.3]
```

The editor version is auto-detected from `ProjectSettings/ProjectVersion.txt` by
walking up from the working directory. Override with `--project <root>`,
`--version 6000.3.23f1` or `--line 6000.3`; with no project it uses the latest docs.

| Command | Use it for |
|---|---|
| `api <Symbol>` | **the default.** Declarations of every overload, parameters, return, obsolete state. `Rigidbody.AddForce`, `Object.FindObjectOfType`, `Vector3.normalized`, or a bare `AddForce` to see every type that declares it |
| `members <Type>` | every member of a type with summaries, grouped. Settles "does this type have that property". `--inherited` adds inherited members, `--filter velocity` narrows, `--kind properties` picks a section |
| `search <query>` | you do not know the symbol name yet. Ranked across API + Manual + indexed packages |
| `manual <query>` | engine behaviour and workflows, paragraph-level hits |
| `pkg <package> [query]` | package docs. Aliases work: `urp`, `hdrp`, `input`, `navigation`, `addressables`, `netcode`, `entities`, `shadergraph`, `cinemachine`, `timeline`, `tmp`, `splines`, `localization` |
| `exists <Symbol> --versions 2021.3,6000.3` | "is this in my version" / "when was it deprecated". Works with no index, one request per version |

Useful flags: `--example` (code sample on `api`), `--full` (no description
truncation), `--max-hits N`, `--format json`, `--all` (lift the member cap).

## 3. Reading the output

- `!! OBSOLETE <message>` - **do not write that member.** The message names the
  replacement; use it, and tell the user what changed.
- `[2/4]` before a declaration means overload 2 of 4. Match the user's argument
  list against the right one instead of the first.
- `ambiguous` with a candidate list means the member name exists on several types -
  pick the type the user actually has and re-run `api` on the full name.
- `not found` means the name is wrong or it is a **package** API. Follow the
  `hint:` line, or run `pkg <package> "<symbol>"`.
- `index ... building in the background` - `api`, `members` and `exists` still
  answered from the docs site. `search` and `manual` need the index; retry once.

## 4. Manual vs package docs

Unity keeps moving whole subjects out of the Manual into package docs. NavMesh,
Input System, URP/HDRP rendering, Addressables and Entities are **not** in the
Manual any more - a weak `manual` result for those is not "undocumented", it is the
wrong corpus. `search` prints a `hint:` when it recognises such a subject; take it.

## 5. Reporting

Quote the declaration verbatim and name the version you checked. Do not paraphrase
a signature. If the documentation contradicts what you were about to write, say so
in one line and use the documented form. A summary line is documentation, not
proof of behaviour: for semantics beyond the signature, read the Description in the
`api` output rather than guessing from the name.

## Notes

- Python 3.9+ stdlib only, no dependencies. Index lives in
  `~/.claude/cache/unity-docs/` (~38 MB per editor line) and refreshes itself
  after 30 days. The first `search` in a new editor version may need one retry
  while the background build runs; `api` and `members` never wait for it.
- Data sources, URL shapes and parsing quirks: `references/sources.md`.
- Query tactics and worked examples: `references/query-guide.md`.
- `unity_docs.py status` shows what is indexed and what is building.
- Answer in the user's language.
