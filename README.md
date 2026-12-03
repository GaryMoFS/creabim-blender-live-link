# CreaBIM Live Link for Blender

A Blender add-on (tested on **Blender 5.3.0**) that imports and live-links `.creabim` SQLite BIM projects into Blender while retaining full CreaBIM element metadata and preparing clean, separable materials and watertight solids for rendering (including **D5 Render** via D5 LiveSync).

## Features

- **Direct `.creabim` SQLite + `creabim-cli.exe` sync:**
  - Imports 3D geometry via `creabim-cli.exe glb` with `creabim_id` tracking so updates modify existing Blender objects in place.
  - Reads the `.creabim` SQLite database directly to retain all element metadata (`creabim_data`, `creabim_kind_db`, `creabim_ord`) as Custom Properties on objects and project-wide elements (`Levels`, `Grids`, `Materials`, `Assemblies`, `ElementTypes`, `Views`, `Viewports`, `Sheets`, `Dimensions`, `Tags`) on the Scene.
- **Live Link (Auto-Reload):** Watches both `.creabim` and `.creabim-wal` for changes and pauses automatically if D5 LiveSync is mid-sync.
- **Separable Openings & Curtain Walls:** Splits windows (`Frame` / `Glass`), doors (`Frame` / `Leaf` / `Hardware`), and curtain walls (`Mullions` / `Glass`).
- **Watertight Solids & Assembly Layer Materials (with IfcOpenShell / Bonsai):**
  - Uses `creabim-cli.exe ifc` + `ifcopenshell` (auto-detected from Blender's Bonsai extension) to replace non-manifold `.glb` walls, slabs, roofs, and ceilings with watertight closed solids for clean section cuts (e.g. D5 Section Cube).
  - Assigns distinct `CreaBIM_*` materials per assembly face (`Exterior` / `Interior` / `Core` on walls; `Top` / `Bottom` / `Edge` on roofs and slabs) and splits multi-material IFC furniture/fixtures by material.
- **Level Collections & Material Preservation:** Organizes objects into `CreaBIM - <Level>` collections and preserves custom Blender material overrides when slot counts match.

## Requirements

- **Blender** 4.0+ (tested on **Blender 5.3.0**)
- **CreaBIM** (`creabim-cli.exe` installed)
- **Optional (recommended):** [Bonsai](https://bonsaibim.org/) (`ifcopenshell`) for multi-material IFC splitting and watertight wall/slab/roof solids.

## Installation

1. Download `creabim_live_link.py`.
2. In Blender, go to **Edit → Preferences → Add-ons**.
3. Click **Install from Disk...** (top-right dropdown) and select `creabim_live_link.py`.
4. Enable **Import-Export: CreaBIM Live Link**.

## Usage

- Open the **3D Viewport** sidebar (`N`) → **CreaBIM** tab (or use **File → Import → CreaBIM (.creabim)**).
- Select your `.creabim` file and `creabim-cli.exe` path, then click **Sync CreaBIM Now**.
- If using **D5 Link**, stop D5 Link before syncing CreaBIM, then start D5 Link once the sync completes.

## Companion: D5 UV helper (`bonsai_d5_uv_helper.py`)

Imported CreaBIM meshes have no UV maps, which D5 needs for displacement and textured materials. This small separate add-on
(install the same way) adds **D5 → IFC UV Helper → Fix UVs & Sync to D5** to the 3D Viewport sidebar. It cube-projects
every visible mesh, then triggers D5 sync if the D5 add-on is present. Run it after a CreaBIM sync, before D5 LiveSync.
