# Query guide

## Pick the command from what you already know

| You know | Command |
|---|---|
| the full symbol | `api Rigidbody.AddForce` |
| only the member name | `api AddForce` - lists every type that declares it |
| only the type | `members Rigidbody --filter velocity` |
| neither, just the subject | `search "apply force to a rigidbody"` |
| that it is engine behaviour, not an API | `manual "rigidbody interpolation"` |
| that it is a package subject | `pkg urp "custom render pass"` |
| that it is a version question | `exists Object.FindObjectOfType --versions 2021.3,6000.3` |

One call per question. `api` and `members` are exact lookups - there is nothing to
iterate. For `search`, if the first call misses, change the *words*, not the flags.

## Writing a good query

**Use the vocabulary of the docs, not of the user's codebase.** Unity documents
`linearVelocity`, `SetDestination`, `renderPassEvent`. The user's `PlayerMover` and
`_moveSpeed` are not in any index - drop them.

**Symbol-shaped queries go through `api`.** `search Rigidbody.AddForce` works, but
`api Rigidbody.AddForce` gives the signature, which is what the answer needs.

**Natural-language queries: keep the rare word.** The Manual search orders the
query's tokens by rarity and keeps the rarest mandatory, so `bake navmesh runtime`
is answered by NavMesh pages while `how do I bake at runtime` is answered by
lighting pages. Put the discriminating noun in.

**CamelCase splits automatically.** `set destination` finds `SetDestination`; the
index stores both the symbol and its split words.

**Wrong casing is fine.** Symbol lookup is case-insensitive and the output shows
the correct casing - useful on its own when the user wrote `addforce`.

## Worked examples

Signature and overloads, with the code sample:

```bash
python <skill>/scripts/unity_docs.py api Physics.Raycast --example
```

"Does `Rigidbody` still have `velocity`?" - in Unity 6 it is gone, not deprecated:
`api` reports `not found` and lists `Rigidbody.linearVelocity` under the closest
names. A `not found` on a member the user is already calling is itself the answer.

```bash
python <skill>/scripts/unity_docs.py api Rigidbody.velocity --line 6000.3
python <skill>/scripts/unity_docs.py members Rigidbody --filter velocity
```

"Does this component have `transform`?" - inherited members are where recall fails:

```bash
python <skill>/scripts/unity_docs.py members Rigidbody --inherited --filter transform
```

Deprecation across versions, no index needed:

```bash
python <skill>/scripts/unity_docs.py exists Object.FindObjectOfType --versions 2021.3,2022.3,6000.3
```

A subject Unity moved out of the Manual:

```bash
python <skill>/scripts/unity_docs.py search "bake navmesh at runtime"      # weak, prints a hint
python <skill>/scripts/unity_docs.py pkg navigation "bake navmesh at runtime"
```

Editor scripting - `UnityEditor` is in the same index:

```bash
python <skill>/scripts/unity_docs.py members EditorWindow --filter focus
python <skill>/scripts/unity_docs.py api AssetDatabase.SaveAssets
```

## Cross-version work

`--line` and `--version` are per call, so two calls compare two editor versions:

```bash
python <skill>/scripts/unity_docs.py api Object.FindObjectOfType --line 2021.3
python <skill>/scripts/unity_docs.py api Object.FindObjectOfType --line 6000.3
```

Each additional line costs one background index build (~38 MB). `exists` avoids
that entirely when the question is only "is it there" - prefer it for sweeps.

## Output control

- `--max-hits N` - default 6. Lower it when the answer needs one hit, raise it when
  surveying an area.
- `--full` - no truncation of descriptions or Manual paragraphs. Use when the
  semantics matter, not just the shape.
- `--example` - the C# sample from the page. Off by default; the output says when
  one exists.
- `--format json` - for post-processing. Same data, stable keys.
- `--no-build` - never start a background build. Use in a sandbox or when offline
  behaviour must be predictable.

## What this skill cannot answer

- runtime behaviour that the documentation does not state
- whether something is a Unity **bug** - that is `unity-changelog`
- third-party Asset Store APIs, and packages with no published docs
- source-only details: the docs give the signature and the description, not the
  implementation
