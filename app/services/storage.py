import os
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fastapi import UploadFile

from app.errors import ApiError

ALLOWED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".aac"}
CHUNK_SIZE = 1024 * 1024  # 1 MiB
MAX_NAME_CHARS = 255
TRASH_DIRNAME = ".trash"


@dataclass(frozen=True)
class SavedUpload:
    storage_key: str
    size_bytes: int


def normalize_original_name(raw: str | None) -> tuple[str, str]:
    """清洗上传文件名并校验后缀。返回 (展示用文件名, 小写后缀)。"""
    if not raw:
        raise ApiError(400, "INVALID_FILENAME", "缺少文件名")

    # 去掉目录片段（/ 和 \），只保留最后一段，防止路径穿越。
    name = raw.replace("\\", "/").split("/")[-1]
    # 去掉控制字符（含换行、NUL 等）和首尾空白。
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f").strip()
    if not name or name in {".", ".."}:
        raise ApiError(400, "INVALID_FILENAME", "文件名不合法")

    ext = PurePosixPath(name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ApiError(400, "INVALID_FILE_TYPE", "仅支持 .wav .mp3 .m4a .aac 格式")

    if len(name) > MAX_NAME_CHARS:
        # 过长时截断主体、保留扩展名。
        original_ext = name[len(name) - len(ext):]
        name = name[: MAX_NAME_CHARS - len(original_ext)] + original_ext
    return name, ext


def save_upload(file: UploadFile, ext: str, upload_dir: Path, max_bytes: int) -> SavedUpload:
    """分块写入同卷临时文件，累计实际字节数，校验通过后原子改名。"""
    try:
        upload_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ApiError(500, "STORAGE_ERROR", "文件保存失败") from exc

    storage_key = f"{uuid.uuid4()}{ext}"
    final_path = upload_dir / storage_key
    tmp_path = upload_dir / f".tmp-{uuid.uuid4().hex}"
    total = 0
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = file.file.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ApiError(413, "FILE_TOO_LARGE", f"文件超过上限 {max_bytes} 字节")
                out.write(chunk)
        if total == 0:
            raise ApiError(400, "EMPTY_FILE", "上传文件为空")
        os.replace(tmp_path, final_path)  # 同目录改名是原子的
    except ApiError:
        delete_stored_file(upload_dir, tmp_path.name)
        raise
    except OSError as exc:
        delete_stored_file(upload_dir, tmp_path.name)
        raise ApiError(500, "STORAGE_ERROR", "文件保存失败") from exc

    return SavedUpload(storage_key=storage_key, size_bytes=total)


def delete_stored_file(upload_dir: Path, name: str) -> None:
    """删除存储目录下的单个文件；用于清理临时文件或回滚已落盘文件。"""
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        return
    target = upload_dir / name
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def stage_file_for_delete(upload_dir: Path, storage_key: str) -> tuple[bool, Path, Path]:
    """把正式文件改名到同卷 .trash 暂存区（保留原文件名，可原样还原）。

    返回 (是否已暂存, 正式路径, 暂存路径)。文件本就不存在时返回 False，不视为错误。
    """
    final_path = upload_dir / storage_key
    trash_path = upload_dir / TRASH_DIRNAME / storage_key
    if not final_path.exists():
        return False, final_path, trash_path
    trash_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(final_path, trash_path)
    return True, final_path, trash_path


def restore_staged_file(final_path: Path, trash_path: Path) -> None:
    """数据库确认回滚时，把暂存文件改回正式路径。"""
    os.replace(trash_path, final_path)


def remove_staged_file(trash_path: Path) -> None:
    """数据库删除提交后，真正删除暂存文件。"""
    trash_path.unlink(missing_ok=True)
