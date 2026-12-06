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
# ПРЕДПОЛЕТНАЯ ВАЛИДАЦИЯ ЭТАПА MESH
# ==============================================================================

BLENDER_INSPECT_SCRIPT = r"""
import bpy, bmesh, mathutils, json, os, sys

def run_inspection():
    res = {
        "items": [],
        "has_blockers": False,
        "metrics": {"length": None, "mass": None}
    }

    # 1. Поиск объекта Model
    model_obj = next((o for o in bpy.data.objects if o.type == 'MESH' and o.name.lower() == 'model'), None)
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

    # Строгая зеркальная симметрия по оси X (KD-Tree, точность 1 мм)
    kd = mathutils.kdtree.KDTree(len(bm.verts))
    for i, v in enumerate(bm.verts):
        kd.insert(v.co, i)
    kd.balance()

    asym_count = 0
    for v in bm.verts:
        mirror_co = mathutils.Vector((-v.co.x, v.co.y, v.co.z))
        co, index, dist = kd.find(mirror_co)
        if dist > 0.001:
            asym_count += 1

    if asym_count == 0:
        res["items"].append({
            "name": "X-Symmetry", 
            "status": "ok", 
            "verdict": "Perfect mirror symmetry across X=0", 
            "can_fix": False, 
            "action": ""
        })
    else:
        res["items"].append({
            "name": "X-Symmetry", 
            "status": "error", 
            "verdict": f"{asym_count} asymmetric vertices detected", 
            "can_fix": False, 
            "action": ""
        })
        res["has_blockers"] = True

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
    empty_ref = next((o for o in bpy.data.objects if o.type == 'EMPTY' and o.empty_display_type == 'IMAGE' and o.data), None)
    if not empty_ref:
        res["items"].append({
            "name": "Skeletal Ref", 
            "status": "warning", 
            "verdict": "No Image Empty found in scene", 
            "can_fix": False, 
            "action": ""
        })
    else:
        ref_path = empty_ref.data.filepath
        if ref_path.startswith("//") or "skeletal" in ref_path.lower():
            res["items"].append({
                "name": "Skeletal Ref", 
                "status": "ok", 
                "verdict": "Relative path valid", 
                "can_fix": False, 
                "action": ""
            })
        else:
            res["items"].append({
                "name": "Skeletal Ref", 
                "status": "warning", 
                "verdict": "Absolute image path detected", 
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
        err_pct = settings.volume_error_pct

        if tot_mass > 0 and spine_len > 0 and err_pct <= 5.0:
            res["items"].append({
                "name": "BioMass Data", 
                "status": "ok", 
                "verdict": f"Mass: {tot_mass:,.1f} kg | Spine: {spine_len:.2f} m | Err: {err_pct:.1f}%", 
                "can_fix": False, 
                "action": ""
            })
            res["metrics"]["length"] = round(spine_len, 3)
            res["metrics"]["mass"] = round(tot_mass, 1)
        else:
            reasons = []
            if tot_mass <= 0: reasons.append("mass is 0")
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


def inspect_mesh(local_model_dir):
    """Запускает фоновый Blender и возвращает структурированный отчет валидации."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if len(blend_files) == 0:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": "No .blend file found in folder", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None}
        }
    if len(blend_files) > 1:
        return {
            "has_blockers": True,
            "items": [{"name": "Blend File", "status": "error", "verdict": f"Multiple .blend files found ({len(blend_files)}). Leave strictly one", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None}
        }

    blend_path = os.path.join(local_model_dir, blend_files[0])
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")
    if not blender_exe or not os.path.exists(blender_exe):
        return {
            "has_blockers": True,
            "items": [{"name": "Blender Executable", "status": "error", "verdict": f"BLENDER_PATH invalid: {blender_exe}", "can_fix": False, "action": ""}],
            "metrics": {"length": None, "mass": None}
        }

    script_code = (
        BLENDER_INSPECT_SCRIPT
        .replace("__MIN_TRIS__", str(MIN_TRIANGLES))
        .replace("__MAX_TRIS__", str(MAX_TRIANGLES))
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
        "metrics": {"length": None, "mass": None}
    }


def fix_mesh_issue(local_model_dir, asset_id, action_name):
    """Выполняет исправление ошибок или финальную стандартизацию в .blend файле."""
    blend_files = [f for f in os.listdir(local_model_dir) if f.lower().endswith(".blend")]
    if not blend_files:
        return False, "No .blend file to fix"

    old_blend_path = os.path.join(local_model_dir, blend_files[0])
    target_blend_path = os.path.join(local_model_dir, f"{asset_id}.blend")
    blender_exe = getattr(local_settings, "BLENDER_PATH", "")

    fix_script = f"""
import bpy, bmesh, os

action = "{action_name}"
asset_id = "{asset_id}"

model_obj = next((o for o in bpy.data.objects if o.type == 'MESH' and o.name.lower() == 'model'), None)
if not model_obj:
    model_obj = next((o for o in bpy.data.objects if o.type == 'MESH'), None)

if model_obj:
    bpy.context.view_layer.objects.active = model_obj
    model_obj.select_set(True)

    # 1. Авто-стандартизация имени меша и данных
    model_obj.name = asset_id
    if model_obj.data:
        model_obj.data.name = asset_id

    # 2. Авто-создание/переименование коллекции в asset_id
    target_col = bpy.data.collections.get(asset_id)
    if not target_col:
        target_col = bpy.data.collections.new(asset_id)
        bpy.context.scene.collection.children.link(target_col)

    for c in list(model_obj.users_collection):
        c.objects.unlink(model_obj)
    target_col.objects.link(model_obj)

    # 3. Дополнительные фиксы по запросу
    if action in ("fix_transforms", "fix_all", "standardize"):
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)

    if action in ("fix_subdiv", "fix_all", "standardize"):
        for m in model_obj.modifiers:
            if m.type == 'SUBSURF':
                m.levels = 0

    if action in ("fix_normals", "fix_all", "standardize"):
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.mesh.normals_make_consistent(inside=False)
        bpy.ops.object.mode_set(mode='OBJECT')

    if action in ("fix_ref_path", "fix_all", "standardize"):
        empty_ref = next((o for o in bpy.data.objects if o.type == 'EMPTY' and o.empty_display_type == 'IMAGE' and o.data), None)
        if empty_ref:
            img = empty_ref.data
            std_ref = f"//skeletal/{asset_id}_skeletal.webp"
            img.filepath = std_ref
            try: img.reload()
            except: pass

bpy.ops.wm.save_as_mainfile(filepath=bpy.data.filepath, compress=False)
"""
    try:
        subprocess.run([blender_exe, "-b", old_blend_path, "--python-expr", fix_script], check=True, capture_output=True)
        
        # Если имя файла отличалось от asset_id.blend, переименовываем файл на диске
        if old_blend_path != target_blend_path:
            if os.path.exists(target_blend_path):
                os.remove(target_blend_path)
            os.rename(old_blend_path, target_blend_path)

        # Чистим бэкапы
        for n in range(1, 6):
            bak = f"{target_blend_path}{n}"
            if os.path.exists(bak):
                try: os.remove(bak)
                except: pass

        return True, "Standardized and fixed successfully"
    except subprocess.CalledProcessError as e:
        return False, f"Standardization failed: {e.stderr or e.stdout}"