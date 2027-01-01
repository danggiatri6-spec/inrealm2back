# InRealm Scene Pack v1 Specification (`inrealm-scene-pack`)

This document is the authoritative specification for creating, validating, and importing InRealm 3D scene packs (`.zip`). It is written for **creators, tool developers, and AI assistants** (DeepSeek, Claude, ChatGPT, Cursor, etc.).

---

## 1. Archive Structure (`.zip`)

Place `manifest.json` either at the **ZIP root** or inside a **single top-level folder**:

```text
my_scene_pack.zip
├── manifest.json            # REQUIRED — scene metadata & model placements
├── models/                  # GLB assets (paths must match content.models[].asset)
│   ├── terrain.glb
│   ├── tree_01.glb
│   └── rock_01.glb
├── terrain/                 # OPTIONAL — heightmap, splatmap, PBR textures
│   ├── heightmap.png
│   └── splatmap.png
└── water/                   # OPTIONAL — include when ocean/lake/river is enabled
    └── water.json
```

### Path Rules
- Always use **forward slashes (`/`)**.
- Never use leading slashes (`/models/a.glb` ❌ → `models/a.glb` ✅) or parent traversals (`..`).
- Avoid spaces and non-ASCII characters in filenames.
- During ZIP import, the backend automatically skips: `manifest.json`, `assets.json`, `readme_import.txt`, `readme.txt`, `readme.md`. All other files (`.glb`, `.png`, `.jpg`, `water/water.json`, etc.) are uploaded as scene assets.
- Ignore macOS junk (`__MACOSX/`, `.DS_Store`).

---

## 2. `manifest.json` Required Schema

```json
{
  "format": "inrealm-scene-pack",
  "formatVersion": 1,
  "scene": {
    "id": "scene_demo_001",
    "title": "Demo Island"
  },
  "ground_type": "ocean",
  "ocean_enabled": true,
  "capabilities": {
    "sky": true,
    "ocean": true,
    "lake": false,
    "river": false,
    "season": true,
    "wind": true,
    "foliage_scale": true
  },
  "content": {
    "models": [
      {
        "id": "terrain_main",
        "name": "terrain",
        "asset": "models/terrain.glb",
        "position": [0.0, 0.0, 0.0],
        "rotation": [0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0]
      },
      {
        "id": "tree_01_001",
        "name": "tree_01",
        "asset": "models/tree_01.glb",
        "position": [12.5, 0.0, -8.2],
        "rotation": [0.0, 45.0, 0.0],
        "scale": [1.0, 1.0, 1.0]
      }
    ]
  }
}
```

### Field Reference

| Field | Type | Required | Description |
|---|---|---|---|
| `format` | string | Yes | Must be `"inrealm-scene-pack"`. |
| `formatVersion` | integer | Yes | Must be `1`. |
| `scene.id` | string | Yes | Stable unique scene identifier (ASCII slug, e.g. `"scene_carmel"`). |
| `scene.title` | string | Yes | Human-readable display title. |
| `ground_type` | string | Recommended | `"ocean"` (uses InRealm 4-Cascade FFT Ultra-Water / Glass Sea) or `"land_only"`. |
| `ocean_enabled` | boolean | Recommended | `true` when `ground_type == "ocean"`, else `false`. |
| `capabilities` | object | Recommended | Controls which tabs appear in the Viewer `Setting` panel: `sky`, `ocean`, `lake`, `river`, `season`, `wind`, `foliage_scale`. |
| `content.models` | array | **Yes** | **Core placement array.** Backend model count, ZIP export pruning, and Viewer loading all read this list. |

### `content.models[]` Item Fields

| Field | Type | Required | Description |
|---|---|---|---|
| `id` | string | Yes | Unique instance ID within the scene. |
| `name` | string | Recommended | Human-readable label shown in Scene Builder. |
| `asset` | string | Yes | Relative path to `.glb` inside the ZIP (e.g. `"models/tree_01.glb"`). Multiple instances can share the same `asset` path for instancing. |
| `position` | number[3] | Yes | `[x, y, z]` in meters (local scene space relative to parcel anchor). |
| `rotation` | number[3] | Yes | `[rx, ry, rz]` Euler angles in **degrees**. |
| `scale` | number[3] | Yes | `[sx, sy, sz]` scale multiplier (`[1, 1, 1]` default). |

---

## 3. 3D Asset & Coordinate Guidelines

- **Format**: Binary glTF 2.0 (`.glb`) with textures **embedded** inside the `.glb`.
- **Up Axis**: **Y-up**, right-handed (Blender default glTF export `+Y Up`).
- **Units**: `1 unit = 1 meter`.
- **Instancing (Strongly Recommended)**:
  - Split terrain, trees, shrubs, and rocks into separate `.glb` files.
  - Reuse the same `.glb` across many entries in `content.models` instead of duplicating mesh geometry. This keeps ZIP size small and enables GPU instancing, wind sway, foliage scaling, and seasonal tinting in the Viewer.
- **Suggested Limits**:
  - Single `.glb`: ideally `< 15 MB`.
  - Entire scene `.zip`: ideally `< 80 MB`.
  - Private plant pack scenes: total instances `< 60`, large trees `< 20`.

---

## 4. Optional `water/water.json`

When `ocean` / `lake` / `river` is enabled, you may include `water/water.json`:

```json
{
  "type": "ocean",
  "level": 0.0,
  "elevation": 0.0,
  "bounds": {
    "minX": -256.0,
    "maxX": 256.0,
    "minZ": -256.0,
    "maxZ": 256.0
  },
  "color": {
    "deep": "#0b2a42",
    "shallow": "#1d5e6e",
    "foam": "#e8f0f2"
  },
  "waves": {
    "amplitude": 0.36,
    "frequency": 0.085,
    "speed": 0.85,
    "direction": [0.12, -0.99]
  },
  "shoreFoamDepth": 1.8
}
```

---

## 5. Common Mistakes (Checklist for AI & Humans)

1. **Missing `content.models`**: Putting `"terrain": "terrain/terrain.glb"` at the top level of `manifest.json` (or leaving `models: []` empty) causes the backend to report **`0 个 GLB (空)`** and the Viewer to load nothing. Every GLB you want rendered **must** have an entry in `content.models`.
2. **Absolute or Windows paths**: Never use `C:\...`, backslashes `\`, or leading `/`.
3. **Missing `.glb` file**: Every `asset` path referenced in `content.models` must exist at the exact same relative path inside the ZIP.
4. **Duplicated geometry instead of instancing**: Repeating 100 identical trees inside one giant GLB makes downloads huge; export 1 `tree_01.glb` and place 100 entries in `content.models`.
5. **Wrong rotation units**: `rotation` is in **degrees**, not radians.
6. **External texture paths**: Always embed textures into `.glb` (avoid external `.bin` or absolute texture URLs).

---

## 6. Ways to Create an InRealm Scene

1. **Zero-code (End Users)**: Open `InRealm Controls` → **`私人植物布景`** (`Private Scene`) and place built-in plant pack items directly in-world.
2. **Visual Editor (Creators)**: Press `Ctrl+Alt+B` (or `/inrealm builder`) to open **`InRealm Scene Builder`**, import local `.glb` files, transform with the 3D gizmo, and save/upload directly. The Viewer generates a valid `inrealm-scene-pack v1` manifest automatically.
3. **Offline ZIP Pipeline (Teams / AI Generators)**: Export `.glb` assets from Blender/DCC tools, generate `manifest.json` following this spec, zip it, and upload via the admin portal (`https://inrealm.cc/admin?tab=scene`).
