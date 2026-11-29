import os
import shutil
import subprocess
import platform
from pathlib import Path
from datetime import datetime

try:
    import send2trash
    _SEND2TRASH = True
except ImportError:
    _SEND2TRASH = False

from core.undo import push_undo

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

# Undo keeps a file's previous contents in memory so `write` can be reversed.
# Above this size it does not — a 200 MB log would sit in RAM for the rest of
# the session to protect an edit nobody is going to take back.
_UNDO_CONTENT_LIMIT = 1_000_000


def _undo_move(src: Path, dst: Path):
    """Reverse of a move: put it back where it came from."""
    def _fn():
        if not dst.exists():
            return f"'{dst.name}' is no longer there — nothing moved back."
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(src))
        return f"'{src.name}' is back in {src.parent.name}/."
    return _fn


def _undo_create(target: Path):
    """Reverse of a create: remove what we made — and only if we still made it.

    Deliberately refuses to touch a directory that has since been filled: the
    undo for 'create a folder' is not 'delete whatever ended up in it'."""
    def _fn():
        if not target.exists():
            return f"'{target.name}' is already gone."
        if target.is_dir():
            if any(target.iterdir()):
                return (f"'{target.name}' is not empty any more — "
                        f"leaving it alone rather than deleting your files.")
            target.rmdir()
        else:
            target.unlink()
        return f"Removed '{target.name}'."
    return _fn


def _undo_write(target: Path, previous: str | None):
    """Reverse of a write: restore the old contents, or remove a file that did
    not exist before the write created it."""
    def _fn():
        if previous is None:
            if target.exists():
                target.unlink()
                return f"Removed '{target.name}' — it did not exist before."
            return f"'{target.name}' is already gone."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(previous, encoding="utf-8")
        return f"Restored the previous contents of '{target.name}'."
    return _fn


def _restore_from_trash(original: Path) -> str:
    """Best-effort undelete.

    delete_file uses send2trash, which is the right call: the file lands in the
    Recycle Bin / Trash where the person can also find it themselves. Getting it
    back out again is shell work and only reliable on Windows, where pywin32 is
    already a dependency. Everywhere else this says where the file is instead of
    pretending it failed — the file is not lost either way."""
    if _OS == "Windows":
        try:
            import win32com.client
            shell = win32com.client.Dispatch("Shell.Application")
            bin_folder = shell.NameSpace(10)      # ssfBITBUCKET
            for item in bin_folder.Items():
                if str(bin_folder.GetDetailsOf(item, 1)).strip().lower() == \
                        str(original.parent).strip().lower():
                    if str(item.Name).strip().lower() == original.name.strip().lower():
                        item.InvokeVerb("UNDELETE")
                        return f"'{original.name}' restored from the Recycle Bin."
        except Exception as e:
            print(f"[file] Recycle Bin restore failed: {e}")
    return (f"'{original.name}' is in the Recycle Bin — I could not pull it back "
            f"automatically, but it is there and can be restored by hand.")


def _is_safe_path(target: Path, for_delete: bool = False) -> bool:
    """Validates that path is safe for operations across available drives while protecting
    critical Windows and system directories."""
    try:
        resolved = target.resolve()
        path_str = str(resolved).lower()

        # Critical system paths that should never be written to or deleted by assistant
        if _OS == "Windows":
            windir = os.environ.get("WINDIR", "C:\\Windows").lower()
            prog1 = os.environ.get("PROGRAMFILES", "C:\\Program Files").lower()
            prog2 = os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)").lower()

            for p_dir in (windir, prog1, prog2):
                if path_str == p_dir or path_str.startswith(p_dir + "\\"):
                    # Deny modifying Windows or Program Files
                    return False

            # Protect drive roots from deletion
            if for_delete:
                drive_roots = [f"{c.lower()}:\\" for c in "abcdefghijklmnopqrstuvwxyz"]
                if path_str in drive_roots or str(resolved.parent).lower() == path_str:
                    return False

            if "system volume information" in path_str or "$recycle.bin" in path_str:
                return False

        return True
    except Exception:
        return False

def _get_desktop() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DESKTOP_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Desktop"

def _get_downloads() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOWNLOAD_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Downloads"

def _get_documents() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOCUMENTS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Documents"

def _get_pictures() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_PICTURES_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Pictures"

def _get_music() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_MUSIC_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Music"

def _get_videos() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_VIDEOS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Videos"


def _resolve_path(raw: str) -> Path:
    raw_str = (raw or "desktop").strip()
    shortcuts: dict[str, Path] = {
        "desktop":   _get_desktop(),
        "downloads": _get_downloads(),
        "documents": _get_documents(),
        "pictures":  _get_pictures(),
        "music":     _get_music(),
        "videos":    _get_videos(),
        "home":      Path.home(),
    }
    lower = raw_str.lower()
    if lower in shortcuts:
        return shortcuts[lower]

    # Handle drive shortcuts e.g. "c:", "c drive", "d drive", "e:"
    if _OS == "Windows":
        for letter in "abcdefghijklmnopqrstuvwxyz":
            if lower in (f"{letter}:", f"{letter} drive", f"drive {letter}", f"{letter}:\\", f"{letter}:/"):
                return Path(f"{letter.upper()}:\\")

    return Path(raw_str).expanduser()

def _format_size(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _safe_trash(target: Path) -> str:

    if not _SEND2TRASH:
        return (
            "send2trash is not installed. "
            "Run: pip install send2trash — "
            "Permanent deletion is disabled for safety."
        )
    send2trash.send2trash(str(target))
    return f"Moved to Trash: {target.name}"


def list_files(path: str = "desktop", show_hidden: bool = False) -> str:
    try:
        target = _resolve_path(path)
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Path not found: {target}"
        if not target.is_dir():
            return f"Not a directory: {target}"

        items = []
        for item in sorted(target.iterdir()):
            if not show_hidden and item.name.startswith("."):
                continue
            if item.is_dir():
                items.append(f"📁 {item.name}/")
            else:
                size = _format_size(item.stat().st_size)
                items.append(f"📄 {item.name} ({size})")

        if not items:
            return f"Directory is empty: {target.name}/"

        return f"Contents of {target.name}/ ({len(items)} items):\n" + "\n".join(items)

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Error listing files: {e}"


def create_file(path: str, name: str = "", content: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if target.is_dir():
            return f"Please specify a file name: '{target.name}' is a folder."
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.exists()
        previous = None
        if existed:
            try:
                previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                previous = None
        target.write_text(content, encoding="utf-8")
        if not (target.exists() and target.is_file()):
            return f"Verification failed: file '{target.name}' was not created."
        push_undo(f"created {target.name}",
                  _undo_write(target, previous) if existed else _undo_create(target))
        return f"File created and verified: {target.name} at {target.parent}"
    except Exception as e:
        return f"Could not create file: {e}"


def create_folder(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        already = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        if not (target.exists() and target.is_dir()):
            return f"Verification failed: folder '{target.name}' was not created."
        # Only offer to undo a folder we actually made. "mkdir -p" on something
        # that was already there is not a change, and undoing it would delete a
        # directory the user has had for years.
        if not already:
            push_undo(f"created folder {target.name}", _undo_create(target))
        return f"Folder created and verified: {target.name} at {target.parent}"
    except Exception as e:
        return f"Could not create folder: {e}"


def delete_file(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target, for_delete=True):      # for_delete also refuses a whole drive
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        # Safe-directory check — protect critical user folders
        protected = {
            _get_desktop(), _get_downloads(), _get_documents(),
            _get_pictures(), _get_music(), _get_videos(), Path.home()
        }
        if target.resolve() in {p.resolve() for p in protected}:
            return f"Protected directory, cannot delete: {target.name}"

        original = target.resolve()
        result   = _safe_trash(target)
        if target.exists():
            return f"Verification failed: '{original.name}' still exists after deletion attempt."
        if result.startswith("Moved to Trash"):
            push_undo(f"deleted {original.name}",
                      lambda p=original: _restore_from_trash(p))
            return f"Deleted and verified: {original.name} (moved to Trash)"
        return result

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Could not delete: {e}"


def move_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base   = _resolve_path(path)
        src    = (base / name) if name else base
        dst    = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name

        dst.parent.mkdir(parents=True, exist_ok=True)
        origin = src.resolve()
        shutil.move(str(src), str(dst))

        # Verification check
        if not dst.exists():
            return f"Verification failed: destination '{dst}' does not exist after move."

        push_undo(f"moved {origin.name} to {dst.parent.name}/",
                  _undo_move(origin, dst.resolve()))
        return f"Moved and verified: {origin.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not move: {e}"


def copy_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base = _resolve_path(path)
        src  = (base / name) if name else base
        dst  = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src):
            return f"Access denied (source): {src}"
        if not _is_safe_path(dst):
            return f"Access denied (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name

        dst.parent.mkdir(parents=True, exist_ok=True)

        if src.is_dir():
            shutil.copytree(str(src), str(dst))
        else:
            shutil.copy2(str(src), str(dst))

        # The undo for a copy is deleting the copy — never the original.
        _copy = dst.resolve()
        if not (_copy.exists() and src.exists()):
            return f"Verification failed: copy '{_copy.name}' could not be verified on disk."

        def _undo_copy():
            if not _copy.exists():
                return f"The copy '{_copy.name}' is already gone."
            if _copy.is_dir():
                shutil.rmtree(_copy)
            else:
                _copy.unlink()
            return f"Removed the copy in {_copy.parent.name}/."
        push_undo(f"copied {src.name} to {dst.parent.name}/", _undo_copy)

        return f"Copied and verified: {src.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not copy: {e}"


def rename_file(path: str, name: str = "", new_name: str = "") -> str:
    try:
        base     = _resolve_path(path)
        target   = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"
        if not new_name:
            return "No new name provided."

        new_path = target.parent / new_name
        if new_path.exists():
            return f"A file named '{new_name}' already exists here."

        old_path = target.resolve()
        target.rename(new_path)

        if not new_path.exists() or old_path.exists():
            return f"Verification failed: rename to '{new_name}' could not be confirmed."

        push_undo(f"renamed {old_path.name} to {new_name}",
                  _undo_move(old_path, new_path.resolve()))
        return f"Renamed and verified: {old_path.name} → {new_name}"

    except Exception as e:
        return f"Could not rename: {e}"


def read_file(path: str, name: str = "", max_chars: int = 4000) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"File not found: {target.name}"
        if not target.is_file():
            return f"Not a file: {target.name}"

        content = target.read_text(encoding="utf-8", errors="ignore")
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n\n[Truncated — {len(content)} total chars]"
        return content

    except Exception as e:
        return f"Could not read file: {e}"


def write_file(path: str, name: str = "", content: str = "",
               append: bool = False) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)

        # Snapshot before writing. None means "did not exist", which is a
        # different undo (delete it) from "existed and had this in it".
        previous: str | None = None
        undoable = True
        if target.exists():
            try:
                if target.stat().st_size > _UNDO_CONTENT_LIMIT:
                    undoable = False       # too large to hold in memory
                else:
                    previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                undoable = False           # binary, locked, unreadable

        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8") as f:
            f.write(content)

        action = "Appended to" if append else "Written to"
        if undoable:
            push_undo(f"wrote to {target.name}", _undo_write(target, previous))
            return f"{action}: {target.name}"
        return (f"{action}: {target.name}. "
                f"(Too large to keep a copy of the old contents, so this one "
                f"cannot be undone.)")
    except Exception as e:
        return f"Could not write file: {e}"


def open_explorer(path: str = "desktop") -> str:
    """Opens File Explorer at the specified path or drive."""
    try:
        target = _resolve_path(path)
        if not target.exists():
            return f"Path not found: {target}"
        if _OS == "Windows":
            subprocess.Popen(["explorer.exe", str(target.resolve())])
            return f"Opened File Explorer at: {target.resolve()}"
        elif _OS == "Darwin":
            subprocess.Popen(["open", str(target.resolve())])
            return f"Opened Finder at: {target.resolve()}"
        else:
            subprocess.Popen(["xdg-open", str(target.resolve())])
            return f"Opened File Manager at: {target.resolve()}"
    except Exception as e:
        return f"Could not open File Explorer: {e}"


def show_in_explorer(path: str, name: str = "") -> str:
    """Opens File Explorer with the specific file or folder highlighted."""
    try:
        base = _resolve_path(path)
        target = (base / name) if name else base
        if not target.exists():
            return f"Target not found: {target}"
        if _OS == "Windows":
            subprocess.Popen(["explorer.exe", f"/select,{target.resolve()}"])
            return f"Highlighted in File Explorer: {target.resolve()}"
        else:
            return open_explorer(str(target.parent))
    except Exception as e:
        return f"Could not highlight in File Explorer: {e}"


def open_file(path: str, name: str = "") -> str:
    """Opens a file with its default system associated application."""
    try:
        base = _resolve_path(path)
        target = (base / name) if name else base
        if not target.exists():
            return f"File not found: {target}"
        if _OS == "Windows":
            os.startfile(str(target.resolve()))
            return f"Opened '{target.name}' with its associated application."
        elif _OS == "Darwin":
            subprocess.Popen(["open", str(target.resolve())])
            return f"Opened '{target.name}'."
        else:
            subprocess.Popen(["xdg-open", str(target.resolve())])
            return f"Opened '{target.name}'."
    except Exception as e:
        return f"Could not open file: {e}"


def list_drives() -> str:
    """Lists all available storage drives and partitions with free/total space."""
    if _OS != "Windows":
        return get_disk_usage("home")
    import ctypes
    import string
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    drives = []
    for letter in string.ascii_uppercase:
        if bitmask & 1:
            drive_str = f"{letter}:\\"
            try:
                total, used, free = shutil.disk_usage(drive_str)
                drives.append(f"  • Drive {letter}: {_format_size(free)} free of {_format_size(total)}")
            except Exception:
                drives.append(f"  • Drive {letter}: (ready)")
        bitmask >>= 1
    return "Available Drives:\n" + "\n".join(drives)


def find_files(name: str = "", extension: str = "",
               path: str = "home", item_type: str = "all", max_results: int = 20) -> str:
    """Searches for files and folders across drives/directories with metadata and duplicate detection."""
    # Upgrade: the old walk stopped after 1,000 folders and only matched one unbroken substring. The new finder
    # indexes the whole PC and matches any words of the name — use it unless a specific folder was requested.
    if (path or "home").strip().lower() in ("", "home", "~", "all", "pc", "computer", "everywhere"):
        try:
            from actions import file_finder
            kind = "folder" if item_type == "folder" else ("file" if item_type == "file" else "any")
            return file_finder.search_files_text((name or "").strip(), file_type=extension or "", kind=kind, limit=min(max_results, 8))
        except Exception as _e:
            print(f"[file_controller] whole-PC finder unavailable ({_e}); using the legacy walk")
    try:
        search_path = _resolve_path(path)
        if not search_path.exists():
            return f"Search path not found: {path}"

        results = []
        name_l = name.lower().strip() if name else ""
        ext_l = extension.lower().strip() if extension else ""
        if ext_l and not ext_l.startswith("."):
            ext_l = "." + ext_l

        dir_count = 0
        max_dirs = 1000

        for root, dirs, files in os.walk(str(search_path)):
            dir_count += 1
            if dir_count > max_dirs:
                break

            # Search directories if item_type in ("all", "folder", "directory")
            if item_type in ("all", "folder", "directory") and name_l:
                for d in dirs:
                    if name_l in d.lower():
                        d_path = Path(root) / d
                        results.append(f"[Folder] {d} -- {d_path}")
                        if len(results) >= max_results:
                            break

            # Search files if item_type in ("all", "file")
            if item_type in ("all", "file"):
                for f in files:
                    match_name = (not name_l) or (name_l in f.lower())
                    match_ext = (not ext_l) or (f.lower().endswith(ext_l))
                    if match_name and match_ext:
                        f_path = Path(root) / f
                        try:
                            st = f_path.stat()
                            size_str = _format_size(st.st_size)
                            mtime_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
                            results.append(f"[File] {f} ({size_str}, modified {mtime_str}) -- {f_path}")
                        except Exception:
                            results.append(f"[File] {f} -- {f_path}")
                        if len(results) >= max_results:
                            break
            if len(results) >= max_results:
                break

        if not results:
            query = name or extension or "files"
            return f"No matches found for '{query}' in {search_path}"

        msg = f"Found {len(results)} match(es):\n" + "\n".join(results)
        # Check for duplicate names across different directories
        names = [r.split()[1] for r in results if len(r.split()) > 1]
        dupes = set([x for x in names if names.count(x) > 1])
        if dupes:
            msg += f"\n\n[Note: Duplicate names found for {', '.join(dupes)}. Refer to full paths to select the correct one.]"
        return msg

    except Exception as e:
        return f"Search error: {e}"


def get_largest_files(path: str = "downloads", count: int = 10) -> str:
    count = min(count, 50)  # maksimum 50
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Path not found: {path}"

        files = []
        for item in search_path.rglob("*"):
            if item.is_file():
                try:
                    files.append((item.stat().st_size, item))
                except Exception:
                    continue

        files.sort(reverse=True)
        top = files[:count]

        if not top:
            return "No files found."

        lines = [f"Top {len(top)} largest files in {search_path.name}/:"]
        for size, f in top:
            lines.append(f"  {_format_size(size):>10}  {f.name}  ({f.parent})")

        return "\n".join(lines)

    except Exception as e:
        return f"Error: {e}"


def get_disk_usage(path: str = "home") -> str:
    try:
        target = _resolve_path(path)
        usage  = shutil.disk_usage(target)
        pct    = usage.used / usage.total * 100
        return (
            f"Disk usage ({target}):\n"
            f"  Total : {_format_size(usage.total)}\n"
            f"  Used  : {_format_size(usage.used)} ({pct:.1f}%)\n"
            f"  Free  : {_format_size(usage.free)}"
        )
    except Exception as e:
        return f"Could not get disk usage: {e}"


def organize_desktop() -> str:
    type_map = {
        "Images":    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"},
        "Documents": {".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx",
                      ".ppt", ".pptx", ".csv", ".odt", ".ods", ".odp"},
        "Videos":    {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm", ".m4v"},
        "Music":     {".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a"},
        "Archives":  {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"},
        "Code":      {".py", ".js", ".ts", ".html", ".css", ".json", ".xml",
                      ".cpp", ".java", ".cs", ".go", ".rs", ".sh"},
    }

    desktop = _get_desktop()
    moved, skipped = [], []
    journal: list[tuple[Path, Path]] = []   # (where it was, where it went)

    try:
        for item in desktop.iterdir():
            # Leave folders, hidden files and organize-folders untouched
            if item.is_dir() or item.name.startswith("."):
                continue
            if item.name in {k for k in type_map}:
                continue

            ext        = item.suffix.lower()
            target_dir = desktop / "Others"
            for folder, exts in type_map.items():
                if ext in exts:
                    target_dir = desktop / folder
                    break

            target_dir.mkdir(exist_ok=True)
            new_path = target_dir / item.name

            if new_path.exists():
                skipped.append(item.name)
                continue

            origin = item.resolve()
            shutil.move(str(item), str(new_path))
            journal.append((origin, new_path.resolve()))
            moved.append(f"{item.name} → {target_dir.name}/")

        # One command, dozens of moves — so one undo that reverses all of them.
        # Without this, "organize my desktop" is the single least reversible
        # thing the assistant can do to a person's files, and it was completely
        # ungated.
        if journal:
            def _undo_organize(entries=tuple(journal)):
                restored = 0
                for origin, moved_to in entries:
                    try:
                        if moved_to.exists():
                            origin.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(moved_to), str(origin))
                            restored += 1
                    except Exception as e:
                        print(f"[file] undo organize: {moved_to.name}: {e}")
                # Clear away the folders we created, but only while they are
                # empty — anything the user put in since stays.
                for folder in {m.parent for _o, m in entries}:
                    try:
                        if folder.exists() and folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                    except Exception:
                        pass
                return f"{restored} file(s) put back on the desktop."
            push_undo(f"organized the desktop ({len(journal)} files)", _undo_organize)

        result = f"Desktop organized: {len(moved)} files moved."
        if moved:
            preview = moved[:8]
            result += "\n" + "\n".join(preview)
            if len(moved) > 8:
                result += f"\n... and {len(moved) - 8} more."
        if skipped:
            result += f"\n{len(skipped)} file(s) skipped (name conflict)."
        return result

    except Exception as e:
        return f"Could not organize desktop: {e}"


def get_file_info(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        stat = target.stat()
        info = {
            "Name":      target.name,
            "Type":      "Folder" if target.is_dir() else "File",
            "Size":      _format_size(stat.st_size),
            "Location":  str(target.parent),
            "Created":   datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M"),
            "Modified":  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "Extension": target.suffix or "—",
        }
        return "\n".join(f"  {k}: {v}" for k, v in info.items())

    except Exception as e:
        return f"Could not get file info: {e}"

def file_controller(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    path   = params.get("path", "desktop")
    name   = params.get("name", "")

    if player:
        player.write_log(f"[file] {action} {name or path}")

    try:
        if action == "list":
            return list_files(path)

        elif action == "create_file":
            return create_file(path, name=name, content=params.get("content", ""))

        elif action == "create_folder":
            return create_folder(path, name=name)

        elif action == "delete":
            return delete_file(path, name=name)

        elif action == "move":
            return move_file(path, name=name, destination=params.get("destination", ""))

        elif action == "copy":
            return copy_file(path, name=name, destination=params.get("destination", ""))

        elif action == "rename":
            return rename_file(path, name=name, new_name=params.get("new_name", ""))

        elif action == "read":
            return read_file(path, name=name)

        elif action == "write":
            return write_file(
                path, name=name,
                content=params.get("content", ""),
                append=params.get("append", False)
            )

        elif action == "find":
            return find_files(
                name=name or params.get("name", ""),
                extension=params.get("extension", ""),
                path=path,
                max_results=min(int(params.get("max_results", 20)), 50),
            )

        elif action == "open_explorer":
            return open_explorer(path)

        elif action == "show_in_explorer":
            return show_in_explorer(path, name=name)

        elif action == "open_file":
            return open_file(path, name=name)

        elif action == "list_drives":
            return list_drives()

        elif action == "find_folder":
            return find_files(
                name=name or params.get("name", ""),
                path=path,
                item_type="folder",
                max_results=min(int(params.get("max_results", 20)), 50),
            )

        elif action == "largest":
            return get_largest_files(
                path=path,
                count=int(params.get("count", 10)),
            )

        elif action == "disk_usage":
            return get_disk_usage(path)

        elif action == "organize_desktop":
            return organize_desktop()

        elif action == "info":
            return get_file_info(path, name=name)

        else:
            return f"Unknown action: '{action}'"

    except Exception as e:
        return f"File controller error ({action}): {e}"


# ── Tool declarations (auto-discovered by core/action_loader.py) ──────────────
TOOLS = [
    {
        "name": "file_controller",
        "description": "Manages files, folders and drives: list, create_file, create_folder, delete, move, copy, rename, read, write, find, open_explorer, open_file, list_drives, info.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "list | create_file | create_folder | delete | move | copy | rename | read | write | find | find_folder | open_explorer | open_file | list_drives | largest | disk_usage | info"
                },
                "path": {
                    "type": "STRING",
                    "description": "File/folder path or shortcut: desktop, downloads, documents, home, or drive like 'C:\\', 'E:\\'"
                },
                "destination": {
                    "type": "STRING",
                    "description": "Destination path for move/copy"
                },
                "new_name": {
                    "type": "STRING",
                    "description": "New name for rename"
                },
                "content": {
                    "type": "STRING",
                    "description": "Content for create_file/write"
                },
                "name": {
                    "type": "STRING",
                    "description": "File or folder name to search or act upon"
                },
                "extension": {
                    "type": "STRING",
                    "description": "File extension to search (e.g. .py, .pdf)"
                },
                "count": {
                    "type": "INTEGER",
                    "description": "Number of results for largest"
                }
            },
            "required": ["action"]
        },
        "handler": file_controller,
    },
    {
        "name": "open_file",
        "description": "Opens a file using its default associated application (e.g. code in editor, pdf in viewer).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Full path or directory of the file"},
                "name": {"type": "STRING", "description": "Optional file name if path is a directory"}
            },
            "required": ["path"]
        },
        "handler": lambda parameters=None, **kwargs: open_file(
            (parameters or {}).get("path", ""),
            (parameters or {}).get("name", "")
        ),
    },
    {
        "name": "find_file",
        "description": "Looks for a file inside ONE specific folder the user named. For 'find my XYZ file / PDF on my PC', use search_files instead: it searches the whole device and asks before opening.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "File name or part of name to search for"},
                "extension": {"type": "STRING", "description": "Optional file extension (e.g. .py)"},
                "path": {"type": "STRING", "description": "Directory or drive to search in (default: home)"}
            },
            "required": ["name"]
        },
        "handler": lambda parameters=None, **kwargs: find_files(
            name=(parameters or {}).get("name", ""),
            extension=(parameters or {}).get("extension", ""),
            path=(parameters or {}).get("path", "home"),
            item_type="file"
        ),
    },
    {
        "name": "find_folder",
        "description": "Looks for a folder inside ONE specific location the user named. To find a folder anywhere on the PC, use search_files with kind=folder.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Folder name to search for"},
                "path": {"type": "STRING", "description": "Directory or drive to search in (default: home)"}
            },
            "required": ["name"]
        },
        "handler": lambda parameters=None, **kwargs: find_files(
            name=(parameters or {}).get("name", ""),
            path=(parameters or {}).get("path", "home"),
            item_type="folder"
        ),
    },
    {
        "name": "create_folder",
        "description": "Creates a new folder at the specified directory path and verifies its creation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Parent directory path"},
                "name": {"type": "STRING", "description": "Name of the new folder"}
            },
            "required": ["path", "name"]
        },
        "handler": lambda parameters=None, **kwargs: create_folder(
            (parameters or {}).get("path", ""),
            (parameters or {}).get("name", "")
        ),
    },
    {
        "name": "move_file",
        "description": "Moves a file or folder to a destination path and verifies destination existence.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Source file path"},
                "destination": {"type": "STRING", "description": "Destination directory or file path"}
            },
            "required": ["path", "destination"]
        },
        "handler": lambda parameters=None, **kwargs: move_file(
            (parameters or {}).get("path", ""),
            destination=(parameters or {}).get("destination", "")
        ),
    },
    {
        "name": "rename_file",
        "description": "Renames a file or folder and verifies the new name on disk.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Current file path"},
                "new_name": {"type": "STRING", "description": "New file name"}
            },
            "required": ["path", "new_name"]
        },
        "handler": lambda parameters=None, **kwargs: rename_file(
            (parameters or {}).get("path", ""),
            new_name=(parameters or {}).get("new_name", "")
        ),
    },
]
