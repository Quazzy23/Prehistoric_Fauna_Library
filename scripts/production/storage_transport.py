import sys
sys.dont_write_bytecode = True

import os
import shutil
import tarfile
import tempfile
import hashlib
import internal_config
import local_settings

try:
    from PIL import Image
except ImportError:
    Image = None

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MOCK_STORAGE_DIR = os.path.join(BASE_DIR, "storage_mock", internal_config.ACTIVE_MODE)
ARCHIVED_DIR_NAME = "_archived"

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
HF_DB_REPO_ID = "Quazzy/pfl-storage"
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


def get_archived_asset_paths(asset_id, genus):
    """Возвращает пути к архиву и превью внутри <mode>/_archived/<Genus>/."""
    storage_genus_dir = os.path.join(MOCK_STORAGE_DIR, ARCHIVED_DIR_NAME, genus)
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


def _hf_repo_paths(asset_id, genus, archived=False):
    """Repo-relative пути в HF dataset: <mode>/[_archived/]<Genus>/<asset>.tar.zst и .webp."""
    genus_dir = f"{ARCHIVED_DIR_NAME}/{genus}" if archived else genus
    rel = f"{internal_config.ACTIVE_MODE}/{genus_dir}/{asset_id}"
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


# ============================ HF FILE HELPERS ============================

def _hf_file_exists(rel_path):
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return False
    _silence_hf()
    try:
        api = HfApi(token=_hf_token())
        checker = getattr(api, "file_exists", None)
        if checker is not None:
            return bool(checker(
                repo_id=HF_REPO_ID, filename=rel_path,
                repo_type=HF_REPO_TYPE, revision=HF_REVISION,
            ))
        from huggingface_hub import hf_hub_download
        hf_hub_download(
            repo_id=HF_REPO_ID, filename=rel_path, repo_type=HF_REPO_TYPE,
            revision=HF_REVISION, token=_hf_token(),
        )
        return True
    except Exception:
        return False


def _hf_download_to(rel_path, local_path):
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        return False
    _silence_hf()
    try:
        cached = hf_hub_download(
            repo_id=HF_REPO_ID, filename=rel_path, repo_type=HF_REPO_TYPE,
            revision=HF_REVISION, token=_hf_token(),
        )
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        shutil.copy2(cached, local_path)
        return True
    except Exception:
        return False


def _hf_upload_from(local_path, rel_path):
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return False
    _silence_hf()
    try:
        api = HfApi(token=_hf_token())
        api.upload_file(
            path_or_fileobj=local_path, path_in_repo=rel_path,
            repo_id=HF_REPO_ID, repo_type=HF_REPO_TYPE, revision=HF_REVISION,
        )
        return True
    except Exception:
        return False


def _hf_delete_file(rel_path):
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return False
    _silence_hf()
    try:
        api = HfApi(token=_hf_token())
        delete_file = getattr(api, "delete_file", None)
        if delete_file is not None:
            delete_file(
                path_in_repo=rel_path, repo_id=HF_REPO_ID,
                repo_type=HF_REPO_TYPE, revision=HF_REVISION,
            )
        else:
            from huggingface_hub import CommitOperationDelete
            api.create_commit(
                repo_id=HF_REPO_ID, repo_type=HF_REPO_TYPE, revision=HF_REVISION,
                operations=[CommitOperationDelete(path_in_repo=rel_path)],
                commit_message=f"PFL: remove {rel_path}",
            )
        return True
    except Exception:
        return False


def _hf_move_file(src_rel, dst_rel, tmp_dir):
    """Копирует файл внутри HF (download -> upload -> delete) без переупаковки."""
    local_path = os.path.join(tmp_dir, os.path.basename(dst_rel))
    if not _hf_download_to(src_rel, local_path):
        return False
    if not _hf_upload_from(local_path, dst_rel):
        return False
    _hf_delete_file(src_rel)
    return True


# ============================ LOCAL MODELS HELPERS ============================

def _models_root():
    return os.path.join(BASE_DIR, "models", internal_config.ACTIVE_MODE)


def _asset_species(asset_id):
    return asset_id.split("_", 1)[1] if "_" in asset_id else ""


def _model_dir_path(asset_id, genus, archived=False):
    """Локальная рабочая папка вида: models/<mode>/[_archived/]<Genus>/<Genus species>."""
    genus_display = (genus or asset_id.split("_", 1)[0]).capitalize()
    full_name = f"{genus_display} {_asset_species(asset_id)}".strip()
    parts = [_models_root()]
    if archived:
        parts.append(ARCHIVED_DIR_NAME)
    parts.extend([genus_display, full_name])
    return os.path.join(*parts)


def _cleanup_empty_dir(path):
    try:
        if os.path.isdir(path) and not os.listdir(path):
            os.rmdir(path)
    except Exception:
        pass


def _move_model_dir(old_dir, new_dir, old_asset_id=None, new_asset_id=None):
    """Переносит рабочую папку models/; при смене рода переименовывает её содержимое.

    Возвращает True (перенесено), False (конфликт/ошибка) или None (папки не было).
    """
    if not os.path.isdir(old_dir):
        return None
    if os.path.exists(new_dir):
        return False

    os.makedirs(os.path.dirname(new_dir), exist_ok=True)
    try:
        shutil.move(old_dir, new_dir)
    except Exception:
        return False

    if old_asset_id and new_asset_id and old_asset_id != new_asset_id:
        try:
            from production import asset_validator
        except ImportError:
            asset_validator = None
        ok = False
        if asset_validator is not None:
            ok, _ = asset_validator.rename_asset_identity(new_dir, old_asset_id, new_asset_id)
        if not ok:
            try:
                shutil.move(new_dir, old_dir)
            except Exception:
                pass
            return False

    _cleanup_empty_dir(os.path.dirname(old_dir))
    return True


# ============================ ASSET EXISTENCE ============================

def _asset_id_from_filename(filename):
    for ext in (".tar.zst", ".webp"):
        if filename.lower().endswith(ext):
            return filename[:-len(ext)]
    return ""


def list_asset_keys(archived=False):
    """Возвращает множество (asset_id, genus) одним проходом по backend."""
    keys = set()

    if STORAGE_BACKEND == "hf":
        try:
            from huggingface_hub import HfApi
        except ImportError:
            return keys
        _silence_hf()
        try:
            api = HfApi(token=_hf_token())
            files = api.list_repo_files(
                repo_id=HF_REPO_ID, repo_type=HF_REPO_TYPE, revision=HF_REVISION
            )
        except Exception:
            return keys

        prefix = f"{internal_config.ACTIVE_MODE}/" + (f"{ARCHIVED_DIR_NAME}/" if archived else "")
        for rel_path in files:
            if not rel_path.startswith(prefix):
                continue
            parts = rel_path[len(prefix):].split("/")
            if len(parts) != 2:
                continue
            genus, filename = parts
            asset_id = _asset_id_from_filename(filename)
            if asset_id:
                keys.add((asset_id, genus))
        return keys

    root = os.path.join(MOCK_STORAGE_DIR, ARCHIVED_DIR_NAME) if archived else MOCK_STORAGE_DIR
    if not os.path.isdir(root):
        return keys

    for genus in os.listdir(root):
        if not archived and genus == ARCHIVED_DIR_NAME:
            continue
        genus_dir = os.path.join(root, genus)
        if not os.path.isdir(genus_dir):
            continue
        for filename in os.listdir(genus_dir):
            asset_id = _asset_id_from_filename(filename)
            if asset_id:
                keys.add((asset_id, genus))
    return keys


def asset_exists(asset_id, genus, archived=False):
    """Проверяет наличие архива или превью в выбранном backend."""
    if STORAGE_BACKEND == "hf":
        tar_rel, webp_rel = _hf_repo_paths(asset_id, genus, archived=archived)
        return _hf_file_exists(tar_rel) or _hf_file_exists(webp_rel)
    _, tar_path, webp_path = (
        get_archived_asset_paths(asset_id, genus) if archived else get_asset_paths(asset_id, genus)
    )
    return os.path.exists(tar_path) or os.path.exists(webp_path)


# ============================ ASSET HASHES ============================
# asset_hash   — SHA-256 файла .tar.zst в хранилище.
# preview_hash — SHA-256 файла .webp превью в хранилище.
# Заполняются при переходе ассета в finished и служат для контроля
# изменений/кэша на стороне пользовательского аддона.
# Пустая строка — файла нет или хэш недоступен.

def file_sha256(path, chunk_size=1024 * 1024):
    """Считает SHA-256 файла, читая его блоками."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hf_lfs_sha256(rel_paths):
    """Возвращает {rel_path: sha256} для LFS-файлов HF через get_paths_info."""
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return {}
    _silence_hf()

    result = {}
    try:
        api = HfApi(token=_hf_token())
        get_info = getattr(api, "get_paths_info", None)
        if get_info is None:
            return result
        for rel_path in rel_paths:
            try:
                infos = get_info(
                    repo_id=HF_REPO_ID, paths=[rel_path],
                    repo_type=HF_REPO_TYPE, revision=HF_REVISION,
                )
            except Exception:
                continue
            for info in infos or []:
                lfs = getattr(info, "lfs", None)
                sha = getattr(lfs, "sha256", "") if lfs else ""
                if sha:
                    result[rel_path] = sha
    except Exception:
        return result
    return result


def _hf_file_sha256(rel_path, lfs_map=None):
    """SHA-256 файла на HF: из метаданных LFS, иначе скачивание и локальный хэш."""
    sha = (lfs_map or {}).get(rel_path, "")
    if sha:
        return sha

    tmp_dir = tempfile.mkdtemp(prefix="pfl_hash_")
    try:
        local_path = os.path.join(tmp_dir, os.path.basename(rel_path))
        if _hf_download_to(rel_path, local_path):
            return file_sha256(local_path)
        return ""
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def get_stored_hashes(asset_id, genus, archived=False):
    """Возвращает SHA-256 архива и превью из выбранного backend."""
    hashes = {"asset_hash": "", "preview_hash": ""}

    if STORAGE_BACKEND == "hf":
        tar_rel, webp_rel = _hf_repo_paths(asset_id, genus, archived=archived)
        lfs_map = _hf_lfs_sha256([tar_rel, webp_rel])
        if _hf_file_exists(tar_rel):
            hashes["asset_hash"] = _hf_file_sha256(tar_rel, lfs_map)
        if _hf_file_exists(webp_rel):
            hashes["preview_hash"] = _hf_file_sha256(webp_rel, lfs_map)
        return hashes

    _, tar_path, webp_path = (
        get_archived_asset_paths(asset_id, genus) if archived else get_asset_paths(asset_id, genus)
    )
    if os.path.isfile(tar_path):
        hashes["asset_hash"] = file_sha256(tar_path)
    if os.path.isfile(webp_path):
        hashes["preview_hash"] = file_sha256(webp_path)
    return hashes


# ============================ RENAME / ARCHIVE / RESTORE ============================

def _rewrite_archive_local(old_tar, new_tar, old_asset_id, new_asset_id):
    """Распаковывает старый архив, переименовывает содержимое и упаковывает заново."""
    try:
        from production import asset_validator
    except ImportError as e:
        return False, f"asset_validator import failed: {e}"

    tmp_dir = tempfile.mkdtemp(prefix="pfl_rename_")
    tmp_tar = f"{new_tar}.tmp"
    try:
        _read_tar_zst(old_tar, tmp_dir)
        ok, msg = asset_validator.rename_asset_identity(tmp_dir, old_asset_id, new_asset_id)
        if not ok:
            return False, msg
        os.makedirs(os.path.dirname(new_tar), exist_ok=True)
        _write_tar_zst(tmp_tar, tmp_dir, include_textures=True)
        os.replace(tmp_tar, new_tar)
        return True, "Archive rewritten"
    except Exception as e:
        if os.path.exists(tmp_tar):
            try:
                os.remove(tmp_tar)
            except Exception:
                pass
        return False, f"Failed to rewrite archive: {e}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _move_asset_local(old_asset_id, old_genus, new_asset_id, new_genus, archived):
    old_dir, old_tar, old_webp = (
        get_archived_asset_paths(old_asset_id, old_genus) if archived
        else get_asset_paths(old_asset_id, old_genus)
    )
    _, new_tar, new_webp = (
        get_archived_asset_paths(new_asset_id, new_genus) if archived
        else get_asset_paths(new_asset_id, new_genus)
    )

    if os.path.exists(new_tar) or os.path.exists(new_webp):
        return False, f"Target already exists: {new_tar}"

    moved = False

    if os.path.exists(old_tar):
        ok, msg = _rewrite_archive_local(old_tar, new_tar, old_asset_id, new_asset_id)
        if not ok:
            return False, msg
        try:
            os.remove(old_tar)
        except Exception as e:
            return False, f"Archive moved but old file removal failed: {e}"
        moved = True

    if os.path.exists(old_webp):
        os.makedirs(os.path.dirname(new_webp), exist_ok=True)
        try:
            os.replace(old_webp, new_webp)
            moved = True
        except Exception as e:
            return False, f"Failed to move preview: {e}"

    old_model = _model_dir_path(old_asset_id, old_genus, archived=archived)
    new_model = _model_dir_path(new_asset_id, new_genus, archived=archived)
    model_moved = _move_model_dir(old_model, new_model, old_asset_id, new_asset_id)
    if model_moved is False:
        return False, "Storage moved, but local models/ folder could not be renamed"
    if model_moved:
        moved = True

    _cleanup_empty_dir(old_dir)
    if not moved:
        return False, f"Asset not found: {old_asset_id}"
    return True, f"Moved {old_asset_id} -> {new_asset_id}"


def _move_asset_hf(old_asset_id, old_genus, new_asset_id, new_genus, archived):
    old_tar_rel, old_webp_rel = _hf_repo_paths(old_asset_id, old_genus, archived=archived)
    new_tar_rel, new_webp_rel = _hf_repo_paths(new_asset_id, new_genus, archived=archived)

    if _hf_file_exists(new_tar_rel) or _hf_file_exists(new_webp_rel):
        return False, f"Target already exists on HF: {new_tar_rel}"

    tmp_dir = tempfile.mkdtemp(prefix="pfl_hf_rename_")
    try:
        moved = False
        old_tar = os.path.join(tmp_dir, f"{old_asset_id}.tar.zst")
        if _hf_download_to(old_tar_rel, old_tar):
            new_tar = os.path.join(tmp_dir, f"{new_asset_id}.tar.zst")
            ok, msg = _rewrite_archive_local(old_tar, new_tar, old_asset_id, new_asset_id)
            if not ok:
                return False, msg
            if not _hf_upload_from(new_tar, new_tar_rel):
                return False, f"HF upload failed: {new_tar_rel}"
            _hf_delete_file(old_tar_rel)
            moved = True

        old_webp = os.path.join(tmp_dir, f"{old_asset_id}.webp")
        if _hf_download_to(old_webp_rel, old_webp):
            if not _hf_upload_from(old_webp, new_webp_rel):
                return False, f"HF upload failed: {new_webp_rel}"
            _hf_delete_file(old_webp_rel)
            moved = True

        old_model = _model_dir_path(old_asset_id, old_genus, archived=archived)
        new_model = _model_dir_path(new_asset_id, new_genus, archived=archived)
        model_moved = _move_model_dir(old_model, new_model, old_asset_id, new_asset_id)
        if model_moved is False:
            return False, "Storage moved, but local models/ folder could not be renamed"
        if model_moved:
            moved = True

        if not moved:
            return False, f"Asset not found: {old_asset_id}"
        return True, f"Moved {old_asset_id} -> {new_asset_id} on HF"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def move_asset(old_asset_id, old_genus, new_asset_id, new_genus, archived=False):
    """Переименование ассета при смене рода.

    Переносит архив + превью (local или HF), переупаковывает содержимое архива
    (имя .blend, объект меша, скелетка, текстуры) и рабочую папку models/.
    archived=True переносит внутри <mode>/_archived/.
    """
    old_asset_id = str(old_asset_id or "").strip()
    new_asset_id = str(new_asset_id or "").strip()
    old_genus = str(old_genus or "").strip()
    new_genus = str(new_genus or "").strip()

    if not old_asset_id or not new_asset_id or not old_genus or not new_genus:
        return False, "Asset ids and genera must not be empty"
    if old_asset_id == new_asset_id:
        return True, "Asset id unchanged"

    if STORAGE_BACKEND == "hf":
        return _move_asset_hf(old_asset_id, old_genus, new_asset_id, new_genus, archived)
    return _move_asset_local(old_asset_id, old_genus, new_asset_id, new_genus, archived)


def _archive_asset_local(asset_id, genus):
    old_dir, old_tar, old_webp = get_asset_paths(asset_id, genus)
    _, new_tar, new_webp = get_archived_asset_paths(asset_id, genus)

    if os.path.exists(new_tar) or os.path.exists(new_webp):
        return True, f"Already archived: {asset_id}"

    moved = False
    if os.path.exists(old_tar):
        os.makedirs(os.path.dirname(new_tar), exist_ok=True)
        try:
            os.replace(old_tar, new_tar)
            moved = True
        except Exception as e:
            return False, f"Failed to archive {old_tar}: {e}"
    if os.path.exists(old_webp):
        os.makedirs(os.path.dirname(new_webp), exist_ok=True)
        try:
            os.replace(old_webp, new_webp)
            moved = True
        except Exception as e:
            return False, f"Failed to archive preview: {e}"

    model_moved = _move_model_dir(
        _model_dir_path(asset_id, genus, archived=False),
        _model_dir_path(asset_id, genus, archived=True),
    )
    if model_moved is False:
        return False, "Storage archived, but local models/ folder could not be archived"
    if model_moved:
        moved = True

    _cleanup_empty_dir(old_dir)
    if not moved:
        return True, f"Nothing to archive: {asset_id}"
    return True, f"Archived {asset_id}"


def _archive_asset_hf(asset_id, genus):
    old_tar_rel, old_webp_rel = _hf_repo_paths(asset_id, genus, archived=False)
    new_tar_rel, new_webp_rel = _hf_repo_paths(asset_id, genus, archived=True)

    if _hf_file_exists(new_tar_rel) or _hf_file_exists(new_webp_rel):
        return True, f"Already archived on HF: {asset_id}"

    tmp_dir = tempfile.mkdtemp(prefix="pfl_hf_archive_")
    try:
        moved = False
        if _hf_file_exists(old_tar_rel):
            if not _hf_move_file(old_tar_rel, new_tar_rel, tmp_dir):
                return False, f"HF archive failed: {old_tar_rel}"
            moved = True
        if _hf_file_exists(old_webp_rel):
            if not _hf_move_file(old_webp_rel, new_webp_rel, tmp_dir):
                return False, f"HF archive failed: {old_webp_rel}"
            moved = True

        model_moved = _move_model_dir(
            _model_dir_path(asset_id, genus, archived=False),
            _model_dir_path(asset_id, genus, archived=True),
        )
        if model_moved is False:
            return False, "Storage archived, but local models/ folder could not be archived"
        if model_moved:
            moved = True

        if not moved:
            return True, f"Nothing to archive on HF: {asset_id}"
        return True, f"Archived {asset_id} on HF"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def archive_asset(asset_id, genus):
    """Переносит ассет в <mode>/_archived/<Genus>/ (local или HF) и models/<mode>/_archived/."""
    if STORAGE_BACKEND == "hf":
        return _archive_asset_hf(asset_id, genus)
    return _archive_asset_local(asset_id, genus)


def _restore_asset_local(asset_id, genus):
    _, old_tar, old_webp = get_archived_asset_paths(asset_id, genus)
    new_dir, new_tar, new_webp = get_asset_paths(asset_id, genus)

    if os.path.exists(new_tar) or os.path.exists(new_webp):
        return True, f"Already restored: {asset_id}"

    moved = False
    if os.path.exists(old_tar):
        os.makedirs(os.path.dirname(new_tar), exist_ok=True)
        try:
            os.replace(old_tar, new_tar)
            moved = True
        except Exception as e:
            return False, f"Failed to restore {old_tar}: {e}"
    if os.path.exists(old_webp):
        os.makedirs(os.path.dirname(new_webp), exist_ok=True)
        try:
            os.replace(old_webp, new_webp)
            moved = True
        except Exception as e:
            return False, f"Failed to restore preview: {e}"

    model_moved = _move_model_dir(
        _model_dir_path(asset_id, genus, archived=True),
        _model_dir_path(asset_id, genus, archived=False),
    )
    if model_moved is False:
        return False, "Storage restored, but local models/ folder could not be restored"
    if model_moved:
        moved = True

    _cleanup_empty_dir(os.path.dirname(old_tar))
    if not moved:
        return True, f"Nothing to restore: {asset_id}"
    return True, f"Restored {asset_id}"


def _restore_asset_hf(asset_id, genus):
    old_tar_rel, old_webp_rel = _hf_repo_paths(asset_id, genus, archived=True)
    new_tar_rel, new_webp_rel = _hf_repo_paths(asset_id, genus, archived=False)

    if _hf_file_exists(new_tar_rel) or _hf_file_exists(new_webp_rel):
        return True, f"Already restored on HF: {asset_id}"

    tmp_dir = tempfile.mkdtemp(prefix="pfl_hf_restore_")
    try:
        moved = False
        if _hf_file_exists(old_tar_rel):
            if not _hf_move_file(old_tar_rel, new_tar_rel, tmp_dir):
                return False, f"HF restore failed: {old_tar_rel}"
            moved = True
        if _hf_file_exists(old_webp_rel):
            if not _hf_move_file(old_webp_rel, new_webp_rel, tmp_dir):
                return False, f"HF restore failed: {old_webp_rel}"
            moved = True

        model_moved = _move_model_dir(
            _model_dir_path(asset_id, genus, archived=True),
            _model_dir_path(asset_id, genus, archived=False),
        )
        if model_moved is False:
            return False, "Storage restored, but local models/ folder could not be restored"
        if model_moved:
            moved = True

        if not moved:
            return True, f"Nothing to restore on HF: {asset_id}"
        return True, f"Restored {asset_id} on HF"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def restore_asset(asset_id, genus):
    """Возвращает ассет из <mode>/_archived/<Genus>/ в обычную структуру хранилища."""
    if STORAGE_BACKEND == "hf":
        return _restore_asset_hf(asset_id, genus)
    return _restore_asset_local(asset_id, genus)