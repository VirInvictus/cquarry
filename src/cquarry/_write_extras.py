"""Book data/ extra-files filesystem verbs mixin."""

from __future__ import annotations

import os
import shutil

from cquarry._atomic_files import _atomic_output
from cquarry.helpers import _contained_path, _data_directory, safe_data_relpath


def _prune_empty_data_parents(data_dir: str, file_path: str) -> None:
    """Remove empty parent directories strictly below ``data_dir``."""
    root_real = os.path.realpath(data_dir)
    cur = os.path.dirname(os.path.abspath(file_path))
    while True:
        cur_real = os.path.realpath(cur)
        if cur_real == root_real:
            break
        try:
            common = os.path.commonpath([root_real, cur_real])
        except ValueError:
            break
        if common != root_real:
            break
        try:
            os.rmdir(cur)
        except OSError:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent


class _ExtrasMixin:
    def add_data_file(
        self,
        book_id: int,
        relpath: str,
        data: bytes | str | os.PathLike,
        *,
        replace: bool = False,
        auto_rename: bool = False,
    ) -> str | None:
        """Write one extra file into the book's ``data/`` directory (upstream
        ``add_extra_files``), returning the relpath actually written.

        ``relpath`` is the forward-slash path under ``data/``; parent
        directories are created as needed. ``data`` is bytes or a source
        path (copied). Pure filesystem like the trash verbs -- no database
        rows exist for extra files and none are written, so no queues, no
        touching, and no batch interaction. When the target exists:
        ``replace`` overwrites, ``auto_rename`` writes beside it under
        ``merge conflict[N]/`` (upstream's layout), and neither set answers
        None. Unsafe relpaths and linked components raise
        ValueError -- the same guard the read side applies -- and a book
        with no on-disk directory raises too, as does one whose folder
        another book uses (issue #589).
        """
        # A pending path_repair may be mid-flight for this book's
        # directory: writing into old_dir/data now creates both dirs and
        # forces recovery held (#382).
        self._ensure_no_pending(book_id)
        parts = safe_data_relpath(relpath, strict=True)
        if parts is None:
            raise ValueError(f"Unsafe data-file path: {relpath!r}")
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            raise ValueError(f"Book {book_id} has no on-disk directory")
        self._refuse_shared_book_folder(
            book_id, "repair the catalogue before changing its extra files"
        )
        dest = _contained_path(data_dir, *parts)
        if replace and os.path.isdir(dest) and not os.path.islink(dest):
            # A directory target cannot be atomically replaced; without
            # this refusal _atomic_output() surfaced a raw
            # IsADirectoryError, where rename_data_file(replace=True)
            # raises ValueError on the same shape (#384).
            raise ValueError(f"Cannot replace a directory with a data file: {dest}")
        if os.path.lexists(dest) and not replace:
            if not auto_rename:
                return None
            basename = parts[-1]
            num = 0
            while True:
                conflict = "merge conflict" if num == 0 else f"merge conflict {num}"
                conflict_entry = os.path.join(data_dir, *parts[:-1], conflict)
                if os.path.lexists(conflict_entry) and not os.path.isdir(
                    conflict_entry
                ):
                    # A regular file occupies upstream's conflict-directory
                    # name: the next number's directory is the writable
                    # shape, not a FileExistsError from makedirs (#358).
                    num += 1
                    continue
                candidate = _contained_path(data_dir, *parts[:-1], conflict, basename)
                if not os.path.lexists(candidate):
                    dest = candidate
                    break
                num += 1
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Write through a temp file + atomic replace: opening dest directly
        # truncated an existing file whenever the source read or the write
        # failed part way (upstream 9.17's add_extra_file fix).
        with _atomic_output(dest) as tmp:
            with open(tmp, "wb") as stage:
                if isinstance(data, (str, os.PathLike)):
                    with open(data, "rb") as source:
                        shutil.copyfileobj(source, stage)
                else:
                    stage.write(data)
            if isinstance(data, (str, os.PathLike)):
                shutil.copystat(data, tmp)
        return os.path.relpath(dest, data_dir).replace(os.sep, "/")

    def _book_data_dir(self, book_id: int) -> str | None:
        """The book's ``data/`` path, even before the directory exists."""
        self._require_live_writer()
        brow = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if brow is None:
            raise ValueError(f"Book {book_id} not found")
        if not brow["path"]:
            return None
        return _data_directory(os.path.dirname(self.db_path), brow["path"])

    def rename_data_file(
        self, book_id: int, relpath: str, new_relpath: str, *, replace: bool = False
    ) -> bool:
        """Move one extra file within the book's ``data/`` directory
        (upstream ``rename_extra_file``). False when the source is absent or
        the target exists without ``replace``; unsafe paths raise ValueError
        (the shared guard), and so does a folder another book uses.
        """
        self._ensure_no_pending(book_id)
        src_parts = safe_data_relpath(relpath)
        dst_parts = safe_data_relpath(new_relpath, strict=True)
        if src_parts is None:
            raise ValueError(f"Unsafe data-file path: {relpath!r}")
        if dst_parts is None:
            raise ValueError(f"Unsafe data-file path: {new_relpath!r}")
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            return False
        self._refuse_shared_book_folder(
            book_id, "repair the catalogue before changing its extra files"
        )
        src = _contained_path(data_dir, *src_parts)
        dest = _contained_path(data_dir, *dst_parts)
        if not os.path.isfile(src):
            return False
        if os.path.lexists(dest) and not replace:
            return False
        if os.path.isdir(dest):
            raise ValueError(f"Data-file destination is a directory: {new_relpath!r}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(src, dest)
        _prune_empty_data_parents(data_dir, src)
        return True

    def remove_data_files(
        self, book_id: int, relpaths: list[str]
    ) -> dict[str, Exception | None]:
        """Delete extra files from the book's ``data/`` directory (upstream
        ``remove_extra_files``; permanently -- the recycle-bin mode is a GUI
        concept with no library-side form). Returns
        ``{relpath: None | the OSError}`` per requested path; unsafe paths, and
        a folder another book uses, raise ValueError before anything is
        removed.
        """
        self._ensure_no_pending(book_id)
        results: dict[str, Exception | None] = {}
        paths: dict[str, str] = {}
        data_dir = self._book_data_dir(book_id)
        self._refuse_shared_book_folder(
            book_id, "repair the catalogue before changing its extra files"
        )
        for relpath in relpaths:
            # Not strict: names that are only unsafe on Windows can already
            # be listed and renamed, so they must be removable (issue #336).
            parts = safe_data_relpath(relpath, strict=False)
            if parts is None:
                raise ValueError(f"Unsafe data-file path: {relpath!r}")
            if data_dir is None:
                results[relpath] = FileNotFoundError(relpath)
            else:
                paths[relpath] = _contained_path(data_dir, *parts)
        for relpath, path in paths.items():
            try:
                os.remove(path)
                if data_dir is not None:
                    _prune_empty_data_parents(data_dir, path)
                results[relpath] = None
            except OSError as e:
                results[relpath] = e
        return results
