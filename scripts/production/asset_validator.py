import sys
sys.dont_write_bytecode = True

import os
import io
import math
import shutil
import json
import subprocess
import local_settings

try:
    from PIL import Image
except ImportError:
    Image = None

SKELETAL_MAX_PIXELS = 8_000_000   # 8 Мп (~4000x2000)
SKELETAL_MAX_BYTES = 500 * 1024   # 500 КБ

# Лимиты полигонажа меша (можно легко менять здесь)
MIN_TRIANGLES = 500
MAX_TRIANGLES = 200000
TEXTURE_MAX_DIM = 4096


def validate_skeletal(src_image_path, dest_skeletal_dir, asset_id):
    """
    Проверяет и готовит картинку этапа skeletal:
    - принимает .png, .jpg, .jpeg, .webp
    - при необходимости уменьшает до 8 Мп по общему числу пикселей
    - конвертирует в .webp (lossless для PNG/WebP, quality=90 для JPG)
    - если тяжелее 500 КБ, адаптивно дожимает до <= 500 КБ
    - очищает папку skeletal/ и сохраняет строго {asset_id}_skeletal.webp
    """
    if Image is None:
        return False, "Pillow is not installed. Run: pip install pillow"

    if not src_image_path or not os.path.isfile(src_image_path):
        return False, "Image file not found."

    ext = os.path.splitext(src_image_path)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        return False, f"Unsupported format '{ext}'. Use .png, .jpg, or .webp."

    try:
        with Image.open(src_image_path) as raw_im:
            raw_im.load()
            if raw_im.mode not in ("RGB", "RGBA"):
                im = raw_im.convert("RGBA" if "A" in raw_im.getbands() else "RGB")
            else:
                im = raw_im.copy()
    except Exception as e:
        return False, f"Cannot open image: {e}"

    w, h = im.size
    total_px = w * h
    resized = False

    if total_px > SKELETAL_MAX_PIXELS:
        scale = math.sqrt(SKELETAL_MAX_PIXELS / total_px)
        new_w = max(1, int(w * scale))
        new_h = max(1, int(h * scale))
        im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
        resized = True

    def encode_webp(img_obj, lossless=False, quality=90):
        buf = io.BytesIO()
        if lossless:
            img_obj.save(buf, format="WEBP", lossless=True, method=6)
        else:
            img_obj.save(buf, format="WEBP", quality=quality, method=6)
        return buf.getvalue()

    # Первичная попытка сжатия
    if ext in (".png", ".webp"):
        data = encode_webp(im, lossless=True)
    else:
        data = encode_webp(im, lossless=False, quality=90)

    # Адаптивное дожатие, если файл > 500 КБ
    if len(data) > SKELETAL_MAX_BYTES:
        for q in (90, 84, 78, 72):
            data = encode_webp(im, lossless=False, quality=q)
            if len(data) <= SKELETAL_MAX_BYTES:
                break

    attempts = 0
    while len(data) > SKELETAL_MAX_BYTES and attempts < 4:
        attempts += 1
        cur_w, cur_h = im.size
        im = im.resize((max(1, int(cur_w * 0.85)), max(1, int(cur_h * 0.85))), Image.Resampling.LANCZOS)
        data = encode_webp(im, lossless=False, quality=80)
        resized = True

    if len(data) > SKELETAL_MAX_BYTES:
        return False, f"Image is still {len(data) / 1024:.0f} KB after compression (limit 500 KB)."

    # Очищаем папку skeletal/ от старых файлов и пишем эталонное имя
    os.makedirs(dest_skeletal_dir, exist_ok=True)
    for item in os.listdir(dest_skeletal_dir):
        item_path = os.path.join(dest_skeletal_dir, item)
        try:
            if os.path.isdir(item_path):
                shutil.rmtree(item_path)
            else:
                os.remove(item_path)
        except Exception as e:
            return False, f"Failed to clean skeletal folder: {e}"

    out_path = os.path.join(dest_skeletal_dir, f"{asset_id}_skeletal.webp")
    try:
        with open(out_path, "wb") as f:
            f.write(data)
    except Exception as e:
        return False, f"Failed to write {out_path}: {e}"

    final_kb = len(data) / 1024
    final_w, final_h = im.size
    note = f" (resized to {final_w}x{final_h})" if resized else ""
    return True, f"Skeletal ready: {final_w}x{final_h}, {final_kb:.0f} KB{note}"


# ==============================================================================
# ПЕРЕИМЕНОВАНИЕ АССЕТА (СМЕНА РОДА): ФАЙЛЫ + ВНУТРЕННОСТЬ .BLEND
# ==============================================================================

BLENDER_RENAME_ASSET_SCRIPT = r"""
import bpy

old_id = __OLD_ID__
new_id = __NEW_ID__
new_blend_path = __NEW_BLEND_PATH__


def rename_value(value):
    if not value:
        return value
    if old_id in value:
        return value.replace(old_id, new_id)
    if old_id.lower() in value.lower():
        import re
        return re.sub(re.escape(old_id), new_id, value, flags=re.IGNORECASE)
    return value


for collection_name in (
    "objects", "meshes", "collections", "armatures", "images", "materials",
    "actions", "node_groups", "curves", "cameras", "lights", "lattices",
    "metaballs", "textures", "worlds",
):
    collection = getattr(bpy.data, collection_name, None)
    if collection is None:
        continue
    for block in list(collection):
        try:
            if getattr(block, "name", ""):
                block.name = rename_value(block.name)
            filepath = getattr(block, "filepath", "")
            if filepath:
                block.filepath = rename_value(filepath)
        except Exception:
            pass


def matches_asset_name(name, asset_id):
    lowered = name.lower()
    expected = asset_id.lower()
    return lowered == expected or lowered.startswith(expected + ".")


body = next(
    (
        o for o in bpy.data.objects
        if o.type == 'MESH' and (
            o.name.lower() == "model"
            or matches_asset_name(o.name, old_id)
            or matches_asset_name(o.name, new_id)
        )
    ),
    None,
)
if body is not None:
    body.name = new_id
    if body.data is not None:
        body.data.name = new_id

groom = next(
    (
        o for o in bpy.data.objects
        if o.type == 'MESH' and o is not body
        and (
            o.name.lower() == "groom"
            or matches_asset_name(o.name, f"{old_id}_groom")
            or matches_asset_name(o.name, f"{new_id}_groom")
        )
    ),
    None,
)
if groom is not None:
    groom.name = f"{new_id}_groom"
    if groom.data is not None:
        groom.data.name = f"{new_id}_groom"

collection = bpy.data.collections.get(new_id) or bpy.data.collections.get(old_id)
if collection is not None:
    collection.name = new_id

for obj in bpy.data.objects:
    if obj.type == 'EMPTY' and obj.empty_display_type == 'IMAGE' and obj.data is not None:
        image = obj.data
        file_name = (image.filepath or "").replace("\\", "/").split("/")[-1]
        if file_name.startswith(f"{old_id}_skeletal"):
            obj.name = f"{new_id}_skeletal"
            image.name = f"{new_id}_skeletal.webp"
            image.filepath = f"//skeletal/{new_id}_skeletal.webp"

for image in bpy.data.images:
    filepath = (image.filepath or "").replace("\\", "/")
    for key in ("base", "rough", "norm"):
        if filepath.endswith(f"{old_id}_{key}.webp"):
            image.name = f"{new_id}_{key}.webp"
            image.filepath = f"//textures/{new_id}_{key}.webp"

bpy.ops.wm.save_as_mainfile(filepath=new_blend_path, compress=False)
"""


def _rename_named_files(root_dir, old_asset_id, new_asset_id):
    """Переименовывает файлы и папки, в имени которых встречается старый asset_id."""
    for current_root, dirnames, filenames in os.walk(root_dir, topdown=False):
        for filename in filenames:
            if old_asset_id not in filename:
                continue
            src = os.path.join(current_root, filename)
            dst = os.path.join(current_root, filename.replace(old_asset_id, new_asset_id))
            if src == dst:
                continue
            if os.path.exists(dst):
                os.remove(dst)
            os.replace(src, dst)

        for dirname in dirnames:
            if old_asset_id not in dirname:
                continue
            src = os.path.join(current_root, dirname)
            dst = os.path.join(current_root, dirname.replace(old_asset_id, new_asset_id))
            if os.path.exists(dst):
                shutil.rmtree(dst)
            os.replace(src, dst)


def rename_asset_identity(local_model_dir, old_asset_id, new_asset_id):
    """
    Переименовывает распакованный ассет при смене рода:
    - .blend-файл на новый asset_id;
    - объект меша, mesh-дату, коллекцию, Groom, скелетный референс и пути текстур внутри .blend;
    - файлы skeletal/, textures/ и прочие, сформированные из старого asset_id.
    """
    if not os.path.isdir(local_model_dir):
        return False, f"Asset directory not found: {local_model_dir}"

    old_asset_id = str(old_asset_id or "").strip()
    new_asset_id = str(new_asset_id or "").strip()
    if not old_asset_id or not new_asset_id:
        return False, "Asset ids must not be empty"
    if old_asset_id == new_asset_id:
        return True, "Asset id unchanged"

    blend_files = [
        f for f in os.listdir(local_model_dir)
        if f.lower().endswith(".blend") and os.path.isfile(os.path.join(local_model_dir, f))
    ]

    if blend_files:
        old_blend_name = next((f for f in blend_files if old_asset_id in f), blend_files[0])
        old_blend_path = os.path.join(local_model_dir, old_blend_name)
        new_blend_path = os.path.join(local_model_dir, f"{new_asset_id}.blend")
        blender_exe = getattr(local_settings, "BLENDER_PATH", "")

        script = (
            BLENDER_RENAME_ASSET_SCRIPT
            .replace("__OLD_ID__", repr(old_asset_id))
            .replace("__NEW_ID__", repr(new_asset_id))
            .replace("__NEW_BLEND_PATH__", repr(os.path.abspath(new_blend_path).replace("\\", "/")))
        )

        try:
            result = subprocess.run(
                [blender_exe, "-b", old_blend_path, "--python-expr", script],
                capture_output=True, text=True, encoding="utf-8",
            )
        except Exception as e:
            return False, f"Blender rename failed: {e}"

        if result.returncode != 0:
            details = (result.stderr or result.stdout or "").strip()
            return False, f"Blender rename failed: {details[-500:]}"
        if not os.path.exists(new_blend_path):
            details = (result.stderr or result.stdout or "").strip()
            return False, f"Blender did not produce {os.path.basename(new_blend_path)}: {details[-300:]}"

        if os.path.abspath(old_blend_path) != os.path.abspath(new_blend_path) and os.path.exists(old_blend_path):
            os.remove(old_blend_path)

        for n in range(1, 6):
            bak = f"{new_blend_path}{n}"
            if os.path.exists(bak):
                try:
                    os.remove(bak)
                except Exception:
                    pass

    _rename_named_files(local_model_dir, old_asset_id, new_asset_id)
    return True, f"Asset renamed: {old_asset_id} -> {new_asset_id}"


# ==============================================================================
# ПРЕДПОЛЕТНАЯ ВАЛИДАЦИЯ ЭТАПА MESH
# ==============================================================================

BLENDER_INSPECT_SCRIPT = r"""
import bpy, bmesh, json, os, sys

def run_inspection():
    res = {
        "items": [],
        "has_blockers": False,
        "metrics": {"length": None, "mass": None, "volume": None}
    }

    # 1. Поиск объекта Model (или уже стандартизированного asset_id)
    valid_names = {'model', '__ASSET_ID__'.lower()}
    model_obj = next((o for o in bpy.data.objects if o.type == 'MESH' and o.name.lower() in valid_names), None)
    if not model_obj:
        res["items"].append({
            "name": "Target Mesh", 
            "status": "error", 
            "verdict": "Object 'Model' not found in scene", 
            "can_fix": False, 
            "action": ""
        })
        res["has_blockers"] = True
        return res

    res["items"].append({
        "name": "Target Mesh", 
        "status": "ok", 
        "verdict": f"Found object '{model_obj.name}'", 
        "can_fix": False, 
        "action": ""
    })

    # 1b. Обязательный дочерний объект Eyes (case-insensitive), привязан к Model
    eyes_obj = next((o for o in bpy.data.objects if o.name.lower() == "eyes" and o != model_obj), None)
    if not eyes_obj:
        res["items"].append({
            "name": "Eyes Object",
            "status": "error",
            "verdict": "Object 'Eyes' not found in scene",
            "can_fix": False,
            "action": ""
        })
        res["has_blockers"] = True
    elif eyes_obj.parent != model_obj:
        res["items"].append({
            "name": "Eyes Object",
            "status": "error",
            "verdict": f"'{eyes_obj.name}' is not parented to '{model_obj.name}'",
            "can_fix": False,
            "action": ""
        })
        res["has_blockers"] = True
    else:
        res["items"].append({
            "name": "Eyes Object",
            "status": "ok",
            "verdict": f"'{eyes_obj.name}' is a child of '{model_obj.name}'",
            "can_fix": False,
            "action": ""
        })

    # 2. Проверка полигонажа (__MIN_TRIS__ <= tris <= __MAX_TRIS__)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = model_obj.evaluated_get(depsgraph)
    mesh_data = eval_obj.to_mesh()
    tri_count = sum(len(p.vertices) - 2 for p in mesh_data.polygons)
    eval_obj.to_mesh_clear()

    if __MIN_TRIS__ <= tri_count <= __MAX_TRIS__:
        res["items"].append({
            "name": "Polycount", 
            "status": "ok", 
            "verdict": f"{tri_count:,} / {__MAX_TRIS__:,} tris", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "Polycount", 
            "status": "error", 
            "verdict": f"{tri_count:,} tris (limit: {__MIN_TRIS__} - {__MAX_TRIS__:,})", 
            "can_fix": False, 
            "action": ""
        })
        res["has_blockers"] = True

    # 3. Анализ геометрии через bmesh (Manifold, Normals, Symmetry)
    bm = bmesh.new()
    bm.from_mesh(model_obj.data)

    # Герметичность
    is_manifold = all(e.is_manifold for e in bm.edges) and not any(v.is_wire for v in bm.verts)
    if is_manifold:
        res["items"].append({
            "name": "Manifold Check", 
            "status": "ok", 
            "verdict": "Water-tight geometry (0 holes)", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "Manifold Check", 
            "status": "error", 
            "verdict": "Holes or non-manifold edges detected", 
            "can_fix": False, 
            "action": ""
        })
        res["has_blockers"] = True

    # Нормали (Signed Volume)
    signed_vol = bm.calc_volume(signed=True)
    if signed_vol > 0:
        res["items"].append({
            "name": "Normals", 
            "status": "ok", 
            "verdict": "Consistent and outward-facing", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "Normals", 
            "status": "warning", 
            "verdict": "Inverted face normals detected", 
            "can_fix": True, 
            "action": "fix_normals"
        })

    bm.free()

    # 4. Проверка трансформаций (Scale & Rotation)
    scale_ok = all(abs(s - 1.0) < 0.001 for s in model_obj.scale)
    rot_ok = all(abs(r) < 0.001 for r in model_obj.rotation_euler)
    if scale_ok and rot_ok:
        res["items"].append({
            "name": "Transforms", 
            "status": "ok", 
            "verdict": "Scale (1,1,1) & Rotation (0,0,0) applied", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "Transforms", 
            "status": "warning", 
            "verdict": "Scale or Rotation is not applied", 
            "can_fix": True, 
            "action": "fix_transforms"
        })

    # 5. Проверка модификаторов Subdivision
    subdiv_mod = next((m for m in model_obj.modifiers if m.type == 'SUBSURF' and m.levels > 0), None)
    if not subdiv_mod:
        res["items"].append({
            "name": "Subdivision", 
            "status": "ok", 
            "verdict": "Viewport levels set to 0", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "Subdivision", 
            "status": "warning", 
            "verdict": f"Active viewport levels: {subdiv_mod.levels}", 
            "can_fix": True, 
            "action": "fix_subdiv"
        })

    # 6. Проверка скелетного референса в сцене
    expected_name = "__ASSET_ID___skeletal.webp"
    expected_rel = f"//skeletal/{expected_name}"
    img_empties = [
        o for o in bpy.data.objects
        if o.type == 'EMPTY' and o.empty_display_type == 'IMAGE'
        and not o.hide_get()
        and o.data and (o.data.filepath or "").strip()
    ]

    exact_empty = next(
        (o for o in img_empties if o.data.filepath.replace("\\", "/").split("/")[-1].lower() == expected_name.lower()),
        None
    )
    wrong_skel_empty = next(
        (o for o in img_empties if "_skeletal" in o.data.filepath.replace("\\", "/").split("/")[-1].lower()),
        None
    )

    if not exact_empty and not wrong_skel_empty:
        res["items"].append({
            "name": "Skeletal Ref",
            "status": "error",
            "verdict": f"Not found '{expected_name}'",
            "can_fix": False,
            "action": ""
        })
        res["has_blockers"] = True
    elif not exact_empty and wrong_skel_empty:
        wrong_name = wrong_skel_empty.data.filepath.replace("\\", "/").split("/")[-1]
        res["items"].append({
            "name": "Skeletal Ref",
            "status": "error",
            "verdict": f"Wrong image '{wrong_name}' (expected '{expected_name}')",
            "can_fix": False,
            "action": ""
        })
        res["has_blockers"] = True
    else:
        ref_path = (exact_empty.data.filepath or "").replace("\\", "/")
        expected_abs = os.path.join(os.path.dirname(bpy.data.filepath), "skeletal", expected_name)
        if not os.path.isfile(expected_abs):
            res["items"].append({
                "name": "Skeletal Ref",
                "status": "error",
                "verdict": f"Missing file in skeletal/: '{expected_name}'",
                "can_fix": False,
                "action": ""
            })
            res["has_blockers"] = True
        elif ref_path.replace("\\", "/") == expected_rel:
            res["items"].append({
                "name": "Skeletal Ref",
                "status": "ok",
                "verdict": f"Relative path valid ({ref_path})",
                "can_fix": False,
                "action": ""
            })
        else:
            res["items"].append({
                "name": "Skeletal Ref",
                "status": "warning",
                "verdict": f"Absolute path detected ({expected_name})",
                "can_fix": True,
                "action": "fix_ref_path"
            })

    # 7. Проверка BioMass Calculator
    settings = getattr(model_obj, "biomass_settings", None)
    if not settings:
        res["items"].append({
            "name": "BioMass Data", 
            "status": "error", 
            "verdict": "Addon properties not found on 'Model'", 
            "can_fix": False, 
            "action": ""
        })
        res["has_blockers"] = True
    else:
        spine_len = next((c.length for c in settings.curves if c.name.lower() == "spine"), 0.0)
        tot_mass = settings.total_mass
        tot_volume = settings.total_volume
        err_pct = settings.volume_error_pct

        if tot_mass > 0 and tot_volume > 0 and spine_len > 0 and err_pct <= 5.0:
            res["items"].append({
                "name": "BioMass Data", 
                "status": "ok", 
                "verdict": f"Mass: {tot_mass:,.1f} kg | Volume: {tot_volume:,.3f} m3 | Spine: {spine_len:.2f} m | Err: {err_pct:.1f}%", 
                "can_fix": False, 
                "action": ""
            })
            res["metrics"]["length"] = round(spine_len, 3)
            res["metrics"]["mass"] = round(tot_mass, 1)
            res["metrics"]["volume"] = round(tot_volume, 6)
        else:
            reasons = []
            if tot_mass <= 0: reasons.append("mass is 0")
            if tot_volume <= 0: reasons.append("volume is 0")
            if spine_len <= 0: reasons.append("no 'Spine' curve")
            if err_pct > 5.0: reasons.append(f"error {err_pct:.1f}% > 5%")
            res["items"].append({
                "name": "BioMass Data", 
                "status": "error", 
                "verdict": f"Invalid: {', '.join(reasons)}", 
                "can_fix": False, 
                "action": ""
            })
            res["has_blockers"] = True

    return res

output = run_inspection()
print("___PFL_INSPECT_START___" + json.dumps(output) + "___PFL_INSPECT_END___")
"""


def inspect_mesh(local_model_dir, asset_id=""):
    """Запускает фоновый Blender и возвращает структурированный отчет валидации."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if len(blend_files) == 0:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": "No .blend file found in folder", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None, "volume": None}
        }
    if len(blend_files) > 1:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": f"Multiple .blend files found ({len(blend_files)}). Leave strictly one", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None, "volume": None}
        }

    blend_path = os.path.join(local_model_dir, blend_files[0])
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")
    if not blender_exe or not os.path.exists(blender_exe):
        return {
            "has_blockers": True,
            "items": [{"name": "Blender Executable", "status": "error", "verdict": f"BLENDER_PATH invalid: {blender_exe}", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None, "volume": None}
        }

    script_code = (
        BLENDER_INSPECT_SCRIPT
        .replace("__MIN_TRIS__", str(MIN_TRIANGLES))
        .replace("__MAX_TRIS__", str(MAX_TRIANGLES))
        .replace("__ASSET_ID__", asset_id)
    )
    cmd = [blender_exe, "-b", blend_path, "--python-expr", script_code]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")

    out_str = proc.stdout
    if "___PFL_INSPECT_START___" in out_str and "___PFL_INSPECT_END___" in out_str:
        raw_json = out_str.split("___PFL_INSPECT_START___")[1].split("___PFL_INSPECT_END___")[0]
        try:
            report = json.loads(raw_json)
            # В начало списка вставляем успешный файл
            report["items"].insert(0, {
                "name": "Blend File",
                "status": "ok",
                "verdict": f"Found '{blend_files[0]}'",
                "can_fix": False,
                "action": ""
            })
            return report
        except Exception as e:
            pass

    return {
        "has_blockers": True,
        "items": [{"name": "Inspection", "status": "error", "verdict": f"Failed to parse report: {proc.stderr or proc.stdout}", "can_fix": False, "action": ""}],
        "metrics": {"length": None, "mass": None, "volume": None}
    }


def fix_mesh_issue(local_model_dir, asset_id, action_name):
    """Выполняет точечное исправление предупреждений или финальную стандартизацию при Submit."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if not blend_files:
        return False, "No .blend file to fix"

    old_blend_path = os.path.join(local_model_dir, blend_files[0])
    target_blend_path = os.path.join(local_model_dir, f"{asset_id}.blend")
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")

    fix_script = f"""
import bpy, os

action = "{action_name}"
asset_id = "{asset_id}"

valid_names = {{'model', asset_id.lower()}}
model_obj = next((o for o in bpy.data.objects if o.type == 'MESH' and o.name.lower() in valid_names), None)
eyes_obj = next((o for o in bpy.data.objects if o.name.lower() == "eyes" and o != model_obj), None)
expected_skel_name = f"{{asset_id}}_skeletal.webp".lower()
empty_ref = next(
    (o for o in bpy.data.objects
     if o.type == 'EMPTY' and o.empty_display_type == 'IMAGE' and o.data
     and (o.data.filepath or "").replace("\\\\", "/").split("/")[-1].lower() == expected_skel_name),
    None
)

if model_obj:
    bpy.context.view_layer.objects.active = model_obj
    model_obj.select_set(True)

    if action in ("fix_transforms", "fix_all"):
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)

    if action in ("fix_subdiv", "fix_all"):
        for m in model_obj.modifiers:
            if m.type == 'SUBSURF':
                m.levels = 0

    if action in ("fix_normals", "fix_all"):
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.mesh.normals_make_consistent(inside=False)
        bpy.ops.object.mode_set(mode='OBJECT')

    # Финальная стандартизация и ТОТАЛЬНАЯ зачистка сцены перед архивацией
    if action == "standardize":
        model_obj.name = asset_id
        if model_obj.data:
            model_obj.data.name = asset_id

        # 1. Создаем или находим целевую коллекцию asset_id
        target_col = bpy.data.collections.get(asset_id)
        if not target_col:
            target_col = bpy.data.collections.new(asset_id)
            bpy.context.scene.collection.children.link(target_col)

        # 2. Белый список объектов, которые ИМЕЮТ ПРАВО жить в файле
        keep_objects = set([model_obj])
        if eyes_obj:
            keep_objects.add(eyes_obj)
        if empty_ref:
            keep_objects.add(empty_ref)

        # 3. Физически удаляем из сцены все остальные посторонние объекты (кубы, камеры, лампы, левые пустышки)
        for obj in list(bpy.data.objects):
            if obj not in keep_objects:
                bpy.data.objects.remove(obj, do_unlink=True)

        # 4. Удаляем все остальные коллекции (Collection, Apatosaurus и т.д.)
        for col in list(bpy.data.collections):
            if col != target_col:
                bpy.data.collections.remove(col)

        # 5. Кладем выжившие объекты строго внутрь target_col
        for obj in keep_objects:
            for c in list(obj.users_collection):
                c.objects.unlink(obj)
            target_col.objects.link(obj)

        # Стандартизируем сам скелетный референс внутри коллекции
        if empty_ref:
            empty_ref.name = f"{{asset_id}}_skeletal"
            img = empty_ref.data
            img.name = f"{{asset_id}}_skeletal.webp"
            img.filepath = f"//skeletal/{{asset_id}}_skeletal.webp"
            try:
                img.reload()
            except Exception:
                pass

        # 6. Очистка неиспользуемых блоков данных (мусора), чтобы уменьшить вес файла
        for _ in range(3):
            for block_list in (bpy.data.meshes, bpy.data.cameras, bpy.data.lights, bpy.data.materials):
                for block in list(block_list):
                    if block.users == 0:
                        block_list.remove(block)

if action in ("fix_ref_path", "fix_all", "standardize") and empty_ref:
    img = empty_ref.data
    img.name = f"{{asset_id}}_skeletal.webp"
    img.filepath = f"//skeletal/{{asset_id}}_skeletal.webp"
    try:
        img.reload()
    except Exception:
        pass

bpy.ops.wm.save_as_mainfile(filepath=bpy.data.filepath, compress=False)
"""
    try:
        subprocess.run([blender_exe, "-b", old_blend_path, "--python-expr", fix_script], check=True, capture_output=True)

        # Переименовываем файл на диске ТОЛЬКО при финальной стандартизации
        if action_name == "standardize" and old_blend_path != target_blend_path:
            if os.path.exists(target_blend_path):
                os.remove(target_blend_path)
            os.rename(old_blend_path, target_blend_path)
            check_path = target_blend_path
        else:
            check_path = old_blend_path

        for n in range(1, 6):
            bak = f"{check_path}{n}"
            if os.path.exists(bak):
                try:
                    os.remove(bak)
                except Exception:
                    pass

        return True, "Done"
    except subprocess.CalledProcessError as e:
        return False, f"Blender error: {e.stderr or e.stdout}"


# ==============================================================================
# ПРЕДПОЛЕТНАЯ ВАЛИДАЦИЯ ЭТАПА TEXTURE
# ==============================================================================

BLENDER_TEXTURE_INSPECT_SCRIPT = r"""
import bpy, bmesh, json, os

def find_upstream_images(socket, visited=None):
    if visited is None:
        visited = set()
    imgs = []
    if not socket or not socket.is_linked:
        return imgs
    for link in socket.links:
        node = link.from_node
        if node in visited:
            continue
        visited.add(node)
        if node.type == 'TEX_IMAGE' and node.image:
            imgs.append(node.image)
        for inp in node.inputs:
            imgs.extend(find_upstream_images(inp, visited))
    return imgs

def run_tex_inspection():
    res = {
        "items": [],
        "has_blockers": False
    }

    asset_id = "__ASSET_ID__"
    max_dim = __MAX_TEX_DIM__
    valid_body_names = {'model', asset_id.lower()}
    valid_groom_names = {'groom', f"{asset_id}_groom".lower()}

    mesh_objs = [o for o in bpy.data.objects if o.type == 'MESH']
    body_obj = next((o for o in mesh_objs if o.name.lower() in valid_body_names), None)

    if not body_obj:
        res["items"].append({
            "name": "Body Integrity",
            "status": "error",
            "verdict": f"Body mesh ('Model' or '{asset_id}') not found",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True
        return res

    # 1. Быстрая проверка целостности тела (Manifold + Scale)
    bm = bmesh.new()
    bm.from_mesh(body_obj.data)
    is_manifold = all(e.is_manifold for e in bm.edges) and not any(v.is_wire for v in bm.verts)
    bm.free()
    scale_ok = all(abs(s - 1.0) < 0.001 for s in body_obj.scale)

    if is_manifold and scale_ok:
        res["items"].append({
            "name": "Body Integrity",
            "status": "ok",
            "verdict": f"'{body_obj.name}' preserved, manifold & scaled",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
    else:
        reasons = []
        if not is_manifold: reasons.append("mesh is non-manifold (holes)")
        if not scale_ok: reasons.append("scale != (1,1,1)")
        res["items"].append({
            "name": "Body Integrity",
            "status": "error",
            "verdict": ", ".join(reasons),
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True

    # 2. Проверка количества мешей и Groom (перья/мех)
    other_meshes = [o for o in mesh_objs if o != body_obj]
    groom_obj = None

    if len(other_meshes) == 0:
        res["items"].append({
            "name": "Groom Hierarchy",
            "status": "ok",
            "verdict": "N/A (Smooth / Scaled skin)",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
    elif len(other_meshes) == 1:
        cand = other_meshes[0]
        if cand.name.lower() in valid_groom_names:
            groom_obj = cand
            if cand.parent == body_obj:
                res["items"].append({
                    "name": "Groom Hierarchy",
                    "status": "ok",
                    "verdict": f"'{cand.name}' is child of body",
                    "can_fix": False, "btn_text": "Fix", "action": ""
                })
            else:
                res["items"].append({
                    "name": "Groom Hierarchy",
                    "status": "warning",
                    "verdict": f"'{cand.name}' is not parented to body",
                    "can_fix": True, "btn_text": "Fix", "action": "fix_groom_parent"
                })
        else:
            res["items"].append({
                "name": "Secondary Mesh",
                "status": "warning",
                "verdict": f"Found '{cand.name}'. Assign as Groom?",
                "can_fix": True, "btn_text": "Assign", "action": "assign_groom"
            })
            res["has_blockers"] = True  # Пока явно не назначили или не удалили, пушить нельзя
    else:
        names = ", ".join(o.name for o in other_meshes[:4])
        res["items"].append({
            "name": "Scene Meshes",
            "status": "error",
            "verdict": f"Found {len(mesh_objs)} meshes ({names}). Only Body + optional Groom allowed",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True

    # 3. Проверка UV-развертки
    body_uv_ok = len(body_obj.data.uv_layers) > 0
    groom_uv_ok = True if not groom_obj else (len(groom_obj.data.uv_layers) > 0)

    if body_uv_ok and groom_uv_ok:
        res["items"].append({
            "name": "UV Mapping",
            "status": "ok",
            "verdict": f"Valid UV layer(s) detected",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
    else:
        missing = []
        if not body_uv_ok: missing.append(body_obj.name)
        if not groom_uv_ok: missing.append(groom_obj.name)
        res["items"].append({
            "name": "UV Mapping",
            "status": "error",
            "verdict": f"Missing UV map on: {', '.join(missing)}",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True

    # 4. Проверка PBR-материала и подключенных слотов
    mats = [slot.material for slot in body_obj.material_slots if slot.material]
    if groom_obj:
        mats.extend([slot.material for slot in groom_obj.material_slots if slot.material])

    bsdf_nodes = []
    for mat in mats:
        if mat.use_nodes and mat.node_tree:
            for n in mat.node_tree.nodes:
                if n.type == 'BSDF_PRINCIPLED':
                    bsdf_nodes.append(n)

    role_images = {"base": [], "rough": [], "norm": []}
    for bsdf in bsdf_nodes:
        role_images["base"].extend(find_upstream_images(bsdf.inputs.get("Base Color")))
        role_images["rough"].extend(find_upstream_images(bsdf.inputs.get("Roughness")))
        role_images["norm"].extend(find_upstream_images(bsdf.inputs.get("Normal")))

    all_used_imgs = list({img for lst in role_images.values() for img in lst})

    if not bsdf_nodes:
        res["items"].append({
            "name": "Material Setup",
            "status": "error",
            "verdict": "No Principled BSDF material assigned to mesh",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True
    else:
        missing_slots = [k for k in ("base", "rough", "norm") if not role_images[k]]
        if missing_slots:
            res["items"].append({
                "name": "Material Setup",
                "status": "error",
                "verdict": f"Missing shader texture links: {', '.join(missing_slots)}",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })
            res["has_blockers"] = True
        else:
            res["items"].append({
                "name": "Material Setup",
                "status": "ok",
                "verdict": f"Principled BSDF ready ({len(set(mats))} mat, all 3 maps linked)",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })

    # 5. Проверка Color Space (sRGB / Non-Color)
    if not all_used_imgs:
        res["items"].append({
            "name": "Color Spaces",
            "status": "error",
            "verdict": "No textures linked in shader",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True
    else:
        cs_errors = []
        for img in role_images["base"]:
            if img.colorspace_settings.name != "sRGB":
                cs_errors.append(f"{img.name} (must be sRGB)")
        for role in ("rough", "norm"):
            for img in role_images[role]:
                if img.colorspace_settings.name != "Non-Color":
                    cs_errors.append(f"{img.name} (must be Non-Color)")

        if not cs_errors:
            res["items"].append({
                "name": "Color Spaces",
                "status": "ok",
                "verdict": "sRGB (base) & Non-Color (rough/norm) valid",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })
        else:
            res["items"].append({
                "name": "Color Spaces",
                "status": "warning",
                "verdict": "; ".join(cs_errors[:2]),
                "can_fix": True, "btn_text": "Fix", "action": "fix_colorspace"
            })

    # 6. Проверка на вшитые (Packed) картинки во всем .blend
    packed_imgs = [
        img for img in bpy.data.images
        if img.packed_file is not None and img.name not in ("Render Result", "Viewer Node")
    ]
    if not packed_imgs:
        res["items"].append({
            "name": "Packed Resources",
            "status": "ok",
            "verdict": "No packed textures inside .blend",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
    else:
        res["items"].append({
            "name": "Packed Resources",
            "status": "warning",
            "verdict": f"{len(packed_imgs)} texture(s) packed inside .blend",
            "can_fix": True, "btn_text": "Fix", "action": "fix_unpack"
        })

    # 7. Проверка относительных путей //textures/
    if not all_used_imgs:
        res["items"].append({
            "name": "Texture Paths",
            "status": "error",
            "verdict": "No textures linked in shader",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        res["has_blockers"] = True
    else:
        bad_paths = []
        for img in all_used_imgs:
            if img.packed_file is not None:
                continue
            fp = (img.filepath or "").replace("\\", "/")
            abs_fp = bpy.path.abspath(img.filepath)
            if not fp.startswith("//textures/") or not os.path.isfile(abs_fp):
                bad_paths.append(img.name)

        if not bad_paths:
            res["items"].append({
                "name": "Texture Paths",
                "status": "ok",
                "verdict": "Relative //textures/ paths valid",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })
        else:
            res["items"].append({
                "name": "Texture Paths",
                "status": "warning",
                "verdict": f"Invalid/absolute paths: {', '.join(bad_paths[:3])}",
                "can_fix": True, "btn_text": "Fix", "action": "fix_tex_paths"
            })

    return res

out = run_tex_inspection()
print("___PFL_TEX_START___" + json.dumps(out) + "___PFL_TEX_END___")
"""


def _find_core_maps(textures_dir, asset_id):
    """Ищет файлы base, rough, norm (или {asset_id}_base и т.д.) в папке textures/."""
    found = {"base": None, "rough": None, "norm": None}
    if not os.path.isdir(textures_dir):
        return found

    allowed_exts = (".png", ".jpg", ".jpeg", ".webp")
    for fname in os.listdir(textures_dir):
        stem, ext = os.path.splitext(fname)
        if ext.lower() not in allowed_exts:
            continue
        s_low = stem.lower()
        for key in ("base", "rough", "norm"):
            if s_low == key or s_low == f"{asset_id.lower()}_{key}":
                # Приоритет свежим/webp или первому найденному
                if found[key] is None or ext.lower() == ".webp":
                    found[key] = os.path.join(textures_dir, fname)
    return found


def inspect_texture(local_model_dir, asset_id=""):
    """Запускает полную проверку этапа texture (.blend + папка textures/)."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if len(blend_files) == 0:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": "No .blend file found in folder", "can_fix": False, "btn_text": "Fix", "action": ""}]
        }
    if len(blend_files) > 1:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": f"Multiple .blend files ({len(blend_files)}). Leave strictly one", "can_fix": False, "btn_text": "Fix", "action": ""}]
        }

    blend_path = os.path.join(local_model_dir, blend_files[0])
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")
    if not blender_exe or not os.path.exists(blender_exe):
        return {
            "has_blockers": True,
            "items": [{"name": "Blender Executable", "status": "error", "verdict": f"BLENDER_PATH invalid: {blender_exe}", "can_fix": False, "btn_text": "Fix", "action": ""}]
        }

    # 1. Инспекция внутри Blender
    script_code = (
        BLENDER_TEXTURE_INSPECT_SCRIPT
        .replace("__ASSET_ID__", asset_id)
        .replace("__MAX_TEX_DIM__", str(TEXTURE_MAX_DIM))
    )
    proc = subprocess.run([blender_exe, "-b", blend_path, "--python-expr", script_code], capture_output=True, text=True, encoding="utf-8")

    out_str = proc.stdout
    if "___PFL_TEX_START___" not in out_str or "___PFL_TEX_END___" not in out_str:
        return {
            "has_blockers": True,
            "items": [{"name": "Inspection", "status": "error", "verdict": f"Blender failed: {proc.stderr or proc.stdout}", "can_fix": False, "btn_text": "Fix", "action": ""}]
        }

    raw_json = out_str.split("___PFL_TEX_START___")[1].split("___PFL_TEX_END___")[0]
    report = json.loads(raw_json)
    report["items"].insert(0, {
        "name": "Blend File", "status": "ok", "verdict": f"Found '{blend_files[0]}'",
        "can_fix": False, "btn_text": "Fix", "action": ""
    })

    # 2. Проверка наличия 3 карт (base, rough, norm) и их разрешения в папке textures/
    textures_dir = os.path.join(local_model_dir, "textures")
    maps = _find_core_maps(textures_dir, asset_id)
    missing_maps = [k for k, v in maps.items() if v is None]

    if not missing_maps:
        report["items"].append({
            "name": "Core Maps", "status": "ok", "verdict": "Found 'base', 'rough', 'norm' in textures/",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
    else:
        report["items"].append({
            "name": "Core Maps", "status": "error", "verdict": f"Missing in textures/: {', '.join(missing_maps)}",
            "can_fix": False, "btn_text": "Fix", "action": ""
        })
        report["has_blockers"] = True

    # Проверка разрешения <= 4096 px (защита от 8K)
    if Image is not None:
        oversized = []
        dims_seen = set()
        for k, path in maps.items():
            if not path or not os.path.isfile(path):
                continue
            try:
                with Image.open(path) as im:
                    w, h = im.size
                dims_seen.add(f"{w}x{h}")
                if max(w, h) > TEXTURE_MAX_DIM:
                    oversized.append(f"{k} ({w}x{h})")
            except Exception:
                pass

        if oversized:
            report["items"].append({
                "name": "Resolution", "status": "error",
                "verdict": f"Exceeds {TEXTURE_MAX_DIM}px limit: {', '.join(oversized)}",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })
            report["has_blockers"] = True
        elif dims_seen:
            report["items"].append({
                "name": "Resolution", "status": "ok",
                "verdict": f"Valid ({', '.join(sorted(dims_seen))}, max <= {TEXTURE_MAX_DIM})",
                "can_fix": False, "btn_text": "Fix", "action": ""
            })

    return report


def fix_texture_issue(local_model_dir, asset_id, action_name):
    """Выполняет фиксы для этапа texture (assign_groom идет ТОЛЬКО отдельно, не в fix_all)."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if not blend_files:
        return False, "No .blend file found"

    blend_path = os.path.join(local_model_dir, blend_files[0])
    textures_dir = os.path.join(local_model_dir, "textures")
    os.makedirs(textures_dir, exist_ok=True)
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")

    fix_script = f"""
import bpy, os, shutil

action = "{action_name}"
asset_id = "{asset_id}"
textures_dir = r"{textures_dir}"

valid_body_names = {{'model', asset_id.lower()}}
valid_groom_names = {{'groom', f"{{asset_id}}_groom".lower()}}

mesh_objs = [o for o in bpy.data.objects if o.type == 'MESH']
body_obj = next((o for o in mesh_objs if o.name.lower() in valid_body_names), None)
other_meshes = [o for o in mesh_objs if o != body_obj]

def find_upstream_images(socket, visited=None):
    if visited is None: visited = set()
    imgs = []
    if not socket or not socket.is_linked: return imgs
    for link in socket.links:
        node = link.from_node
        if node in visited: continue
        visited.add(node)
        if node.type == 'TEX_IMAGE' and node.image: imgs.append(node.image)
        for inp in node.inputs: imgs.extend(find_upstream_images(inp, visited))
    return imgs

# 1. Назначение 2-го меша как Groom (СТРОГО по отдельной кнопке Assign)
if action == "assign_groom" and body_obj and len(other_meshes) == 1:
    cand = other_meshes[0]
    cand.name = "Groom"
    cand.parent = body_obj
    cand.matrix_parent_inverse = body_obj.matrix_world.inverted()

# 2. Привязка уже названного Groom к телу
if action in ("fix_groom_parent", "fix_all") and body_obj and len(other_meshes) == 1:
    cand = other_meshes[0]
    if cand.name.lower() in valid_groom_names and cand.parent != body_obj:
        cand.parent = body_obj
        cand.matrix_parent_inverse = body_obj.matrix_world.inverted()

# Собираем материалы
mats = []
if body_obj:
    mats.extend([s.material for s in body_obj.material_slots if s.material])
for o in other_meshes:
    if o.name.lower() in valid_groom_names:
        mats.extend([s.material for s in o.material_slots if s.material])

bsdf_nodes = []
for mat in mats:
    if mat.use_nodes and mat.node_tree:
        for n in mat.node_tree.nodes:
            if n.type == 'BSDF_PRINCIPLED':
                bsdf_nodes.append(n)

role_images = {{"base": [], "rough": [], "norm": []}}
for bsdf in bsdf_nodes:
    role_images["base"].extend(find_upstream_images(bsdf.inputs.get("Base Color")))
    role_images["rough"].extend(find_upstream_images(bsdf.inputs.get("Roughness")))
    role_images["norm"].extend(find_upstream_images(bsdf.inputs.get("Normal")))

all_used_imgs = list({{img for lst in role_images.values() for img in lst}})

# 3. Исправление Color Space
if action in ("fix_colorspace", "fix_all"):
    for img in role_images["base"]:
        img.colorspace_settings.name = "sRGB"
    for role in ("rough", "norm"):
        for img in role_images[role]:
            img.colorspace_settings.name = "Non-Color"

# 4. Распаковка вшитых текстур
if action in ("fix_unpack", "fix_all"):
    for img in all_used_imgs:
        if img.packed_file is not None:
            fname = os.path.basename(img.filepath) or f"{{img.name}}.png"
            img.filepath = f"//textures/{{fname}}"
            try:
                img.unpack(method='WRITE_LOCAL')
            except Exception:
                pass

# 5. Перевод путей в относительные //textures/
if action in ("fix_tex_paths", "fix_all"):
    for img in all_used_imgs:
        if img.packed_file is not None:
            continue
        abs_fp = bpy.path.abspath(img.filepath)
        fname = os.path.basename(abs_fp or img.filepath or img.name)
        target_fp = os.path.join(textures_dir, fname)
        if abs_fp and os.path.isfile(abs_fp) and os.path.abspath(abs_fp) != os.path.abspath(target_fp):
            shutil.copy2(abs_fp, target_fp)
        img.filepath = f"//textures/{{fname}}"
        try:
            img.reload()
        except Exception:
            pass

bpy.ops.wm.save_as_mainfile(filepath=bpy.data.filepath, compress=False)
"""
    try:
        subprocess.run([blender_exe, "-b", blend_path, "--python-expr", fix_script], check=True, capture_output=True)
        for n in range(1, 6):
            bak = f"{blend_path}{n}"
            if os.path.exists(bak):
                try: os.remove(bak)
                except: pass
        return True, "Done"
    except subprocess.CalledProcessError as e:
        return False, f"Fix failed: {e.stderr or e.stdout}"


def standardize_texture(local_model_dir, asset_id):
    """
    Финальная стандартизация перед упаковкой этапа texture:
    1. Перегоняет base/rough/norm в {asset_id}_base.webp, _rough.webp, _norm.webp (WebP Lossless).
    2. Удаляет старые неподготовленные копии в textures/.
    3. Стандартизирует имена внутри .blend (Body -> {asset_id}, Groom -> {asset_id}_groom, пути //textures/*.webp) и сохраняет с compress=False.
    4. Переименовывает .blend в {asset_id}.blend.
    """
    if Image is None:
        return False, "Pillow is not installed. Run: pip install pillow"

    textures_dir = os.path.join(local_model_dir, "textures")
    maps = _find_core_maps(textures_dir, asset_id)
    if any(v is None for v in maps.values()):
        return False, "Missing core texture maps (base, rough, norm) in textures/"

    # 1. Конвертация в {asset_id}_{key}.webp
    final_tex_paths = {}
    for key, src_path in maps.items():
        dst_name = f"{asset_id}_{key}.webp"
        dst_path = os.path.join(textures_dir, dst_name)
        ext = os.path.splitext(src_path)[1].lower()
        try:
            with Image.open(src_path) as im:
                im.load()
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                if ext in (".png", ".webp"):
                    im.save(dst_path, format="WEBP", lossless=True, method=6)
                else:
                    im.save(dst_path, format="WEBP", quality=95, method=6)
            if os.path.abspath(src_path) != os.path.abspath(dst_path) and os.path.exists(src_path):
                os.remove(src_path)
            final_tex_paths[key] = dst_name
        except Exception as e:
            return False, f"Failed to convert {key} texture to WebP: {e}"

    # Удаляем неподключенный мусор из textures/, оставляя только 3 эталонные карты
    keep_names = set(final_tex_paths.values())
    for fname in os.listdir(textures_dir):
        if fname not in keep_names:
            p = os.path.join(textures_dir, fname)
            if os.path.isfile(p):
                try: os.remove(p)
                except: pass

    # 2. Обновление .blend (имена объектов, коллекции, ссылки на новые .webp, compress=False)
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if not blend_files:
        return False, "No .blend file found"

    old_blend_path = os.path.join(local_model_dir, blend_files[0])
    target_blend_path = os.path.join(local_model_dir, f"{asset_id}.blend")
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")

    std_script = f"""
import bpy, os

asset_id = "{asset_id}"
valid_body_names = {{'model', asset_id.lower()}}
valid_groom_names = {{'groom', f"{{asset_id}}_groom".lower()}}

mesh_objs = [o for o in bpy.data.objects if o.type == 'MESH']
body_obj = next((o for o in mesh_objs if o.name.lower() in valid_body_names), None)
groom_obj = next((o for o in mesh_objs if o != body_obj and o.name.lower() in valid_groom_names), None)
empty_ref = next((o for o in bpy.data.objects if o.type == 'EMPTY' and o.empty_display_type == 'IMAGE' and o.data), None)

target_col = bpy.data.collections.get(asset_id)
if not target_col:
    target_col = bpy.data.collections.new(asset_id)
    bpy.context.scene.collection.children.link(target_col)

if body_obj:
    body_obj.name = asset_id
    if body_obj.data: body_obj.data.name = asset_id
    for c in list(body_obj.users_collection): c.objects.unlink(body_obj)
    target_col.objects.link(body_obj)

if groom_obj:
    groom_obj.name = f"{{asset_id}}_groom"
    if groom_obj.data: groom_obj.data.name = f"{{asset_id}}_groom"
    if body_obj and groom_obj.parent != body_obj:
        groom_obj.parent = body_obj
        groom_obj.matrix_parent_inverse = body_obj.matrix_world.inverted()
    for c in list(groom_obj.users_collection): c.objects.unlink(groom_obj)
    target_col.objects.link(groom_obj)

if empty_ref:
    for c in list(empty_ref.users_collection): c.objects.unlink(empty_ref)
    target_col.objects.link(empty_ref)

def find_upstream_images(socket, visited=None):
    if visited is None: visited = set()
    imgs = []
    if not socket or not socket.is_linked: return imgs
    for link in socket.links:
        node = link.from_node
        if node in visited: continue
        visited.add(node)
        if node.type == 'TEX_IMAGE' and node.image: imgs.append(node.image)
        for inp in node.inputs: imgs.extend(find_upstream_images(inp, visited))
    return imgs

mats = []
if body_obj: mats.extend([s.material for s in body_obj.material_slots if s.material])
if groom_obj: mats.extend([s.material for s in groom_obj.material_slots if s.material])

for mat in mats:
    if not mat.use_nodes or not mat.node_tree: continue
    for n in mat.node_tree.nodes:
        if n.type == 'BSDF_PRINCIPLED':
            for img in find_upstream_images(n.inputs.get("Base Color")):
                img.filepath = f"//textures/{{asset_id}}_base.webp"
                img.colorspace_settings.name = "sRGB"
                try: img.reload()
                except: pass
            for img in find_upstream_images(n.inputs.get("Roughness")):
                img.filepath = f"//textures/{{asset_id}}_rough.webp"
                img.colorspace_settings.name = "Non-Color"
                try: img.reload()
                except: pass
            for img in find_upstream_images(n.inputs.get("Normal")):
                img.filepath = f"//textures/{{asset_id}}_norm.webp"
                img.colorspace_settings.name = "Non-Color"
                try: img.reload()
                except: pass

bpy.ops.wm.save_as_mainfile(filepath=bpy.data.filepath, compress=False)
"""
    try:
        subprocess.run([blender_exe, "-b", old_blend_path, "--python-expr", std_script], check=True, capture_output=True)
        if old_blend_path != target_blend_path:
            if os.path.exists(target_blend_path):
                os.remove(target_blend_path)
            os.rename(old_blend_path, target_blend_path)

        for n in range(1, 6):
            bak = f"{target_blend_path}{n}"
            if os.path.exists(bak):
                try: os.remove(bak)
                except: pass

        return True, "Textures standardized to WebP & relinked"
    except subprocess.CalledProcessError as e:
        return False, f"Texture standardization failed: {e.stderr or e.stdout}"