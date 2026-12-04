bl_info = {
    "name": "CreaBIM Live Link",
    "author": "CreaBIM Bridge",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar (N) > CreaBIM | File > Import > CreaBIM (.creabim)",
    "description": "Import and live-link .creabim SQLite BIM projects into Blender while retaining all CreaBIM element metadata",
    "category": "Import-Export",
}

import glob
import json
import multiprocessing
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import bmesh
import bpy
from mathutils import Matrix, Vector
from bpy.props import BoolProperty, FloatProperty, StringProperty
from bpy_extras.io_utils import ImportHelper


COLLECTION_ROOT_NAME = "CreaBIM"
_TIMER_RUNNING = False
_LAST_MTIME = None


def _default_cli_path():
    """Find creabim-cli.exe in common locations."""
    candidates = [
        os.path.join(os.path.dirname(__file__), "creabim-cli.exe"),
        r"C:\Users\garym\AppData\Local\Programs\CreaBIM\creabim-cli.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\CreaBIM\creabim-cli.exe"),
        shutil.which("creabim-cli") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return r"C:\Users\garym\AppData\Local\Programs\CreaBIM\creabim-cli.exe"


def _get_or_create_collection(name, parent=None):
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        if parent is None:
            bpy.context.scene.collection.children.link(col)
        else:
            parent.children.link(col)
    elif parent is not None and col.name not in parent.children:
        parent.children.link(col)
    return col


def _move_object_to_collection(obj, target_col):
    for col in list(obj.users_collection):
        col.objects.unlink(obj)
    target_col.objects.link(obj)


def _read_creabim_sqlite(creabim_path):
    """Read meta and all elements from a .creabim SQLite file without locking it."""
    abs_path = bpy.path.abspath(creabim_path)
    uri = f"file:{abs_path}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.OperationalError:
        con = sqlite3.connect(abs_path, timeout=2.0)

    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        rows = con.execute(
            "SELECT id, ord, kind, name, data FROM elements ORDER BY ord"
        ).fetchall()
    finally:
        con.close()

    elements_by_id = {}
    levels_by_id = {}
    materials_by_id = {}
    assemblies_by_id = {}
    types_by_id = {}
    non_3d_by_kind = {}

    for elem_id, ord_num, kind, name, data_str in rows:
        try:
            parsed = json.loads(data_str)
        except Exception:
            parsed = {}

        elements_by_id[elem_id] = {
            "id": elem_id,
            "ord": ord_num,
            "kind": kind,
            "name": name,
            "data_str": data_str,
            "parsed": parsed,
        }

        if kind == "Level":
            levels_by_id[elem_id] = name
        elif kind == "Material":
            mat_payload = parsed.get("kind", {}).get("Material", {})
            materials_by_id[elem_id] = {
                "name": name,
                "color": mat_payload.get("color", [0.7, 0.7, 0.7]),
                "category": mat_payload.get("category", ""),
            }
        elif kind == "Assembly":
            asm_payload = parsed.get("kind", {}).get("Assembly", {})
            assemblies_by_id[elem_id] = asm_payload
        elif kind == "ElementType":
            types_by_id[elem_id] = parsed

        # Store non-mesh / project-wide BIM data by kind so nothing is lost
        if kind in ("Level", "Grid", "Material", "Assembly", "ElementType", "View", "Viewport", "Sheet", "Dimension", "Tag"):
            non_3d_by_kind.setdefault(kind, []).append(
                {"id": elem_id, "ord": ord_num, "name": name, "data": parsed}
            )

    return meta, elements_by_id, levels_by_id, materials_by_id, assemblies_by_id, types_by_id, non_3d_by_kind


def _resolve_level_name(elem_info, elements_by_id, levels_by_id):
    """Find the Level name for an element (direct level ref or via host wall)."""
    if not elem_info:
        return "Unassigned"
    parsed = elem_info.get("parsed", {})
    kind_obj = parsed.get("kind", {})
    if not isinstance(kind_obj, dict):
        return "Unassigned"

    for _, payload in kind_obj.items():
        if not isinstance(payload, dict):
            continue
        lvl_id = payload.get("level")
        if lvl_id and lvl_id in levels_by_id:
            return levels_by_id[lvl_id]
        host_id = payload.get("host")
        if host_id and host_id in elements_by_id:
            return _resolve_level_name(elements_by_id[host_id], elements_by_id, levels_by_id)
    return "Unassigned"


def _get_or_create_opening_material(part_key):
    """Create or reuse clean default materials for split window/door parts."""
    specs = {
        "window_frame": ("CreaBIM_Window_Frame", (0.12, 0.13, 0.14, 1.0), 0.25, 0.45, 0.0),
        "window_glass": ("CreaBIM_Window_Glass", (0.85, 0.93, 0.96, 1.0), 0.0, 0.04, 1.0),
        "curtain_mullions": ("CreaBIM_Curtain_Mullion", (0.10, 0.11, 0.12, 1.0), 0.70, 0.35, 0.0),
        "curtain_glass": ("CreaBIM_Window_Glass", (0.85, 0.93, 0.96, 1.0), 0.0, 0.04, 1.0),
        "door_frame": ("CreaBIM_Door_Frame", (0.16, 0.14, 0.12, 1.0), 0.0, 0.55, 0.0),
        "door_leaf": ("CreaBIM_Door_Leaf", (0.35, 0.20, 0.10, 1.0), 0.0, 0.45, 0.0),
        "door_hardware": ("CreaBIM_Door_Hardware", (0.72, 0.73, 0.75, 1.0), 0.95, 0.25, 0.0),
    }
    mat_name, color, metallic, roughness, transmission = specs[part_key]
    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(name=mat_name)
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            bsdf.inputs["Base Color"].default_value = color
            bsdf.inputs["Metallic"].default_value = metallic
            bsdf.inputs["Roughness"].default_value = roughness
            if "Transmission Weight" in bsdf.inputs:
                bsdf.inputs["Transmission Weight"].default_value = transmission
            elif "Transmission" in bsdf.inputs:
                bsdf.inputs["Transmission"].default_value = transmission
            if "IOR" in bsdf.inputs:
                bsdf.inputs["IOR"].default_value = 1.52
        mat.diffuse_color = (color[0], color[1], color[2], 0.35 if transmission > 0.5 else 1.0)
    return mat


def _classify_opening_islands(mesh, kind):
    """Group disconnected mesh islands of a window/door into semantic parts."""
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    visited = set()
    parts = {}

    for v in bm.verts:
        if v.index in visited:
            continue
        stack = [v]
        comp_verts = []
        while stack:
            cur = stack.pop()
            if cur.index in visited:
                continue
            visited.add(cur.index)
            comp_verts.append(cur)
            for e in cur.link_edges:
                other = e.other_vert(cur)
                if other.index not in visited:
                    stack.append(other)

        xs = [c.co.x for c in comp_verts]
        ys = [c.co.y for c in comp_verts]
        zs = [c.co.z for c in comp_verts]
        dims = sorted([max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)])

        if kind in ("window", "curtain"):
            is_glass = (
                len(comp_verts) <= 12
                and dims[0] <= 0.04
                and dims[1] >= 0.12
                and dims[2] >= 0.12
            )
            if kind == "curtain":
                subpart = "glass" if is_glass else "mullions"
            else:
                subpart = "glass" if is_glass else "frame"
        else:  # door
            if len(comp_verts) >= 16:
                subpart = "frame"
            elif dims[2] < 0.35:
                subpart = "hardware"
            else:
                subpart = "leaf"

        comp_set = set(comp_verts)
        part_faces = {
            f.index for f in bm.faces if all(fv in comp_set for fv in f.verts)
        }
        parts.setdefault(subpart, set()).update(part_faces)

    bm.free()
    return parts


def _build_subpart_mesh(src_mesh, keep_face_indices, name, mat):
    """Create a new Mesh datablock containing only keep_face_indices."""
    bm = bmesh.new()
    bm.from_mesh(src_mesh)
    bm.faces.ensure_lookup_table()
    to_del = [f for f in bm.faces if f.index not in keep_face_indices]
    if to_del:
        bmesh.ops.delete(bm, geom=to_del, context="FACES")
    new_mesh = bpy.data.meshes.new(name)
    bm.to_mesh(new_mesh)
    bm.free()
    new_mesh.materials.clear()
    new_mesh.materials.append(mat)
    return new_mesh


def _should_preserve_slots(target_obj, new_mesh, preserve_materials):
    """Preserve Blender material overrides only when slot counts match and aren't generic glb placeholders."""
    if not preserve_materials or len(target_obj.material_slots) == 0:
        return False
    if len(target_obj.material_slots) != len(new_mesh.materials):
        return False
    generic_prefixes = ("Wall", "Mass", "Glass", "Door", "Material")
    for slot in target_obj.material_slots:
        if slot.material is None:
            return False
        base = slot.material.name.split(".")[0]
        if base in generic_prefixes:
            return False
    return True


def _sync_single_object(
    cid,
    subpart,
    desired_name,
    new_mesh,
    matrix_world,
    target_col,
    existing_by_key,
    preserve_materials,
    elem_info,
    creabim_kind,
    ifc_class,
):
    """Create or update one Blender object keyed by (creabim_id, creabim_subpart)."""
    key = (cid, subpart)
    if cid and key in existing_by_key:
        target_obj = existing_by_key[key]
        old_mesh = target_obj.data
        if _should_preserve_slots(target_obj, new_mesh, preserve_materials):
            saved_mats = [slot.material for slot in target_obj.material_slots]
            target_obj.data = new_mesh
            target_obj.data.materials.clear()
            for mat in saved_mats:
                target_obj.data.materials.append(mat)
        else:
            target_obj.data = new_mesh
        target_obj.matrix_world = matrix_world.copy()
        _move_object_to_collection(target_obj, target_col)
        target_obj.name = desired_name
        target_obj.data.update()
        target_obj.update_tag()
        if old_mesh and old_mesh.users == 0:
            bpy.data.meshes.remove(old_mesh)
        is_new = False
    else:
        target_obj = bpy.data.objects.new(desired_name, new_mesh)
        target_obj.matrix_world = matrix_world.copy()
        target_col.objects.link(target_obj)
        is_new = True

    if cid:
        target_obj["creabim_id"] = cid
    if subpart:
        target_obj["creabim_subpart"] = subpart
    elif "creabim_subpart" in target_obj:
        del target_obj["creabim_subpart"]
    if creabim_kind:
        target_obj["creabim_kind"] = creabim_kind
    if ifc_class:
        target_obj["ifc_class"] = ifc_class
    if elem_info:
        target_obj["creabim_kind_db"] = elem_info["kind"]
        target_obj["creabim_ord"] = elem_info["ord"]
        target_obj["creabim_data"] = elem_info["data_str"]

    return key, is_new


def _try_import_ifcopenshell():
    """Import ifcopenshell from Blender's environment or Bonsai's extension site-packages."""
    try:
        import ifcopenshell
        import ifcopenshell.geom
        return ifcopenshell, ifcopenshell.geom
    except ImportError:
        pass

    ext_root = bpy.utils.user_resource("EXTENSIONS")
    if ext_root:
        for sp in glob.glob(os.path.join(ext_root, ".local", "lib", "python*", "site-packages")):
            if os.path.isdir(sp) and sp not in sys.path:
                sys.path.insert(0, sp)
    try:
        import ifcopenshell
        import ifcopenshell.geom
        return ifcopenshell, ifcopenshell.geom
    except ImportError:
        return None, None


def _get_or_create_ifc_material(ifc_mat):
    """Create or reuse a Blender material from an IfcOpenShell surface style."""
    mat_name = f"CreaBIM_{ifc_mat.name}"
    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(name=mat_name)
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf and getattr(ifc_mat, "diffuse", None):
            r = float(ifc_mat.diffuse.r())
            g = float(ifc_mat.diffuse.g())
            b = float(ifc_mat.diffuse.b())
            trans = float(getattr(ifc_mat, "transparency", 0.0) or 0.0)
            bsdf.inputs["Base Color"].default_value = (r, g, b, 1.0)
            if trans > 0.01:
                if "Transmission Weight" in bsdf.inputs:
                    bsdf.inputs["Transmission Weight"].default_value = trans
                elif "Transmission" in bsdf.inputs:
                    bsdf.inputs["Transmission"].default_value = trans
                bsdf.inputs["Roughness"].default_value = 0.05
            mat.diffuse_color = (r, g, b, max(0.25, 1.0 - trans))
    return mat


def _load_ifc_shapes(cli_path, creabim_path, tmp_dir):
    """Export IFC via creabim-cli and extract multi-material + watertight solid shapes keyed by name."""
    ifcopenshell, ifc_geom = _try_import_ifcopenshell()
    if ifcopenshell is None:
        return {}

    tmp_ifc = os.path.join(tmp_dir, "model.ifc")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [cli_path, "ifc", creabim_path, tmp_ifc],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
        timeout=120,
    )
    if proc.returncode != 0 or not os.path.isfile(tmp_ifc):
        return {}

    ifc = ifcopenshell.open(tmp_ifc)
    geom_settings = ifc_geom.settings()
    geom_settings.set(geom_settings.USE_WORLD_COORDS, True)
    it = ifc_geom.iterator(geom_settings, ifc, multiprocessing.cpu_count())

    solid_types = {"IfcWall", "IfcWallStandardCase", "IfcSlab", "IfcRoof", "IfcCovering"}
    by_name = {}
    if it.initialize():
        while True:
            shape = it.get()
            g = shape.geometry
            elem = ifc.by_guid(shape.guid)
            etype = elem.is_a() if elem else ""
            if len(g.materials) > 1 or etype in solid_types:
                name = getattr(elem, "Name", None) or ""
                verts = g.verts
                xs = verts[0::3]
                ys = verts[1::3]
                zs = verts[2::3]
                if xs:
                    center = Vector((
                        (min(xs) + max(xs)) * 0.5,
                        (min(ys) + max(ys)) * 0.5,
                        (min(zs) + max(zs)) * 0.5,
                    ))
                    by_name.setdefault(name, []).append({
                        "center": center,
                        "verts": list(verts),
                        "faces": list(g.faces),
                        "material_ids": list(g.material_ids),
                        "materials": list(g.materials),
                        "multi_mat": len(g.materials) > 1,
                        "used": False,
                    })
            if not it.next():
                break
    return by_name


def _build_watertight_mesh_from_ifc(ifc_shape, mesh_name):
    """Build a welded, outward-normal watertight Blender Mesh from an IFC shape."""
    verts_flat = ifc_shape["verts"]
    faces_flat = ifc_shape["faces"]

    bm = bmesh.new()
    bm_verts = [
        bm.verts.new((verts_flat[i], verts_flat[i + 1], verts_flat[i + 2]))
        for i in range(0, len(verts_flat), 3)
    ]
    bm.verts.ensure_lookup_table()
    for f_idx in range(0, len(faces_flat), 3):
        i0, i1, i2 = faces_flat[f_idx], faces_flat[f_idx + 1], faces_flat[f_idx + 2]
        try:
            bm.faces.new((bm_verts[i0], bm_verts[i1], bm_verts[i2]))
        except ValueError:
            pass
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=0.0001)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)

    mesh = bpy.data.meshes.new(mesh_name)
    bm.to_mesh(mesh)
    bm.free()
    return mesh


def _pop_matching_ifc_shape(ifc_by_name, name, obj):
    """Find the closest unused IFC multi-material shape matching name and world center."""
    candidates = ifc_by_name.get(name)
    if not candidates:
        return None
    bbox_corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    obj_center = sum(bbox_corners, Vector()) / 8.0
    best = None
    best_dist = float("inf")
    for cand in candidates:
        if cand["used"]:
            continue
        d = (cand["center"] - obj_center).length
        if d < best_dist:
            best_dist = d
            best = cand
    if best is not None and best_dist < 2.0:
        best["used"] = True
        return best
    return None


def _build_mesh_for_ifc_material(ifc_shape, mat_idx, mesh_name, bl_mat):
    """Build a Blender Mesh datablock containing only faces with material_id == mat_idx."""
    verts_flat = ifc_shape["verts"]
    faces_flat = ifc_shape["faces"]
    mat_ids = ifc_shape["material_ids"]

    bm = bmesh.new()
    bm_verts = [
        bm.verts.new((verts_flat[i], verts_flat[i + 1], verts_flat[i + 2]))
        for i in range(0, len(verts_flat), 3)
    ]
    bm.verts.ensure_lookup_table()
    for f_idx, mid in enumerate(mat_ids):
        if mid != mat_idx:
            continue
        i0, i1, i2 = faces_flat[f_idx * 3], faces_flat[f_idx * 3 + 1], faces_flat[f_idx * 3 + 2]
        try:
            bm.faces.new((bm_verts[i0], bm_verts[i1], bm_verts[i2]))
        except ValueError:
            pass
    # Delete unused vertices
    unused = [v for v in bm.verts if not v.link_faces]
    if unused:
        bmesh.ops.delete(bm, geom=unused, context="VERTS")

    mesh = bpy.data.meshes.new(mesh_name)
    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.clear()
    mesh.materials.append(bl_mat)
    return mesh


def _split_mesh_loose_islands(mesh):
    """Return list of face-index sets, one per disconnected vertex island."""
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    visited = set()
    islands = []
    for v in bm.verts:
        if v.index in visited:
            continue
        stack = [v]
        comp = set()
        while stack:
            cur = stack.pop()
            if cur.index in visited:
                continue
            visited.add(cur.index)
            comp.add(cur)
            for e in cur.link_edges:
                o = e.other_vert(cur)
                if o.index not in visited:
                    stack.append(o)
        face_ids = {f.index for f in bm.faces if all(fv in comp for fv in f.verts)}
        if face_ids:
            islands.append(face_ids)
    bm.free()
    return islands


def _get_or_create_creabim_db_material(mat_info):
    """Create or reuse a Blender material from a .creabim SQLite Material record."""
    mat_name = f"CreaBIM_{mat_info['name']}"
    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(name=mat_name)
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            col = mat_info.get("color", [0.7, 0.7, 0.7])
            r, g, b = (float(col[0]), float(col[1]), float(col[2])) if len(col) >= 3 else (0.7, 0.7, 0.7)
            bsdf.inputs["Base Color"].default_value = (r, g, b, 1.0)
            cat = (mat_info.get("category") or "").lower()
            name_l = mat_info["name"].lower()
            if "glass" in cat or "glass" in name_l:
                if "Transmission Weight" in bsdf.inputs:
                    bsdf.inputs["Transmission Weight"].default_value = 0.95
                elif "Transmission" in bsdf.inputs:
                    bsdf.inputs["Transmission"].default_value = 0.95
                bsdf.inputs["Roughness"].default_value = 0.05
            elif "metal" in cat or any(k in name_l for k in ("steel", "aluminium", "aluminum", "chrome", "brass", "zinc")):
                bsdf.inputs["Metallic"].default_value = 0.85
                bsdf.inputs["Roughness"].default_value = 0.3
            else:
                bsdf.inputs["Roughness"].default_value = 0.75
            mat.diffuse_color = (r, g, b, 1.0)
    return mat


def _get_elem_payload(elem_info):
    """Extract (db_kind, payload_dict) from an element's parsed JSON."""
    if not elem_info:
        return None, {}
    kind_obj = elem_info.get("parsed", {}).get("kind", {})
    if isinstance(kind_obj, dict):
        for k, v in kind_obj.items():
            if isinstance(v, dict):
                return k, v
    return elem_info.get("kind"), {}


def _is_curtain_wall(elem_info):
    db_kind, payload = _get_elem_payload(elem_info)
    return db_kind == "Wall" and bool(payload.get("curtain"))


def _apply_assembly_materials(mesh, mat_world, elem_info, materials_by_id, assemblies_by_id):
    """Assign CreaBIM assembly layer materials (outer/inner or top/bottom/edge) onto mesh faces."""
    if not elem_info or not mesh.polygons:
        return
    db_kind, payload = _get_elem_payload(elem_info)
    asm_id = payload.get("assembly")
    mat_id = payload.get("material")

    # 1. Multi-layer Assembly (Wall, Roof, Slab, Ceiling)
    if asm_id and asm_id in assemblies_by_id:
        layers = [
            l for l in assemblies_by_id[asm_id].get("layers", [])
            if l.get("material") in materials_by_id
        ]
        if len(layers) >= 2:
            outer_mat = _get_or_create_creabim_db_material(materials_by_id[layers[0]["material"]])
            inner_mat = _get_or_create_creabim_db_material(materials_by_id[layers[-1]["material"]])
            core_layer = next((l for l in layers if l.get("function") == "Structure"), layers[0])
            core_mat = _get_or_create_creabim_db_material(materials_by_id[core_layer["material"]])

            rot = mat_world.to_3x3().normalized()

            if db_kind == "Wall" and "start" in payload and "end" in payload:
                sx, sy = payload["start"]
                ex, ey = payload["end"]
                dx, dy = ex - sx, ey - sy
                length = (dx * dx + dy * dy) ** 0.5
                if length > 1e-6:
                    # Wall outward (right-hand) normal in XY plane for CCW perimeter
                    wn = Vector((dy / length, -dx / length, 0.0))
                    mesh.materials.clear()
                    mesh.materials.append(outer_mat)  # 0
                    mesh.materials.append(inner_mat)  # 1
                    mesh.materials.append(core_mat)   # 2
                    for poly in mesh.polygons:
                        n = rot @ poly.normal
                        dot = n.x * wn.x + n.y * wn.y
                        if dot > 0.45:
                            poly.material_index = 0
                        elif dot < -0.45:
                            poly.material_index = 1
                        else:
                            poly.material_index = 2
                    return [("Exterior", outer_mat), ("Interior", inner_mat), ("Core", core_mat)]

            if db_kind in ("Roof", "Slab", "Ceiling"):
                edge_mat = core_mat
                if edge_mat.name in (outer_mat.name, inner_mat.name):
                    edge_mat = _get_or_create_creabim_db_material({
                        "name": f"{db_kind}_Edge",
                        "color": [0.25, 0.25, 0.27],
                        "category": "",
                    })
                mesh.materials.clear()
                mesh.materials.append(outer_mat)  # 0 = top finish
                mesh.materials.append(inner_mat)  # 1 = bottom finish
                mesh.materials.append(edge_mat)   # 2 = edge / fascia
                for poly in mesh.polygons:
                    n = rot @ poly.normal
                    if n.z > 0.25:
                        poly.material_index = 0
                    elif n.z < -0.25:
                        poly.material_index = 1
                    else:
                        poly.material_index = 2
                return [("Top", outer_mat), ("Bottom", inner_mat), ("Edge", edge_mat)]

        elif len(layers) == 1:
            mat_id = layers[0]["material"]

    # 2. Single explicit material from .creabim SQLite
    if mat_id and mat_id in materials_by_id:
        bl_mat = _get_or_create_creabim_db_material(materials_by_id[mat_id])
        mesh.materials.clear()
        mesh.materials.append(bl_mat)
        for poly in mesh.polygons:
            poly.material_index = 0
    return None


def _split_mesh_by_slot_labels(src_mesh, slot_labels):
    """Split src_mesh into {subpart_key: (label, mat, face_indices)} by polygon material_index."""
    groups = {}
    for poly in src_mesh.polygons:
        idx = poly.material_index
        if idx < 0 or idx >= len(slot_labels):
            continue
        role, mat = slot_labels[idx]
        groups.setdefault(idx, (role, mat, set()))[2].add(poly.index)
    return groups


def _ver_tuple(text):
    """'1.2.1' -> (1, 2, 1); None when it can't be read."""
    m = re.match(r"\s*(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _cli_version(cli_path):
    """Version of a CreaBIM CLI from VERSION.txt beside it (installed build) or the
    workspace Cargo.toml above target/release (source build). None if unknown."""
    folder = os.path.dirname(os.path.abspath(cli_path))
    try:
        with open(os.path.abspath(cli_path) + ".version", encoding="utf-8") as fh:  # sidecar written when a CLI is installed
            return _ver_tuple(fh.read())
    except OSError:
        pass
    try:
        with open(os.path.join(folder, "VERSION.txt"), encoding="utf-8") as fh:
            return _ver_tuple(fh.read())
    except OSError:
        pass
    try:
        root = os.path.dirname(os.path.dirname(folder))
        with open(os.path.join(root, "Cargo.toml"), encoding="utf-8") as fh:
            m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', fh.read())
        return _ver_tuple(m.group(1)) if m else None
    except OSError:
        return None


def _newest_cli(min_version=None):
    """Newest CLI found in the usual places that is at least min_version, or None."""
    found = []
    local = os.path.expandvars(r"%LOCALAPPDATA%\Programs\CreaBIM\creabim-cli.exe")
    paths = [local] + glob.glob(os.path.expanduser(r"~\Projects\CreaBIM*\target\release\creabim*.exe"))
    for path in paths:
        if os.path.basename(path).lower() == "creabim-app.exe" or not os.path.isfile(path):
            continue
        ver = _cli_version(path)
        if ver and (min_version is None or ver >= min_version):
            found.append((ver, path))
    return max(found)[1] if found else None


def _cli_skew_message(project_version, cli_path):
    """Explain a project saved by a newer CreaBIM than the CLI, or '' when there is no known skew."""
    proj, cli = _ver_tuple(project_version), _cli_version(cli_path)
    if not proj or not cli or cli >= proj:
        return ""
    better = _newest_cli(proj)
    hint = f"set creabim-cli to {better}" if better else "install a newer CreaBIM CLI"
    return (f"Project saved by CreaBIM {project_version}, but the CLI is {'.'.join(map(str, cli))}: {hint}")


def sync_creabim_to_scene(context):
    """Sync geometry (via creabim-cli glb) and full SQLite metadata into Blender."""
    scene = context.scene
    settings = scene.creabim_settings
    creabim_path = bpy.path.abspath(settings.creabim_file)
    cli_path = bpy.path.abspath(settings.cli_path)

    if not creabim_path or not os.path.isfile(creabim_path):
        settings.last_sync_info = "Error: .creabim file not found"
        return False
    if not cli_path or not os.path.isfile(cli_path):
        settings.last_sync_info = "Error: creabim-cli.exe not found"
        return False

    # 1. Read full SQLite BIM data
    try:
        (
            meta,
            elements_by_id,
            levels_by_id,
            materials_by_id,
            assemblies_by_id,
            types_by_id,
            non_3d_by_kind,
        ) = _read_creabim_sqlite(creabim_path)
    except Exception as exc:
        settings.last_sync_info = f"SQLite read error: {exc}"
        return False

    skew = _cli_skew_message(meta.get("app_version"), cli_path)
    if skew:
        print(f"[CreaBIM] {skew}")
        settings.last_sync_info = skew
        return False

    # Store project-wide metadata and non-3D BIM elements on the Scene
    scene["creabim_source_file"] = creabim_path
    scene["creabim_meta"] = json.dumps(meta)
    for kind, items in non_3d_by_kind.items():
        scene[f"creabim_{kind.lower()}s"] = json.dumps(items)

    # 2. Export 3D glTF binary using creabim-cli.exe
    tmp_dir = tempfile.mkdtemp(prefix="creabim_link_")
    tmp_glb = os.path.join(tmp_dir, "model.glb")
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [cli_path, "glb", creabim_path, tmp_glb],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
            timeout=60,
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_glb):
            err = (proc.stderr or proc.stdout or "unknown error").strip()
            if "unknown variant" in err or "project file is damaged" in err:
                hint = _newest_cli(_ver_tuple(meta.get("app_version")))
                if hint and os.path.normcase(hint) != os.path.normcase(cli_path):
                    err = f"CLI too old for this project? Try creabim-cli = {hint} ({err[:60]})"
            settings.last_sync_info = f"CLI glb error: {err[:200]}"
            return False

        # Optional: load IFC shapes (multi-material objects + watertight walls/slabs/roofs)
        ifc_shapes_by_name = {}
        if settings.split_by_ifc_materials:
            ifc_shapes_by_name = _load_ifc_shapes(cli_path, creabim_path, tmp_dir)

        # 3. Track existing CreaBIM objects by (creabim_id, creabim_subpart)
        root_col = _get_or_create_collection(COLLECTION_ROOT_NAME)
        existing_by_key = {}
        for obj in list(root_col.all_objects):
            cid = obj.get("creabim_id")
            if cid:
                existing_by_key[(cid, obj.get("creabim_subpart", ""))] = obj

        # Import glb and detect newly created objects
        before_objs = set(bpy.data.objects)
        bpy.ops.import_scene.gltf(filepath=tmp_glb)
        imported_objs = [o for o in bpy.data.objects if o not in before_objs]

        seen_keys = set()
        updated_count = 0
        created_count = 0

        for imp_obj in imported_objs:
            if imp_obj.type != "MESH":
                bpy.data.objects.remove(imp_obj, do_unlink=True)
                continue

            cid = imp_obj.get("creabim_id")
            creabim_kind = imp_obj.get("creabim_kind", "")
            ifc_class = imp_obj.get("ifc_class", "")
            elem_info = elements_by_id.get(cid) if cid else None
            base_name = elem_info["name"] if elem_info else imp_obj.name

            if settings.organize_by_level:
                level_name = _resolve_level_name(elem_info, elements_by_id, levels_by_id)
                target_col = _get_or_create_collection(f"CreaBIM - {level_name}", parent=root_col)
            else:
                target_col = root_col

            # 1) Split windows (Frame / Glass), doors (Frame / Leaf / Hardware), and curtain walls (Mullions / Glass)
            is_curtain = _is_curtain_wall(elem_info)
            if settings.split_openings and (creabim_kind in ("window", "door") or is_curtain):
                split_kind = "curtain" if is_curtain else creabim_kind
                parts = _classify_opening_islands(imp_obj.data, split_kind)
                if len(parts) > 1:
                    src_mesh = imp_obj.data
                    mat_world = imp_obj.matrix_world.copy()
                    bpy.data.objects.remove(imp_obj, do_unlink=True)

                    for subpart, face_indices in parts.items():
                        sub_name = f"{base_name} ({subpart.capitalize()})"
                        mat = _get_or_create_opening_material(f"{split_kind}_{subpart}")
                        sub_mesh = _build_subpart_mesh(src_mesh, face_indices, sub_name, mat)
                        key, is_new = _sync_single_object(
                            cid, subpart, sub_name, sub_mesh, mat_world,
                            target_col, existing_by_key, settings.preserve_materials,
                            elem_info, creabim_kind, ifc_class,
                        )
                        seen_keys.add(key)
                        if is_new:
                            created_count += 1
                        else:
                            updated_count += 1

                    if src_mesh and src_mesh.users == 0:
                        bpy.data.meshes.remove(src_mesh)
                    continue

            # 2) Split any multi-material element using IFC material definitions (or replace non-manifold glb wall/slab/roof with watertight IFC solid)
            ifc_shape = _pop_matching_ifc_shape(ifc_shapes_by_name, base_name, imp_obj) if ifc_shapes_by_name else None
            if ifc_shape is not None and ifc_shape.get("multi_mat"):
                src_mesh = imp_obj.data
                bpy.data.objects.remove(imp_obj, do_unlink=True)
                if src_mesh and src_mesh.users == 0:
                    bpy.data.meshes.remove(src_mesh)

                used_mids = sorted(set(ifc_shape["material_ids"]))
                for mid in used_mids:
                    if mid < 0 or mid >= len(ifc_shape["materials"]):
                        continue
                    ifc_mat = ifc_shape["materials"][mid]
                    bl_mat = _get_or_create_ifc_material(ifc_mat)
                    subpart = f"ifcmat_{mid}"
                    sub_name = f"{base_name} ({ifc_mat.name})"
                    sub_mesh = _build_mesh_for_ifc_material(ifc_shape, mid, sub_name, bl_mat)
                    if len(sub_mesh.polygons) == 0:
                        bpy.data.meshes.remove(sub_mesh)
                        continue
                    key, is_new = _sync_single_object(
                        cid, subpart, sub_name, sub_mesh, Matrix.Identity(4),
                        target_col, existing_by_key, settings.preserve_materials,
                        elem_info, creabim_kind, ifc_class,
                    )
                    seen_keys.add(key)
                    if is_new:
                        created_count += 1
                    else:
                        updated_count += 1
                continue

            # 3) Optional: split any remaining multi-island mesh into loose parts
            if settings.split_loose_parts:
                islands = _split_mesh_loose_islands(imp_obj.data)
                if len(islands) > 1:
                    src_mesh = imp_obj.data
                    mat_world = imp_obj.matrix_world.copy()
                    orig_mat = src_mesh.materials[0] if len(src_mesh.materials) > 0 else None
                    bpy.data.objects.remove(imp_obj, do_unlink=True)

                    for idx, face_indices in enumerate(islands, start=1):
                        subpart = f"part_{idx}"
                        sub_name = f"{base_name} (Part {idx})"
                        sub_mesh = _build_subpart_mesh(src_mesh, face_indices, sub_name, orig_mat)
                        if orig_mat is None:
                            sub_mesh.materials.clear()
                        key, is_new = _sync_single_object(
                            cid, subpart, sub_name, sub_mesh, mat_world,
                            target_col, existing_by_key, settings.preserve_materials,
                            elem_info, creabim_kind, ifc_class,
                        )
                        seen_keys.add(key)
                        if is_new:
                            created_count += 1
                        else:
                            updated_count += 1

                    if src_mesh and src_mesh.users == 0:
                        bpy.data.meshes.remove(src_mesh)
                    continue

            # 4) Standard / Assembly elements (walls, slabs, roofs, etc.)
            if ifc_shape is not None and not ifc_shape.get("multi_mat"):
                old_imp_mesh = imp_obj.data
                bpy.data.objects.remove(imp_obj, do_unlink=True)
                if old_imp_mesh and old_imp_mesh.users == 0:
                    bpy.data.meshes.remove(old_imp_mesh)
                new_mesh = _build_watertight_mesh_from_ifc(ifc_shape, base_name)
                mat_world = Matrix.Identity(4)
            else:
                new_mesh = imp_obj.data
                mat_world = imp_obj.matrix_world.copy()
                bpy.data.objects.remove(imp_obj, do_unlink=True)
            slot_labels = _apply_assembly_materials(
                new_mesh, mat_world, elem_info, materials_by_id, assemblies_by_id
            )
            if settings.split_assemblies and slot_labels:
                groups = _split_mesh_by_slot_labels(new_mesh, slot_labels)
                if len(groups) > 1:
                    for idx, (role, mat, face_indices) in groups.items():
                        subpart = f"layer_{role.lower()}"
                        sub_name = f"{base_name} ({role})"
                        sub_mesh = _build_subpart_mesh(new_mesh, face_indices, sub_name, mat)
                        key, is_new = _sync_single_object(
                            cid, subpart, sub_name, sub_mesh, mat_world,
                            target_col, existing_by_key, settings.preserve_materials,
                            elem_info, creabim_kind, ifc_class,
                        )
                        if cid:
                            seen_keys.add(key)
                        if is_new:
                            created_count += 1
                        else:
                            updated_count += 1
                    if new_mesh and new_mesh.users == 0:
                        bpy.data.meshes.remove(new_mesh)
                    continue

            key, is_new = _sync_single_object(
                cid, "", base_name, new_mesh, mat_world,
                target_col, existing_by_key, settings.preserve_materials,
                elem_info, creabim_kind, ifc_class,
            )
            if cid:
                seen_keys.add(key)
            if is_new:
                created_count += 1
            else:
                updated_count += 1

        # Remove objects deleted from the CreaBIM model (or old unsplit objects)
        removed_count = 0
        for key, old_obj in existing_by_key.items():
            if key not in seen_keys:
                mesh = old_obj.data if old_obj.type == "MESH" else None
                bpy.data.objects.remove(old_obj, do_unlink=True)
                if mesh and mesh.users == 0:
                    bpy.data.meshes.remove(mesh)
                removed_count += 1

        settings.last_sync_info = (
            f"Synced: {created_count} new, {updated_count} upd, {removed_count} del | "
            f"{len(elements_by_id)} BIM elements"
        )
        if context.view_layer:
            context.view_layer.update()
        return True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _get_creabim_stamp(creabim_path):
    """Return a stamp covering .creabim and its SQLite -wal file so WAL writes trigger live link."""
    stamps = []
    for p in (creabim_path, creabim_path + "-wal"):
        if os.path.isfile(p):
            st = os.stat(p)
            stamps.append((p, st.st_mtime_ns, st.st_size))
    return tuple(stamps)


def _is_d5_sync_busy():
    """Return True if D5 LiveSync is currently mid-sync so we don't collide with it."""
    wm = getattr(bpy.context, "window_manager", None)
    d5 = getattr(wm, "d5", None) if wm else None
    sync = getattr(d5, "sync", None) if d5 else None
    return bool(getattr(sync, "in_process", False)) if sync else False


_D5_BUSY_SINCE = None
_D5_STUCK_AFTER = 20.0  # seconds. One D5 sync pass normally takes far less; longer means the flag is stuck.


def _d5_busy_state():
    """(busy, seconds). D5 sets its sync flag for one export pass only; track how long it has been set."""
    global _D5_BUSY_SINCE
    if _is_d5_sync_busy():
        if _D5_BUSY_SINCE is None:
            _D5_BUSY_SINCE = time.monotonic()
        return True, time.monotonic() - _D5_BUSY_SINCE
    _D5_BUSY_SINCE = None
    return False, 0.0


def _d5_busy_message(seconds):
    if seconds < _D5_STUCK_AFTER:
        return "D5 is mid-sync; CreaBIM will sync when it finishes"
    return (f"D5 sync flag set for {int(seconds)}s (stuck?). Click Stop Sync in D5 Link, "
            "or save and reload Blender, then sync CreaBIM")


def _live_link_timer():
    global _TIMER_RUNNING, _LAST_MTIME
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "creabim_settings"):
        _TIMER_RUNNING = False
        return None

    settings = scene.creabim_settings
    if not settings.live_link:
        _TIMER_RUNNING = False
        return None

    busy, seconds = _d5_busy_state()
    if busy:
        settings.last_sync_info = _d5_busy_message(seconds)
        return max(1.0, float(settings.poll_interval))

    creabim_path = bpy.path.abspath(settings.creabim_file)
    if creabim_path and os.path.isfile(creabim_path):
        try:
            stamp = _get_creabim_stamp(creabim_path)
            if _LAST_MTIME is None:
                _LAST_MTIME = stamp
            elif stamp != _LAST_MTIME:
                _LAST_MTIME = stamp
                sync_creabim_to_scene(bpy.context)
        except OSError:
            pass

    return max(0.5, float(settings.poll_interval))


def _on_live_link_toggle(self, context):
    global _TIMER_RUNNING, _LAST_MTIME
    if self.live_link:
        creabim_path = bpy.path.abspath(self.creabim_file)
        if creabim_path and os.path.isfile(creabim_path):
            _LAST_MTIME = _get_creabim_stamp(creabim_path)
        if not _TIMER_RUNNING:
            _TIMER_RUNNING = True
            bpy.app.timers.register(_live_link_timer, first_interval=0.5)


class CreaBIMSettings(bpy.types.PropertyGroup):
    creabim_file: StringProperty(
        name="CreaBIM File",
        description="Path to the .creabim SQLite project file",
        subtype="FILE_PATH",
        default="",
    )
    cli_path: StringProperty(
        name="creabim-cli",
        description="Path to creabim-cli.exe",
        subtype="FILE_PATH",
        default=_default_cli_path(),
    )
    live_link: BoolProperty(
        name="Live Link (Auto-Reload)",
        description="Watch the .creabim file and automatically reload when saved in CreaBIM",
        default=False,
        update=_on_live_link_toggle,
    )
    poll_interval: FloatProperty(
        name="Check Interval (s)",
        description="How often to check the .creabim file for changes",
        default=1.5,
        min=0.5,
        max=30.0,
    )
    preserve_materials: BoolProperty(
        name="Preserve Blender Materials",
        description="Keep existing Blender material overrides when updating synced objects",
        default=True,
    )
    organize_by_level: BoolProperty(
        name="Organize by Level",
        description="Group imported objects into collections by CreaBIM Level",
        default=True,
    )
    split_openings: BoolProperty(
        name="Split Window/Door Parts",
        description="Separate windows into Frame/Glass, doors into Frame/Leaf/Hardware, and curtain walls into Mullions/Glass",
        default=True,
    )
    split_assemblies: BoolProperty(
        name="Split Wall/Roof/Floor Layers",
        description="Separate layered walls/roofs/slabs into open surface objects (off by default to keep watertight solids for D5 Section Cube)",
        default=False,
    )
    split_by_ifc_materials: BoolProperty(
        name="Separate All IFC Materials",
        description="Use IfcOpenShell (Bonsai) + creabim-cli ifc to split multi-material objects (furniture, fixtures, etc.) by material",
        default=True,
    )
    split_loose_parts: BoolProperty(
        name="Separate All Loose Parts",
        description="Also split any remaining multi-part meshes into separate objects by disconnected geometry",
        default=False,
    )
    last_sync_info: StringProperty(
        name="Status",
        default="Not synced yet",
    )


class CREABIM_OT_sync_now(bpy.types.Operator):
    bl_idname = "creabim.sync_now"
    bl_label = "Sync CreaBIM Now"
    bl_description = "Import or update the scene from the selected .creabim file"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        busy, seconds = _d5_busy_state()
        if busy:
            msg = _d5_busy_message(seconds)
            context.scene.creabim_settings.last_sync_info = msg
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        ok = sync_creabim_to_scene(context)
        info = context.scene.creabim_settings.last_sync_info
        self.report({"INFO" if ok else "ERROR"}, info)
        return {"FINISHED"} if ok else {"CANCELLED"}


class IMPORT_SCENE_OT_creabim(bpy.types.Operator, ImportHelper):
    bl_idname = "import_scene.creabim"
    bl_label = "Import CreaBIM (.creabim)"
    bl_description = "Import a .creabim project with full BIM metadata and optional live link"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".creabim"
    filter_glob: StringProperty(default="*.creabim", options={"HIDDEN"})

    def execute(self, context):
        context.scene.creabim_settings.creabim_file = self.filepath
        ok = sync_creabim_to_scene(context)
        info = context.scene.creabim_settings.last_sync_info
        self.report({"INFO" if ok else "ERROR"}, info)
        return {"FINISHED"} if ok else {"CANCELLED"}


class VIEW3D_PT_creabim_live_link(bpy.types.Panel):
    bl_label = "CreaBIM Live Link"
    bl_idname = "VIEW3D_PT_creabim_live_link"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CreaBIM"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.creabim_settings

        layout.prop(settings, "creabim_file")
        layout.prop(settings, "cli_path")

        row = layout.row(align=True)
        row.operator("creabim.sync_now", icon="FILE_REFRESH")

        layout.separator()
        layout.prop(settings, "live_link", toggle=True, icon="LINKED" if settings.live_link else "UNLINKED")
        if settings.live_link:
            layout.prop(settings, "poll_interval")

        layout.prop(settings, "preserve_materials")
        layout.prop(settings, "organize_by_level")
        layout.prop(settings, "split_openings")
        layout.prop(settings, "split_assemblies")
        layout.prop(settings, "split_by_ifc_materials")
        layout.prop(settings, "split_loose_parts")

        box = layout.box()
        box.label(text=settings.last_sync_info, icon="INFO")


def _menu_func_import(self, context):
    self.layout.operator(IMPORT_SCENE_OT_creabim.bl_idname, text="CreaBIM (.creabim)")


CLASSES = (
    CreaBIMSettings,
    CREABIM_OT_sync_now,
    IMPORT_SCENE_OT_creabim,
    VIEW3D_PT_creabim_live_link,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.creabim_settings = bpy.props.PointerProperty(type=CreaBIMSettings)
    bpy.types.TOPBAR_MT_file_import.append(_menu_func_import)


def unregister():
    global _TIMER_RUNNING
    _TIMER_RUNNING = False
    if bpy.app.timers.is_registered(_live_link_timer):
        bpy.app.timers.unregister(_live_link_timer)
    bpy.types.TOPBAR_MT_file_import.remove(_menu_func_import)
    del bpy.types.Scene.creabim_settings
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
