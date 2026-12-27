from __future__ import annotations

import base64
import mimetypes
import os
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from .db import Database
from .errors import AppError
from .services import ProjectService
from .util.time import utc_now

MAX_READ_SIZE = 1024 * 1024
MAX_IMAGE_READ_SIZE = 20 * 1024 * 1024
IMAGE_KINDS = {"png", "jpeg", "image"}
PREVIEW_TEXT_KINDS = {"text", "markdown", "csv"}
MAX_REMOTE_DOCUMENT_SIZE = 600 * 1024
REMOTE_DOCUMENT_SUFFIXES = {
    ".md", ".markdown", ".txt", ".csv", ".tsv", ".pdf", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".zip",
}


def is_remote_document_path(path: Path) -> bool:
    return (
        bool(path.parts)
        and not path.is_absolute()
        and all(not part.startswith(".") and "\\" not in part and "\x00" not in part for part in path.parts)
        and path.suffix.lower() in REMOTE_DOCUMENT_SUFFIXES
    )


class FileService:
    def __init__(self, db: Database, projects: ProjectService) -> None:
        self.db = db
        self.projects = projects

    def list_files(self, project_id: str, rel_path: str = "", known_revision: str = "") -> dict:
        root, target = self._resolve(project_id, rel_path)
        try:
            directory_stat = target.stat()
        except (FileNotFoundError, NotADirectoryError):
            raise AppError("file_not_found", "File path was not found.", 404)
        if not S_ISDIR(directory_stat.st_mode):
            if known_revision:
                raise AppError("file_not_found", "Directory no longer exists at this path.", 404)
            raise AppError("file_path_invalid", "Path is not a directory.")
        path = "" if target == root else target.relative_to(root).as_posix()
        revision = f"{directory_stat.st_dev}:{directory_stat.st_ino}:{directory_stat.st_mtime_ns}:{directory_stat.st_ctime_ns}"
        if revision == known_revision:
            return {"path": path, "revision": revision, "entries": None}

        # Read the revision before enumerating; a concurrent filesystem change
        # can then still be observed at the next check.
        try:
            children = list(target.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            raise AppError("file_not_found", "File path was not found.", 404)
        entries = []
        for child in children:
            try:
                stat = child.lstat()
            except OSError:
                continue
            is_directory = S_ISDIR(stat.st_mode)
            if not is_directory and not S_ISREG(stat.st_mode):
                continue
            child_rel = child.relative_to(root).as_posix()
            kind = "directory" if is_directory else "file"
            viewer_kind = "directory" if is_directory else self._viewer_kind(root, child, stat.st_size)
            entries.append(
                {
                    "name": child.name,
                    "path": child_rel,
                    "kind": kind,
                    "size": None if is_directory else stat.st_size,
                    "modifiedAt": _mtime_to_iso(stat.st_mtime),
                    "revision": _revision(stat),
                    "isText": None if is_directory else viewer_kind in PREVIEW_TEXT_KINDS,
                    "viewerKind": viewer_kind,
                }
            )
        entries.sort(key=lambda entry: (entry["kind"] != "directory", entry["name"].lower(), entry["name"]))
        return {"path": path, "revision": revision, "entries": entries}

    def read_metadata(self, project_id: str, rel_path: str) -> dict:
        root, target = self._resolve(project_id, rel_path)
        if not target.exists():
            raise AppError("file_not_found", "File path was not found.", 404)
        if target.is_dir():
            raise AppError("file_path_invalid", "Path is a directory.")
        stat = target.stat()
        return {
            "path": target.relative_to(root).as_posix(),
            "kind": self._viewer_kind(root, target, stat.st_size),
            "size": stat.st_size,
            "modifiedAt": _mtime_to_iso(stat.st_mtime),
            "revision": _revision(stat),
        }

    def read_content(self, project_id: str, rel_path: str) -> dict:
        root, target = self._resolve(project_id, rel_path)
        if not target.exists():
            raise AppError("file_not_found", "File path was not found.", 404)
        if target.is_dir():
            raise AppError("file_path_invalid", "Path is a directory.")
        stat = target.stat()
        size = stat.st_size
        viewer_kind = self._viewer_kind(root, target, size)
        if viewer_kind not in PREVIEW_TEXT_KINDS:
            raise AppError("file_not_previewable", "This file type is not previewed as text.", 415, {"viewerKind": viewer_kind})
        if size > MAX_READ_SIZE:
            raise AppError("file_too_large", "File is too large to preview.", 413)
        data = self._read_scoped_file(root, target, MAX_READ_SIZE)
        if viewer_kind == "csv":
            try:
                content = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise AppError("csv_encoding_unsupported", "CSVプレビューはUTF-8に対応しています。", 415) from None
        else:
            content = data.decode("utf-8", errors="replace")
        return {
            "path": target.relative_to(root).as_posix(),
            "kind": viewer_kind,
            "encoding": "utf-8",
            "size": size,
            "modifiedAt": _mtime_to_iso(stat.st_mtime),
            "revision": _revision(stat),
            "content": content,
        }

    def read_image(self, project_id: str, rel_path: str) -> tuple[bytes, str]:
        root, target = self._resolve(project_id, rel_path)
        if not target.exists():
            raise AppError("file_not_found", "File path was not found.", 404)
        if target.is_dir():
            raise AppError("file_path_invalid", "Path is a directory.")
        size = target.stat().st_size
        if self._viewer_kind(root, target, size) not in IMAGE_KINDS:
            raise AppError("file_not_image", "This file type is not an image.", 415)
        if size > MAX_IMAGE_READ_SIZE:
            raise AppError("file_too_large", "Image is too large to preview.", 413)
        mime, _ = mimetypes.guess_type(target.name)
        return self._read_scoped_file(root, target, MAX_IMAGE_READ_SIZE), mime if mime and mime.startswith("image/") else "application/octet-stream"

    @staticmethod
    def _read_scoped_file(root: Path, target: Path, limit: int, *, prefix_only: bool = False) -> bytes:
        with target.open("rb") as file:
            if os.name == "nt":
                # Validate where the file handle actually points, before reading
                # anything, including if a junction changed after resolving.
                import ctypes
                import msvcrt
                from ctypes import wintypes
                get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
                get_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
                get_path.restype = wintypes.DWORD
                name = ctypes.create_unicode_buffer(32768)
                length = get_path(msvcrt.get_osfhandle(file.fileno()), name, len(name), 0)
                if not 0 < length < len(name):
                    raise AppError("file_path_invalid", "開いたファイルの場所を確認できません。", 403)
                value = name.value
                prefix = "\\\\?\\"
                if not value.startswith(prefix) or not Path(value[len(prefix):]).is_relative_to(root):
                    raise AppError("file_path_invalid", "File path escapes the project root.", 403)
            if not S_ISREG(os.fstat(file.fileno()).st_mode):
                raise AppError("file_path_invalid", "Path is not a regular file.", 400)
            data = file.read(limit if prefix_only else limit + 1)
        if len(data) > limit:
            raise AppError("file_too_large", "File is too large to preview.", 413)
        return data

    def read_remote_document(self, project_id: str, relative_path: Path) -> dict:
        if os.name == "nt":
            raise AppError("remote_document_unavailable", "Windows単体構成ではWebへのファイル転送を使用できません。", 409)
        if not is_remote_document_path(relative_path):
            raise AppError("remote_document_invalid", "このファイルはWebから取得できません。")
        project = self.projects.get_project_row(project_id)
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            directory = os.open(Path(project["path"]).resolve(), directory_flags)
            try:
                for part in relative_path.parts[:-1]:
                    child = os.open(part, directory_flags, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(relative_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(file.fileno())
                    if not S_ISREG(info.st_mode):
                        raise AppError("remote_document_invalid", "通常のファイルだけを取得できます。")
                    if info.st_size > MAX_REMOTE_DOCUMENT_SIZE:
                        raise AppError("remote_document_too_large", "Webから取得できるファイルは600 KiBまでです。", 413)
                    data = file.read(MAX_REMOTE_DOCUMENT_SIZE + 1)
            finally:
                os.close(directory)
        except OSError:
            raise AppError("remote_document_unavailable", "PC上のファイルを開けませんでした。", 404) from None
        if len(data) > MAX_REMOTE_DOCUMENT_SIZE:
            raise AppError("remote_document_too_large", "Webから取得できるファイルは600 KiBまでです。", 413)
        return {"name": relative_path.name, "dataBase64": base64.b64encode(data).decode("ascii")}

    def _resolve(self, project_id: str, rel_path: str) -> tuple[Path, Path]:
        if "\x00" in rel_path:
            raise AppError("file_path_invalid", "File path contains a NUL character.")
        rel = Path(rel_path or ".")
        if rel.is_absolute() or "\\" in rel_path or (os.name == "nt" and ":" in rel_path) or any(part == ".." for part in rel.parts):
            raise AppError("file_path_invalid", "File path must stay inside the project.")
        project = self.projects.get_project_row(project_id)
        root = Path(project["path"]).resolve()
        candidate = root / rel
        self._reject_symlink_segments(root, candidate)
        target = candidate.resolve()
        if target != root and root not in target.parents:
            raise AppError("file_path_invalid", "File path escapes the project root.")
        return root, target

    def _reject_symlink_segments(self, root: Path, candidate: Path) -> None:
        try:
            rel_parts = candidate.relative_to(root).parts
        except ValueError:
            raise AppError("file_path_invalid", "File path escapes the project root.")
        current = root
        for part in rel_parts:
            current = current / part
            if current.is_symlink() or (os.name == "nt" and current.is_junction()):
                raise AppError("file_path_invalid", "Symbolic links are not followed in MVP.")

    def _viewer_kind(self, root: Path, path: Path, size: int) -> str:
        suffix = path.suffix.lower()
        if suffix in {".png"}:
            return "png"
        if suffix in {".jpg", ".jpeg"}:
            return "jpeg"
        if suffix in {".gif", ".webp", ".bmp", ".tif", ".tiff"}:
            return "image"
        if suffix == ".pdf":
            return "pdf"
        if suffix in {".doc", ".docx"}:
            return "word"
        if suffix == ".csv":
            return "csv" if size <= MAX_READ_SIZE else "too_large"
        if suffix in {".xls", ".xlsx", ".xlsm"}:
            return "excel"
        if suffix in {".md", ".markdown"}:
            return "markdown"
        mime, _ = mimetypes.guess_type(path.name)
        if mime and mime.startswith("image/"):
            return "image"
        try:
            sample = self._read_scoped_file(root, path, 4096, prefix_only=True)
        except (OSError, AppError):
            return "unknown"
        if b"\x00" in sample:
            return "binary"
        if size > MAX_READ_SIZE:
            return "too_large"
        if mime and not (mime.startswith("text/") or mime in {"application/json", "application/xml"}):
            return "binary"
        return "text"


def _mtime_to_iso(mtime: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _revision(stat) -> str:
    return f"{stat.st_mtime_ns}:{stat.st_size}"
