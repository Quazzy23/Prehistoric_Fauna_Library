import sys
sys.dont_write_bytecode = True

import os
import shutil
import tarfile
import tempfile
import config
import local_settings

try:
    from PIL import Image
except ImportError:
    Image = None

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MOCK_STORAGE_DIR = os.path.join(BASE_DIR, "storage_mock", config.RESEARCH_MODE)

# Глушим tqdm-прогрессбары и служебный шум huggingface_hub
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_VERBOSITY", "error")


def _silence_hf():
    try:
        from huggingface_hub.utils import disable_progress_bars
        disable_progress_bars()
    except Exception:
        pass
    try:
        import logging
        logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
    except Exception:
        pass

# ============================ STORAGE BACKEND ============================
# "local" -> storage_mock (быстрая локальная отладка)
# "hf"    -> Hugging Face dataset (полная отладка)
STORAGE_BACKEND = "local"
HF_REPO_ID = "Quazzy/pfl-storage-debug"
HF_REPO_TYPE = "dataset"
HF_REVISION = "main"
# Токен берётся из local_settings.HF_TOKEN (fallback: переменная окружения HF_TOKEN)
# =======================================================================

def _hf_token():
    token = getattr(local_settings, "HF_TOKEN", "") or os.environ.get("HF_TOKEN", "")
    return token.strip() or None


def get_asset_paths(asset_id, genus):
    """Возвращает пути к архиву .tar.zst и превью .webp в хранилище."""
    storage_genus_dir = os.path.join(MOCK_STORAGE_DIR, genus)
    tar_path = os.path.join(storage_genus_dir, f"{asset_id}.tar.zst")
    webp_path = os.path.join(storage_genus_dir, f"{asset_id}.webp")
    return storage_genus_dir, tar_path, webp_path


def _add_whitelist_to_tar(tar, local_model_dir, include_textures=False):
    for root, _, files in os.walk(local_model_dir):
        for file in files:
            file_path = os.path.join(root, file)
            rel_path = os.path.relpath(file_path, local_model_dir)
            parts = rel_path.split(os.sep)

            is_valid_blend = file.lower().endswith(".blend")
            is_texture = include_textures and "textures" in parts
            is_skeletal = "skeletal" in parts

            if is_valid_blend or is_texture or is_skeletal:
                tar.add(file_path, arcname=rel_path)


def _write_tar_zst(tar_path, local_model_dir, include_textures=False):
    try:
        with tarfile.open(tar_path, "w:zst") as tar:
            _add_whitelist_to_tar(tar, local_model_dir, include_textures=include_textures)
    except tarfile.CompressionError:
        import zstandard as zstd # type: ignore
        cctx = zstd.ZstdCompressor(level=10)
        with open(tar_path, "wb") as fh:
            with cctx.stream_writer(fh) as compressor:
                with tarfile.open(fileobj=compressor, mode="w|") as tar:
                    _add_whitelist_to_tar(tar, local_model_dir, include_textures=include_textures)


def _read_tar_zst(tar_path, target_dir):
    try:
        with tarfile.open(tar_path, "r:zst") as tar:
            tar.extractall(target_dir)
    except tarfile.CompressionError:
        import zstandard as zstd # type: ignore
        dctx = zstd.ZstdDecompressor()
        with open(tar_path, "rb") as fh:
            with dctx.stream_reader(fh) as reader:
                with tarfile.open(fileobj=reader, mode="r|") as tar:
                    tar.extractall(target_dir)


def export_preview_webp(local_model_dir, webp_out_path):
    """Если в корне папки вида есть картинка превью — сохраняет её как легкий 640x640 WebP."""
    if not os.path.isdir(local_model_dir) or Image is None:
        return
    for f in os.listdir(local_model_dir):
        if f.lower().endswith((".webp", ".png", ".jpg", ".jpeg")):
            src = os.path.join(local_model_dir, f)
            try:
                with Image.open(src) as im:
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGB")
                    im.thumbnail((640, 640))
                    im.save(webp_out_path, format="WEBP", quality=85)
            except Exception as e:
                print(f"[WARNING] Preview export skipped: {e}")
            break


def _hf_repo_paths(asset_id, genus):
    """Repo-relative пути в HF dataset: <mode>/<Genus>/<asset>.tar.zst и .webp."""
    rel = f"{config.RESEARCH_MODE}/{genus}/{asset_id}"
    return f"{rel}.tar.zst", f"{rel}.webp"


def _push_asset_hf(asset_id, genus, local_model_dir, include_textures=False):
    try:
        from huggingface_hub import HfApi
    except ImportError as e:
        return False, f"huggingface_hub is not installed: {e}"
    _silence_hf()

    tar_rel, webp_rel = _hf_repo_paths(asset_id, genus)
    tmp_dir = tempfile.mkdtemp(prefix="pfl_hf_push_")
    tmp_tar = os.path.join(tmp_dir, f"{asset_id}.tar.zst")
    tmp_webp = os.path.join(tmp_dir, f"{asset_id}.webp")

    try:
        _write_tar_zst(tmp_tar, local_model_dir, include_textures=include_textures)
        size_kb = os.path.getsize(tmp_tar) / 1024
        export_preview_webp(local_model_dir, tmp_webp)

        api = HfApi(token=_hf_token())
        api.upload_file(
            path_or_fileobj=tmp_tar, path_in_repo=tar_rel,
            repo_id=HF_REPO_ID, repo_type=HF_REPO_TYPE, revision=HF_REVISION,
        )
        if os.path.exists(tmp_webp):
            api.upload_file(
                path_or_fileobj=tmp_webp, path_in_repo=webp_rel,
                repo_id=HF_REPO_ID, repo_type=HF_REPO_TYPE, revision=HF_REVISION,
            )
        return True, f"Pushed {tar_rel} to HF ({size_kb:.0f} KB)"
    except Exception as e:
        return False, f"HF push failed: {e}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def push_asset(asset_id, genus, local_model_dir, include_textures=False):
    """Пакует whitelist (*.blend, skeletal/*, при include_textures — textures/*) в .tar.zst и пушит в выбранный backend."""
    if not os.path.exists(local_model_dir):
        return False, f"Local model directory not found: {local_model_dir}"

    if STORAGE_BACKEND == "hf":
        return _push_asset_hf(asset_id, genus, local_model_dir, include_textures=include_textures)

    _, tar_path, webp_path = get_asset_paths(asset_id, genus)
    os.makedirs(os.path.dirname(tar_path), exist_ok=True)
    tmp_tar = f"{tar_path}.tmp"

    try:
        _write_tar_zst(tmp_tar, local_model_dir, include_textures=include_textures)
        size_kb = os.path.getsize(tmp_tar) / 1024
        os.replace(tmp_tar, tar_path)
    except Exception as e:
        if os.path.exists(tmp_tar):
            os.remove(tmp_tar)
        return False, f"Failed to pack .tar.zst: {e}"

    export_preview_webp(local_model_dir, webp_path)
    return True, f"Pushed {os.path.basename(tar_path)} ({size_kb:.0f} KB)"


def _pull_asset_hf(asset_id, genus, target_local_dir, subdirs):
    try:
        from huggingface_hub import hf_hub_download
        try:
            from huggingface_hub.utils import EntryNotFoundError
        except Exception:
            EntryNotFoundError = None
    except ImportError as e:
        return False, f"huggingface_hub is not installed: {e}"

    _silence_hf()
    tar_rel, _ = _hf_repo_paths(asset_id, genus)
    try:
        local_tar = hf_hub_download(
            repo_id=HF_REPO_ID, filename=tar_rel, repo_type=HF_REPO_TYPE,
            revision=HF_REVISION, token=_hf_token(),
        )
    except Exception as e:
        is_not_found = False
        if EntryNotFoundError is not None and isinstance(e, EntryNotFoundError):
            is_not_found = True
        else:
            resp = getattr(e, "response", None)
            if resp is not None and getattr(resp, "status_code", None) == 404:
                is_not_found = True
        if is_not_found:
            for sub in subdirs:
                os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
            return True, "Workspace folders created (no archive on HF)"
        return False, f"HF pull failed: {e}"

    try:
        os.makedirs(target_local_dir, exist_ok=True)
        for sub in subdirs:
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        _read_tar_zst(local_tar, target_local_dir)
        return True, "Asset pulled and unpacked from HF"
    except Exception as e:
        return False, f"Failed to unpack .tar.zst: {e}"


def pull_asset(asset_id, genus, target_local_dir, subdirs=("skeletal",)):
    """Скачивает и распаковывает .tar.zst в рабочую папку модели (или создает подпапки из subdirs)."""
    if STORAGE_BACKEND == "hf":
        return _pull_asset_hf(asset_id, genus, target_local_dir, subdirs)

    _, tar_path, _ = get_asset_paths(asset_id, genus)

    if not os.path.exists(tar_path):
        for sub in subdirs:
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        return True, "Workspace folders created"

    try:
        os.makedirs(target_local_dir, exist_ok=True)
        for sub in subdirs:
            os.makedirs(os.path.join(target_local_dir, sub), exist_ok=True)
        _read_tar_zst(tar_path, target_local_dir)
        return True, "Asset pulled and unpacked"
    except Exception as e:
        return False, f"Failed to unpack .tar.zst: {e}"