import os
import re
import csv
import sys
import json
import uuid
import queue
import shutil
import logging
import threading
import platform
import subprocess
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import filedialog, ttk, messagebox
from tkinter.scrolledtext import ScrolledText


APP_NAME = "FileArranger"


def get_app_data_dir():
    """Get folder where logs and undo data are saved (AppData on Windows, .local on Linux)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


APP_DATA_DIR = get_app_data_dir()
LOG_FILE = APP_DATA_DIR / "file_arranger.log"
STATE_FILE = APP_DATA_DIR / "last_operation.json"
BACKUP_ROOT = APP_DATA_DIR / "backups"
MOVE_LOG_DIR = APP_DATA_DIR / "move_logs"
try:
    MOVE_LOG_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(APP_NAME)


CATEGORIES = {
    "Images": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"],
    "Documents": [".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".xls", ".xlsx", ".ppt", ".pptx", ".csv"],
    "Videos": [".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm"],
    "Audio": [".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a"],
    "Archives": [".zip", ".rar", ".7z", ".tar", ".gz", ".bz2"],
    "Code": [".py", ".js", ".html", ".css", ".java", ".cpp", ".c", ".php", ".json", ".xml"],
}


def get_category(filename):
    """Return category name (Images, Documents, etc.) based on file extension."""
    extension = Path(filename).suffix.lower()
    for category, extensions in CATEGORIES.items():
        if extension in extensions:
            return category
    return "Others"


def get_date_folder(filepath, mode):
    """Return date folder name: YYYY-MM (month), YYYY-MM-DD (day), or None."""
    if mode == "none":
        return None
    try:
        modified = datetime.fromtimestamp(os.path.getmtime(filepath))
        return modified.strftime("%Y-%m") if mode == "month" else modified.strftime("%Y-%m-%d")
    except OSError:
        return "Unknown"


def load_last_operation():
    """Load the last arrange operation from JSON (for reverse)."""
    try:
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) and isinstance(data.get("moves"), list) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_last_operation(operation):
    """Save the current operation to JSON so it can be reversed later."""
    temporary = STATE_FILE.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(operation, handle, indent=2, ensure_ascii=False)
    os.replace(temporary, STATE_FILE)


def clear_last_operation():
    """Delete the saved operation after successful reverse."""
    try:
        STATE_FILE.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not clear operation history")


def is_within(path, parent):
    """Check if path is inside parent folder (to avoid scanning destination)."""
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def _norm(path):
    """Resolve a path and normalise case (Windows is case-insensitive)."""
    return os.path.normcase(str(Path(path).resolve()))


def _build_protected_lists():
    """Return (exact, tree). exact = blocked only as the folder itself; tree = blocked with everything inside."""
    exact, tree = set(), set()
    home = Path.home()

    if os.name == "nt":
        drive = os.environ.get("SystemDrive", "C:") + "\\"
        for var in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData"):
            value = os.environ.get(var)
            if value:
                tree.add(_norm(value))
        for name in ("Recovery", "$Recycle.Bin", "System Volume Information", "Boot", "Windows", "PerfLogs"):
            tree.add(_norm(Path(drive) / name))
        tree.add(_norm(home / "AppData"))
        tree.add(_norm(Path(drive) / "Users" / "Default"))
        tree.add(_norm(Path(drive) / "Users" / "All Users"))
        exact.add(_norm(Path(drive) / "Users"))
    else:
        for name in (
            "/root", "/bin", "/sbin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/proc",
            "/run", "/sys", "/usr", "/var", "/opt", "/snap", "/srv",
            "/System", "/Library", "/Applications", "/private",
        ):
            tree.add(_norm(name))
        for name in ("/", "/home", "/Users", "/mnt", "/media"):
            exact.add(_norm(name))

    # The user's own top-level profile folder (not the folders inside it, like Downloads)
    exact.add(_norm(home))
    return exact, tree


PROTECTED_EXACT, PROTECTED_TREE = _build_protected_lists()


def restricted_reason(path):
    """Return a short reason if the folder is restricted (system/root/home level), else None."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return "The folder could not be checked."

    if resolved.parent == resolved:
        return "Drive/filesystem root folders cannot be arranged."

    normalized = _norm(resolved)
    if normalized in PROTECTED_EXACT:
        return "This top-level folder is restricted. Choose a folder inside it instead (e.g. Downloads)."

    for protected in PROTECTED_TREE:
        if normalized == protected or normalized.startswith(protected + os.sep):
            return "This is a system/restricted folder and cannot be arranged."

    return None


# Files that programs/the OS depend on. These are never moved.
PROTECTED_EXTENSIONS = {
    ".exe", ".dll", ".sys", ".lnk", ".bat", ".cmd", ".ini", ".msi", ".drv", ".ocx", ".cpl",
    ".scr", ".com", ".reg", ".inf", ".cat", ".so", ".dylib", ".app", ".desktop", ".service",
}

# Folders that mean "this is a project/app, don't touch it".
PROJECT_FOLDER_NAMES = {
    ".git", ".svn", ".hg", "node_modules", "venv", ".venv", "env", "__pycache__",
    ".idea", ".vscode", "site-packages",
}
PROJECT_MARKER_FILES = {
    "package.json", "pyproject.toml", "requirements.txt", "setup.py", "pom.xml", "build.gradle",
    "cargo.toml", "composer.json", "go.mod", "gemfile", "makefile", "cmakelists.txt", "dockerfile",
    "manage.py", "web.config",
}
PROJECT_MARKER_SUFFIXES = (".sln", ".csproj", ".vcxproj", ".xcodeproj", ".uproject")


def is_hidden_or_system(file_path, filename):
    """True for dotfiles on any OS, and hidden/system-flagged files on Windows."""
    if filename.startswith("."):
        return True
    if os.name == "nt":
        try:
            attributes = os.stat(file_path).st_file_attributes
            # 0x2 = hidden, 0x4 = system
            return bool(attributes & 0x2 or attributes & 0x4)
        except (OSError, AttributeError):
            return False
    return False


def project_marker(folder):
    """Return the name of a project marker found directly inside folder, else None."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name.lower()
                if entry.is_dir(follow_symlinks=False) and name in PROJECT_FOLDER_NAMES:
                    return entry.name
                if entry.is_file(follow_symlinks=False) and (
                    name in PROJECT_MARKER_FILES or name.endswith(PROJECT_MARKER_SUFFIXES)
                ):
                    return entry.name
    except OSError:
        return None
    return None


def collect_files(source, destination, same_folder):
    """Get files to arrange. Returns (files, stats).

    Skips: category folders, the destination, restricted/system folders, project folders,
    program/system files (.exe, .dll, ...) and hidden/system files.
    """
    source_path = Path(source).resolve()
    destination_path = Path(destination).resolve() if destination else source_path
    category_names = set(CATEGORIES) | {"Others"}
    collected = []
    stats = {"protected_files": 0, "hidden_files": 0, "project_folders": []}
    internal_files = {LOG_FILE.resolve(), STATE_FILE.resolve()}

    for current, directories, filenames in os.walk(source_path, topdown=True, followlinks=False):
        current_path = Path(current).resolve()

        kept_directories = []
        for directory in directories:
            child = (current_path / directory).resolve()

            # Skip category folders when arranging in same folder
            if same_folder and directory in category_names and current_path == source_path:
                continue

            # Never walk into restricted/system folders
            if restricted_reason(child):
                continue

            # Skip project/app folders (git repos, node_modules, venvs, solutions, ...)
            if directory.lower() in PROJECT_FOLDER_NAMES or project_marker(child):
                stats["project_folders"].append(str(child))
                continue

            # Skip destination if it's inside source
            if child == destination_path or is_within(child, destination_path):
                continue

            kept_directories.append(directory)

        directories[:] = kept_directories

        for filename in filenames:
            file_path = current_path / filename
            try:
                if not file_path.is_file() or file_path.is_symlink():
                    continue
                if file_path.resolve() in internal_files:
                    continue
                if file_path.suffix.lower() in PROTECTED_EXTENSIONS:
                    stats["protected_files"] += 1
                    continue
                if is_hidden_or_system(file_path, filename):
                    stats["hidden_files"] += 1
                    continue
                collected.append(str(file_path))
            except OSError:
                logger.warning("Could not inspect file: %s", file_path)

    return collected, stats


def unique_path(path):
    """If file exists, return path with (1), (2), etc. appended."""
    path = Path(path)
    if not path.exists():
        return path

    number = 1
    while True:
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        if not candidate.exists():
            return candidate
        number += 1


def open_path(path):
    """Open a file or folder using the system default app."""
    try:
        if platform.system() == "Windows":
            os.startfile(str(path))
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        logger.exception("Cannot open path: %s", path)
        messagebox.showerror("Open Error", f"Cannot open:\n{path}")


# ---------------------------------------------------------------------------
# Move Files (CSV) feature
# ---------------------------------------------------------------------------

HEADER_WORDS = {
    "user", "users", "username", "usernames", "name", "names", "folder", "folders",
    "profile", "profiles", "foldername", "samaccountname",
}
VERSION_SUFFIX = re.compile(r"\.v\d+$", re.IGNORECASE)
INVALID_NAME_CHARS = set('\\/:*?"<>|')

STATUS_TEXT = {
    "ready": "READY",
    "queued": "QUEUED (next batch)",
    "user_not_found": "NOT FOUND (user folder)",
    "subfolder_not_found": "NOT FOUND (folder to move)",
    "empty": "EMPTY (nothing to move)",
    "invalid": "INVALID NAME",
}


def is_safe_folder_name(name):
    """A single folder name only: no path separators, drive letters or '..'."""
    if not name or name in (".", ".."):
        return False
    return not any(char in INVALID_NAME_CHARS for char in name)


def _read_text_with_fallback(csv_path):
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            with open(csv_path, "r", encoding=encoding, newline="") as handle:
                return handle.read()
        except (UnicodeDecodeError, UnicodeError):
            continue
    raise ValueError("Could not read the CSV file (unknown encoding).")


def read_users_from_csv(csv_path):
    """Read user folder names from the first column. Returns (users, invalid_names)."""
    text = _read_text_with_fallback(csv_path)
    users, invalid, seen = [], [], set()
    first_value = True
    for row in csv.reader(text.splitlines()):
        if not row:
            continue
        value = row[0].strip().strip('"').strip()
        if not value:
            continue
        if first_value:
            first_value = False
            if value.lower() in HEADER_WORDS:
                continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        if is_safe_folder_name(value):
            users.append(value)
        else:
            invalid.append(value)
    return users, invalid


def destination_name(user, strip_version):
    """j.acebuche.v6 -> j.acebuche when strip_version is on."""
    if strip_version:
        stripped = VERSION_SUFFIX.sub("", user)
        return stripped or user
    return user


def folder_is_empty(folder):
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def plan_moves(users, invalid, source_root, dest_root, subfolder, strip_version, batch_size):
    """Work out what would happen for every user. Nothing is moved here."""
    plan = []
    batch_count = 0

    for name in invalid:
        plan.append({"user": name, "status": "invalid", "src": None, "dst": None})

    for user in users:
        user_dir = os.path.join(source_root, user)
        src = os.path.join(user_dir, subfolder) if subfolder else user_dir
        dest_user = os.path.join(dest_root, destination_name(user, strip_version))
        dst = os.path.join(dest_user, subfolder) if subfolder else dest_user
        entry = {"user": user, "status": "", "src": src, "dst": dst}

        if not os.path.isdir(user_dir):
            entry["status"] = "user_not_found"
        elif not os.path.isdir(src):
            entry["status"] = "subfolder_not_found"
        elif folder_is_empty(src):
            entry["status"] = "empty"
        elif batch_count < batch_size:
            entry["status"] = "ready"
            batch_count += 1
        else:
            entry["status"] = "queued"
        plan.append(entry)

    return plan


def move_root_problem(path, is_destination):
    """Restriction check for the roots used by Move Files. Network (UNC) paths are allowed."""
    if str(path).startswith("\\\\"):
        return None
    try:
        resolved = Path(path).resolve()
    except OSError:
        return "The folder could not be checked."
    if is_destination and resolved.parent == resolved:
        return None  # moving INTO a drive root is not destructive
    return restricted_reason(path)


def _fallback_move(src, dst):
    """Non-Windows merge-move (robocopy is Windows only). Existing files are kept, not overwritten."""
    failed = 0
    for current, _dirs, files in os.walk(src):
        relative = os.path.relpath(current, src)
        target_dir = dst if relative == "." else os.path.join(dst, relative)
        os.makedirs(target_dir, exist_ok=True)
        for filename in files:
            target = os.path.join(target_dir, filename)
            try:
                if os.path.exists(target):
                    failed += 1
                    continue
                shutil.move(os.path.join(current, filename), target)
            except OSError:
                failed += 1
    for current, _dirs, _files in os.walk(src, topdown=False):
        try:
            os.rmdir(current)
        except OSError:
            pass
    return failed == 0, f"{failed} file(s) could not be moved" if failed else "ok"


def build_robocopy_command(src, dst, log_file):
    return [
        "robocopy", src, dst,
        "/E", "/MOVE", "/R:1", "/W:1", "/MT:4", "/XJ", "/NP",
        f"/UNILOG+:{log_file}",
    ]


def run_move(src, dst, log_file):
    """Move src into dst. Returns (success, detail)."""
    if platform.system() == "Windows":
        command = build_robocopy_command(src, dst, log_file)
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        code = result.returncode
        # robocopy: 0-7 = success (bit flags), 8+ = at least one failure
        return code < 8, f"robocopy exit code {code}"
    return _fallback_move(src, dst)


class MoveFilesWindow(tk.Toplevel):
    """Move per-user folders listed in a CSV from a source root to a destination root."""

    COMMON_FOLDERS = ["Downloads", "Documents", "Desktop", "Pictures", "Music", "Videos"]

    def __init__(self, parent):
        super().__init__(parent)
        self.title("Move Files (CSV)")
        self.geometry("740x680")
        self.minsize(700, 620)
        self.transient(parent)

        self.events = queue.Queue()
        self.busy = False
        self.dry_ok = False
        self.stop_event = threading.Event()

        self.csv_var = tk.StringVar()
        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.subfolder_var = tk.StringVar(value="Downloads")
        self.strip_var = tk.BooleanVar(value=True)
        self.batch_var = tk.StringVar(value="5")

        self._build_ui()
        for var in (self.csv_var, self.source_var, self.dest_var, self.subfolder_var,
                    self.strip_var, self.batch_var):
            var.trace_add("write", lambda *_: self._invalidate())

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._process_events)

    # ----- UI -----
    def _build_ui(self):
        font_label = ("Segoe UI", 10)

        tk.Label(self, text="Moves a folder for each user listed in your CSV (robocopy-style).",
                 font=("Segoe UI", 9), fg="gray").pack(anchor="w", padx=14, pady=(10, 0))

        form = tk.Frame(self)
        form.pack(fill="x", padx=14, pady=(6, 0))
        form.columnconfigure(1, weight=1)
        rows = [
            ("CSV file (users):", self.csv_var, self.browse_csv),
            ("Source root (user folders):", self.source_var, self.browse_source),
            ("Destination root:", self.dest_var, self.browse_dest),
        ]
        for index, (label, var, command) in enumerate(rows):
            tk.Label(form, text=label, font=font_label).grid(row=index, column=0, sticky="w", pady=3)
            tk.Entry(form, textvariable=var).grid(row=index, column=1, sticky="ew", padx=6)
            tk.Button(form, text="Browse", width=9, command=command).grid(row=index, column=2)

        options = tk.Frame(self)
        options.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(options, text="Folder to move:", font=font_label).grid(row=0, column=0, sticky="w")
        ttk.Combobox(options, textvariable=self.subfolder_var, values=self.COMMON_FOLDERS, width=22
                     ).grid(row=0, column=1, sticky="w", padx=6)
        tk.Label(options, text="(inside each user folder; leave blank to move the whole user folder)",
                 font=("Segoe UI", 9), fg="gray").grid(row=0, column=2, sticky="w")

        tk.Label(options, text="Users per batch:", font=font_label).grid(row=1, column=0, sticky="w", pady=(6, 0))
        tk.Spinbox(options, from_=1, to=500, textvariable=self.batch_var, width=6
                   ).grid(row=1, column=1, sticky="w", padx=6, pady=(6, 0))
        tk.Label(options, text="(run again for the next batch)", font=("Segoe UI", 9), fg="gray"
                 ).grid(row=1, column=2, sticky="w", pady=(6, 0))

        tk.Checkbutton(self, text="Remove version suffix from destination folder name (j.acebuche.v6 -> j.acebuche)",
                       variable=self.strip_var, font=font_label).pack(anchor="w", padx=14, pady=(6, 0))

        buttons = tk.Frame(self)
        buttons.pack(fill="x", padx=14, pady=10)
        self.dry_button = tk.Button(buttons, text="1. Dry Run (Preview)", command=self.dry_run,
                                    bg="#2196F3", fg="white", font=("Segoe UI", 10, "bold"), height=2)
        self.dry_button.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.start_button = tk.Button(buttons, text="2. Start Move", command=self.start_move, state="disabled",
                                      bg="#4CAF50", fg="white", font=("Segoe UI", 10, "bold"), height=2)
        self.start_button.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.stop_button = tk.Button(buttons, text="Stop", command=self.request_stop, state="disabled",
                                     bg="#f44336", fg="white", font=("Segoe UI", 10, "bold"), height=2, width=8)
        self.stop_button.pack(side="left")

        self.progress_var = tk.DoubleVar(value=0)
        ttk.Progressbar(self, variable=self.progress_var, maximum=100).pack(fill="x", padx=14)
        self.status_label = tk.Label(self, text="Ready. Run a Dry Run first.", fg="gray", font=font_label)
        self.status_label.pack(pady=(4, 2))

        self.log_box = ScrolledText(self, height=16, font=("Consolas", 9), state="disabled", wrap="none")
        self.log_box.pack(fill="both", expand=True, padx=14, pady=(2, 4))

        tk.Label(self, text=f"Robocopy logs: {MOVE_LOG_DIR}   |   Files are MOVED (removed from source). "
                            "Reverse Last does not undo this.",
                 font=("Segoe UI", 8), fg="gray", wraplength=700, justify="left").pack(padx=14, pady=(0, 8))

    def _log(self, text):
        self.log_box.config(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _clear_log(self):
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")

    def _invalidate(self):
        """Any change to the inputs means the dry run must be repeated."""
        self.dry_ok = False
        if not self.busy and hasattr(self, "start_button"):
            self.start_button.config(state="disabled")

    # ----- browse -----
    def browse_csv(self):
        selected = filedialog.askopenfilename(
            parent=self, filetypes=[("CSV files", "*.csv"), ("Text files", "*.txt"), ("All files", "*.*")]
        )
        if selected:
            self.csv_var.set(selected)

    def browse_source(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.source_var.set(os.path.normpath(selected))

    def browse_dest(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.dest_var.set(os.path.normpath(selected))

    # ----- validation -----
    def _read_inputs(self):
        """Validate everything. Returns a settings dict, or None after showing an error."""
        csv_path = self.csv_var.get().strip()
        source = self.source_var.get().strip()
        dest = self.dest_var.get().strip()
        subfolder = self.subfolder_var.get().strip().strip("\\/")

        try:
            batch = int(self.batch_var.get())
        except ValueError:
            batch = 0

        def fail(message):
            messagebox.showerror("Move Files", message, parent=self)
            return None

        if not csv_path or not os.path.isfile(csv_path):
            return fail("Please choose a valid CSV file.")
        if not source or not os.path.isdir(source):
            return fail("Source root does not exist.")
        if not dest or not os.path.isdir(dest):
            return fail("Destination root does not exist. Create it first, then select it.")
        if subfolder and not is_safe_folder_name(subfolder):
            return fail("'Folder to move' must be a single folder name (no slashes).")
        if batch < 1:
            return fail("Users per batch must be 1 or more.")

        source = os.path.normpath(source)
        dest = os.path.normpath(dest)

        for label, folder, is_dest in (("Source root", source, False), ("Destination root", dest, True)):
            reason = move_root_problem(folder, is_dest)
            if reason:
                return fail(f"{label} is not allowed:\n{folder}\n\n{reason}")

        if os.path.normcase(source) == os.path.normcase(dest) or is_within(dest, source) or is_within(source, dest):
            return fail("Source and destination roots must be separate folders (one cannot be inside the other).")

        try:
            users, invalid = read_users_from_csv(csv_path)
        except (OSError, ValueError, csv.Error) as error:
            return fail(f"Could not read the CSV:\n{error}")
        if not users and not invalid:
            return fail("The CSV has no user names in the first column.")

        return {
            "csv": csv_path, "source": source, "dest": dest, "subfolder": subfolder,
            "strip": self.strip_var.get(), "batch": batch, "users": users, "invalid": invalid,
        }

    def _make_plan(self, settings):
        return plan_moves(
            settings["users"], settings["invalid"], settings["source"], settings["dest"],
            settings["subfolder"], settings["strip"], settings["batch"],
        )

    # ----- dry run -----
    def dry_run(self):
        if self.busy:
            return
        settings = self._read_inputs()
        if not settings:
            return
        plan = self._make_plan(settings)

        self._clear_log()
        counts = {}
        for entry in plan:
            counts[entry["status"]] = counts.get(entry["status"], 0) + 1

        self._log("DRY RUN - nothing has been moved.")
        self._log(f"Users in CSV: {len(plan)}  |  Folder to move: {settings['subfolder'] or '(whole user folder)'}")
        self._log("")
        for entry in plan:
            label = STATUS_TEXT[entry["status"]]
            if entry["status"] in ("ready", "queued"):
                self._log(f"[{label}] {entry['user']}\n      {entry['src']}\n   -> {entry['dst']}")
            else:
                self._log(f"[{label}] {entry['user']}")

        ready = counts.get("ready", 0)
        self._log("")
        self._log(f"This batch will move: {ready} | Queued for next batch: {counts.get('queued', 0)} | "
                  f"Not found: {counts.get('user_not_found', 0) + counts.get('subfolder_not_found', 0)} | "
                  f"Empty: {counts.get('empty', 0)} | Invalid: {counts.get('invalid', 0)}")

        self.dry_ok = ready > 0
        self.start_button.config(state="normal" if self.dry_ok else "disabled")
        self.status_label.config(text=f"Dry run done. {ready} user(s) ready in this batch." if ready
                                 else "Dry run done. Nothing to move.")

    # ----- start -----
    def start_move(self):
        if self.busy or not self.dry_ok:
            return
        settings = self._read_inputs()
        if not settings:
            return
        plan = self._make_plan(settings)
        batch_entries = [entry for entry in plan if entry["status"] == "ready"]
        if not batch_entries:
            messagebox.showinfo("Move Files", "Nothing to move.", parent=self)
            return

        queued = sum(1 for entry in plan if entry["status"] == "queued")
        message = (
            "Files will be MOVED (deleted from the source after copying). This cannot be undone here.\n\n"
            f"From:  {settings['source']}\n"
            f"To:      {settings['dest']}\n"
            f"Folder: {settings['subfolder'] or '(whole user folder)'}\n\n"
            f"Users in this batch: {len(batch_entries)}\n"
            f"Queued for next batch: {queued}\n\n"
            "Did you check the Dry Run list? Continue?"
        )
        if not messagebox.askyesno("Confirm Move", message, icon="warning", parent=self):
            return

        self.busy = True
        self.stop_event.clear()
        self.dry_button.config(state="disabled")
        self.start_button.config(state="disabled")
        self.stop_button.config(state="normal")
        self._clear_log()
        log_file = MOVE_LOG_DIR / f"robocopy_{datetime.now():%Y%m%d_%H%M%S}.log"
        logger.info("MOVE START | users=%d | source=%s | dest=%s", len(batch_entries),
                    settings["source"], settings["dest"])
        threading.Thread(target=self._move_worker, args=(batch_entries, str(log_file), queued), daemon=True).start()

    def request_stop(self):
        self.stop_event.set()
        self.stop_button.config(state="disabled")
        self.status_label.config(text="Stopping after the current user...")

    def _move_worker(self, entries, log_file, queued):
        moved, failed = 0, 0
        total = len(entries)
        for index, entry in enumerate(entries, start=1):
            if self.stop_event.is_set():
                self.events.put(("log", "Stopped by user."))
                break
            self.events.put(("log", f"[{index}/{total}] Moving {entry['user']} ..."))
            try:
                os.makedirs(os.path.dirname(entry["dst"]) or entry["dst"], exist_ok=True)
                success, detail = run_move(entry["src"], entry["dst"], log_file)
            except Exception as error:  # keep going with the next user
                logger.exception("Move failed for %s", entry["user"])
                success, detail = False, str(error)

            if success:
                moved += 1
                self.events.put(("log", f"      DONE ({detail})"))
                logger.info("MOVED | %s | %s -> %s | %s", entry["user"], entry["src"], entry["dst"], detail)
            else:
                failed += 1
                self.events.put(("log", f"      FAILED ({detail})"))
                logger.error("MOVE FAILED | %s | %s", entry["user"], detail)
            self.events.put(("progress", index, total))

        logger.info("MOVE END | moved=%d | failed=%d", moved, failed)
        self.events.put(("finished", moved, failed, queued, log_file))

    def _process_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "log":
                    self._log(event[1])
                elif kind == "progress":
                    _, current, total = event
                    self.progress_var.set(current / total * 100 if total else 0)
                    self.status_label.config(text=f"Processed {current}/{total}")
                elif kind == "finished":
                    _, moved, failed, queued, log_file = event
                    self.busy = False
                    self.dry_ok = False
                    self.dry_button.config(state="normal")
                    self.start_button.config(state="disabled")
                    self.stop_button.config(state="disabled")
                    self.status_label.config(text=f"Done. Moved: {moved} | Failed: {failed}")
                    self._log("")
                    self._log(f"Finished. Moved: {moved} | Failed: {failed} | Still queued: {queued}")
                    self._log(f"Robocopy log: {log_file}")
                    summary = f"Moved: {moved}\nFailed: {failed}\nStill queued: {queued}"
                    if queued:
                        summary += "\n\nRun Dry Run again, then Start Move for the next batch."
                    messagebox.showinfo("Move Files", summary, parent=self)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(100, self._process_events)

    def _on_close(self):
        if self.busy:
            messagebox.showwarning("Busy", "Please wait for the move to finish, or press Stop.", parent=self)
            return
        self.destroy()


# ---------------------------------------------------------------------------
# Folder Sizes feature
# ---------------------------------------------------------------------------

IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003  # NTFS junction
SIZE_UNITS = (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024))
SIZE_CSV_HEADER = ["FolderName", "Domain Profile size", "GB_MB"]


def long_path(path):
    """Windows long-path form (\\\\?\\...) so deep profile folders (>260 chars) can be scanned."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _is_junction(entry):
    """True for NTFS junctions (they are folders that point elsewhere and can cause loops/double counting)."""
    if os.name != "nt":
        return False
    try:
        return getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) == IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def folder_size(path, stop_event=None):
    """Total size in bytes of all files under path. Returns (bytes, error_count), or None if stopped.

    Symlinks and junctions are not followed. Unreadable items are counted as errors and skipped.
    """
    total = 0
    errors = 0
    stack = [long_path(path)]
    while stack:
        if stop_event is not None and stop_event.is_set():
            return None
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not _is_junction(entry):
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        errors += 1
        except OSError:
            errors += 1
    return total, errors


def format_size(num_bytes):
    """Return (number, unit) like ('3.92', 'GB'), ('257', 'MB') or ('0', 'Bytes')."""
    for index, (unit, factor) in enumerate(SIZE_UNITS):
        if num_bytes >= factor:
            value = round(num_bytes / factor, 2)
            if value >= 1024 and index > 0:
                unit, factor = SIZE_UNITS[index - 1]
                value = round(num_bytes / factor, 2)
            return f"{value:.2f}".rstrip("0").rstrip("."), unit
    return str(int(num_bytes)), "Bytes"


def list_size_targets(source_root, users, subfolder):
    """Return (targets, missing). targets = [(name, path)]. If users is None, every subfolder is used."""
    targets, missing = [], []
    if users is None:
        try:
            with os.scandir(source_root) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False) and not _is_junction(entry):
                        path = os.path.join(entry.path, subfolder) if subfolder else entry.path
                        if os.path.isdir(path):
                            targets.append((entry.name, path))
        except OSError:
            pass
        return targets, missing

    for user in users:
        path = os.path.join(source_root, user, subfolder) if subfolder else os.path.join(source_root, user)
        if os.path.isdir(path):
            targets.append((user, path))
        else:
            missing.append(user)
    return targets, missing


def scan_sizes(targets, threads, stop_event, on_result=None):
    """Scan folders in parallel. Returns {name: (bytes, errors)} for folders that finished."""
    results = {}
    with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
        futures = {pool.submit(folder_size, path, stop_event): name for name, path in targets}
        for future in as_completed(futures):
            name = futures[future]
            try:
                outcome = future.result()
            except Exception:
                logger.exception("Size scan failed for %s", name)
                outcome = (0, 1)
            if outcome is None:  # stopped before this folder finished
                continue
            results[name] = outcome
            if on_result:
                on_result(name, outcome[0], outcome[1], len(results))
    return results


def write_size_csv(output_path, rows):
    """rows = [(name, bytes)]. Columns match the Profile Size sheet: FolderName, Domain Profile size, GB_MB."""
    with open(output_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(SIZE_CSV_HEADER)
        for name, num_bytes in rows:
            number, unit = format_size(num_bytes)
            writer.writerow([name, number, unit])


class FolderSizeWindow(tk.Toplevel):
    """Measure the size of each user folder and save the result as a CSV."""

    COMMON_FOLDERS = ["Downloads", "Documents", "Desktop", "Pictures", "Music", "Videos"]

    def __init__(self, parent):
        super().__init__(parent)
        self.title("Folder Sizes (CSV)")
        self.geometry("740x660")
        self.minsize(700, 600)
        self.transient(parent)

        self.events = queue.Queue()
        self.busy = False
        self.stop_event = threading.Event()

        self.source_var = tk.StringVar()
        self.csv_var = tk.StringVar()
        self.subfolder_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.threads_var = tk.StringVar(value="2")

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._process_events)

    def _build_ui(self):
        font_label = ("Segoe UI", 10)
        tk.Label(self, text="Reads the size of each user folder and saves FolderName, Domain Profile size, GB_MB.",
                 font=("Segoe UI", 9), fg="gray").pack(anchor="w", padx=14, pady=(10, 0))

        form = tk.Frame(self)
        form.pack(fill="x", padx=14, pady=(6, 0))
        form.columnconfigure(1, weight=1)
        rows = [
            ("Source root (user folders):", self.source_var, self.browse_source),
            ("Users CSV (optional):", self.csv_var, self.browse_csv),
            ("Save result as (CSV):", self.output_var, self.browse_output),
        ]
        for index, (label, var, command) in enumerate(rows):
            tk.Label(form, text=label, font=font_label).grid(row=index, column=0, sticky="w", pady=3)
            tk.Entry(form, textvariable=var).grid(row=index, column=1, sticky="ew", padx=6)
            tk.Button(form, text="Browse", width=9, command=command).grid(row=index, column=2)

        tk.Label(self, text="No CSV = every folder inside the source root is measured. "
                            "With a CSV, only the listed users are measured (in CSV order).",
                 font=("Segoe UI", 9), fg="gray", wraplength=700, justify="left").pack(anchor="w", padx=14)

        options = tk.Frame(self)
        options.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(options, text="Folder to measure:", font=font_label).grid(row=0, column=0, sticky="w")
        ttk.Combobox(options, textvariable=self.subfolder_var, values=self.COMMON_FOLDERS, width=22
                     ).grid(row=0, column=1, sticky="w", padx=6)
        tk.Label(options, text="(optional, e.g. Downloads; blank = the whole user folder)",
                 font=("Segoe UI", 9), fg="gray").grid(row=0, column=2, sticky="w")
        tk.Label(options, text="Scan threads:", font=font_label).grid(row=1, column=0, sticky="w", pady=(6, 0))
        tk.Spinbox(options, from_=1, to=16, textvariable=self.threads_var, width=6
                   ).grid(row=1, column=1, sticky="w", padx=6, pady=(6, 0))
        tk.Label(options, text="(lower = lighter on the server)", font=("Segoe UI", 9), fg="gray"
                 ).grid(row=1, column=2, sticky="w", pady=(6, 0))

        buttons = tk.Frame(self)
        buttons.pack(fill="x", padx=14, pady=10)
        self.start_button = tk.Button(buttons, text="Start Scan", command=self.start_scan,
                                      bg="#4CAF50", fg="white", font=("Segoe UI", 10, "bold"), height=2)
        self.start_button.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.stop_button = tk.Button(buttons, text="Stop", command=self.request_stop, state="disabled",
                                     bg="#f44336", fg="white", font=("Segoe UI", 10, "bold"), height=2, width=8)
        self.stop_button.pack(side="left")

        self.progress_var = tk.DoubleVar(value=0)
        ttk.Progressbar(self, variable=self.progress_var, maximum=100).pack(fill="x", padx=14)
        self.status_label = tk.Label(self, text="Ready", fg="gray", font=font_label)
        self.status_label.pack(pady=(4, 2))

        self.log_box = ScrolledText(self, height=16, font=("Consolas", 9), state="disabled", wrap="none")
        self.log_box.pack(fill="both", expand=True, padx=14, pady=(2, 4))
        tk.Label(self, text="Read-only: nothing is moved or changed. Sizes use 1024 (GB/MB). "
                            "Large profiles on a network share can take a while.",
                 font=("Segoe UI", 8), fg="gray", wraplength=700, justify="left").pack(padx=14, pady=(0, 8))

    def _log(self, text):
        self.log_box.config(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _clear_log(self):
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.config(state="disabled")

    def browse_source(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.source_var.set(os.path.normpath(selected))

    def browse_csv(self):
        selected = filedialog.askopenfilename(
            parent=self, filetypes=[("CSV files", "*.csv"), ("Text files", "*.txt"), ("All files", "*.*")]
        )
        if selected:
            self.csv_var.set(selected)

    def browse_output(self):
        selected = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", initialfile="folder_sizes.csv",
            filetypes=[("CSV files", "*.csv")],
        )
        if selected:
            self.output_var.set(os.path.normpath(selected))

    def start_scan(self):
        if self.busy:
            return

        source = self.source_var.get().strip()
        csv_path = self.csv_var.get().strip()
        output = self.output_var.get().strip()
        subfolder = self.subfolder_var.get().strip().strip("\\/")
        try:
            threads = int(self.threads_var.get())
        except ValueError:
            threads = 0

        def fail(message):
            messagebox.showerror("Folder Sizes", message, parent=self)

        if not source or not os.path.isdir(source):
            return fail("Source root does not exist.")
        if csv_path and not os.path.isfile(csv_path):
            return fail("The users CSV file was not found.")
        if not output:
            return fail("Choose where to save the result CSV.")
        if not os.path.isdir(os.path.dirname(os.path.abspath(output))):
            return fail("The folder for the result file does not exist.")
        if subfolder and not is_safe_folder_name(subfolder):
            return fail("'Folder to measure' must be a single folder name (no slashes).")
        if not 1 <= threads <= 16:
            return fail("Scan threads must be between 1 and 16.")

        users = None
        invalid = []
        if csv_path:
            try:
                users, invalid = read_users_from_csv(csv_path)
            except (OSError, ValueError, csv.Error) as error:
                return fail(f"Could not read the CSV:\n{error}")
            if not users:
                return fail("The CSV has no valid user names in the first column.")

        source = os.path.normpath(source)
        targets, missing = list_size_targets(source, users, subfolder)
        if not targets:
            return fail("No folders to measure.")

        if os.path.exists(output) and not messagebox.askyesno(
                "Folder Sizes", f"{output}\n\nalready exists. Overwrite it?", parent=self):
            return

        self.busy = True
        self.stop_event.clear()
        self.start_button.config(state="disabled")
        self.stop_button.config(state="normal")
        self.progress_var.set(0)
        self._clear_log()
        self._log(f"Scanning {len(targets)} folder(s) with {threads} thread(s)...")
        for name in invalid:
            self._log(f"[INVALID NAME] {name}")
        for name in missing:
            self._log(f"[NOT FOUND] {name}")
        logger.info("SIZE SCAN START | folders=%d | source=%s | subfolder=%s", len(targets), source, subfolder)

        threading.Thread(
            target=self._scan_worker,
            args=(targets, threads, output, users is not None, len(missing) + len(invalid)),
            daemon=True,
        ).start()

    def request_stop(self):
        self.stop_event.set()
        self.stop_button.config(state="disabled")
        self.status_label.config(text="Stopping...")

    def _scan_worker(self, targets, threads, output, keep_csv_order, skipped_count):
        total = len(targets)

        def on_result(name, num_bytes, errors, done):
            number, unit = format_size(num_bytes)
            note = f"   ({errors} item(s) could not be read)" if errors else ""
            self.events.put(("log", f"{name:<30} {number} {unit}{note}"))
            self.events.put(("progress", done, total))

        try:
            results = scan_sizes(targets, threads, self.stop_event, on_result)
        except Exception as error:
            logger.exception("Size scan crashed")
            self.events.put(("finished", None, 0, skipped_count, str(error), False))
            return

        stopped = self.stop_event.is_set() and len(results) < total
        if keep_csv_order:
            rows = [(name, results[name][0]) for name, _ in targets if name in results]
        else:
            rows = sorted(((name, size) for name, (size, _err) in results.items()), key=lambda r: -r[1])

        error_text = ""
        saved = None
        if rows:
            try:
                write_size_csv(output, rows)
                saved = output
            except OSError as error:
                error_text = f"Could not save the CSV: {error}"
                logger.exception("Could not write size CSV")

        logger.info("SIZE SCAN END | measured=%d | stopped=%s | output=%s", len(rows), stopped, saved)
        self.events.put(("finished", saved, len(rows), skipped_count, error_text, stopped))

    def _process_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "log":
                    self._log(event[1])
                elif kind == "progress":
                    _, done, total = event
                    self.progress_var.set(done / total * 100 if total else 0)
                    self.status_label.config(text=f"Scanned {done}/{total}")
                elif kind == "finished":
                    _, saved, count, skipped, error_text, stopped = event
                    self.busy = False
                    self.start_button.config(state="normal")
                    self.stop_button.config(state="disabled")
                    self.status_label.config(text="Stopped." if stopped else "Done.")
                    self._log("")
                    if error_text:
                        self._log(error_text)
                        messagebox.showerror("Folder Sizes", error_text, parent=self)
                    elif saved:
                        self._log(f"Saved {count} row(s) to: {saved}")
                        if skipped:
                            self._log(f"Not written (not found / invalid): {skipped}")
                        note = "\n\nStopped early: only finished folders were saved." if stopped else ""
                        messagebox.showinfo("Folder Sizes", f"Saved {count} row(s).\n{saved}{note}", parent=self)
                    else:
                        messagebox.showinfo("Folder Sizes", "Nothing was saved.", parent=self)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(100, self._process_events)

    def _on_close(self):
        if self.busy:
            messagebox.showwarning("Busy", "Please wait for the scan to finish, or press Stop.", parent=self)
            return
        self.destroy()


class FileArrangerApp:
    """Main GUI application."""

    def __init__(self, root):
        self.root = root
        self.root.title("File Arranger")
        self.root.geometry("620x610")
        self.root.minsize(580, 570)

        self.events = queue.Queue()
        self.worker = None
        self.busy = False

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.same_folder_var = tk.BooleanVar(value=False)
        self.date_var = tk.StringVar(value="month")
        self.conflict_var = tk.StringVar(value="ask")
        self.progress_var = tk.DoubleVar(value=0)

        self._build_ui()
        self._refresh_reverse_button()
        self.root.after(100, self._process_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        """Create all the GUI widgets."""
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)
        tools_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Tools", menu=tools_menu)
        tools_menu.add_command(label="Move Files (CSV)...", command=self.open_move_window)
        tools_menu.add_command(label="Folder Sizes (CSV)...", command=self.open_size_window)
        tools_menu.add_separator()
        tools_menu.add_command(label="Open Move Logs Folder", command=lambda: open_path(MOVE_LOG_DIR))

        help_menu = tk.Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Help", menu=help_menu)
        help_menu.add_command(label="How to Use", command=self.show_instructions)
        help_menu.add_command(label="Open Log", command=lambda: open_path(LOG_FILE))
        help_menu.add_separator()
        help_menu.add_command(
            label="About",
            command=lambda: messagebox.showinfo("About", "File Arranger\nCreated by Jose Antonio Acebuche"),
        )

        font_label = ("Segoe UI", 10)

        tk.Label(self.root, text="Source Folder:", font=font_label).pack(anchor="w", padx=20, pady=(12, 0))
        source_frame = tk.Frame(self.root)
        source_frame.pack(fill="x", padx=20)
        tk.Entry(source_frame, textvariable=self.source_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        tk.Button(source_frame, text="Browse", command=self.browse_source, width=10).pack(side="left")

        tk.Label(self.root, text="Destination Folder:", font=font_label).pack(anchor="w", padx=20, pady=(9, 0))
        dest_frame = tk.Frame(self.root)
        dest_frame.pack(fill="x", padx=20)
        tk.Entry(dest_frame, textvariable=self.dest_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        tk.Button(dest_frame, text="Browse", command=self.browse_destination, width=10).pack(side="left")

        tk.Label(self.root, text="Leave destination blank when using 'Arrange in same folder'.",
                 font=("Segoe UI", 9), fg="gray").pack(anchor="w", padx=20)

        tk.Checkbutton(self.root, text="Arrange in same folder", variable=self.same_folder_var,
                       font=font_label).pack(anchor="w", padx=20, pady=6)

        tk.Label(self.root, text="Date grouping:", font=font_label).pack(anchor="w", padx=20, pady=(5, 0))
        date_frame = tk.Frame(self.root)
        date_frame.pack(anchor="w", padx=40)
        for label, value in [("Month (2026-11)", "month"), ("Day (2026-11-18)", "day"), ("None", "none")]:
            tk.Radiobutton(date_frame, text=label, variable=self.date_var, value=value, font=font_label).pack(anchor="w")

        tk.Label(self.root, text="When a file with the same name exists:", font=font_label).pack(anchor="w", padx=20, pady=(8, 0))
        conflict_frame = tk.Frame(self.root)
        conflict_frame.pack(anchor="w", padx=40)
        for label, value in [
            ("Ask each time", "ask"),
            ("Replace all (existing files are backed up)", "replace"),
            ("Append all (filename (1).ext)", "append"),
            ("Skip all", "skip"),
        ]:
            tk.Radiobutton(conflict_frame, text=label, variable=self.conflict_var, value=value, font=font_label).pack(anchor="w")

        self.progress = ttk.Progressbar(self.root, variable=self.progress_var, maximum=100, length=560)
        self.progress.pack(padx=20, pady=(14, 6), fill="x")

        self.status_label = tk.Label(self.root, text="Ready", fg="gray", font=font_label)
        self.status_label.pack()

        button_frame = tk.Frame(self.root)
        button_frame.pack(fill="x", padx=20, pady=12)
        self.arrange_button = tk.Button(button_frame, text="Arrange Files", command=self.start_arrange,
                                        bg="#4CAF50", fg="white", font=("Segoe UI", 10, "bold"), height=2)
        self.arrange_button.pack(side="left", fill="x", expand=True, padx=(0, 5))

        self.reverse_button = tk.Button(button_frame, text="Reverse Last", command=self.reverse_last,
                                        bg="#f44336", fg="white", font=("Segoe UI", 10, "bold"), height=2)
        self.reverse_button.pack(side="right", fill="x", expand=True)

        tk.Label(self.root, text=f"Logs and undo data are saved in: {APP_DATA_DIR}",
                 font=("Segoe UI", 8), fg="gray", wraplength=570).pack(padx=15, pady=(0, 8))

    def _refresh_reverse_button(self):
        """Enable Reverse button only if there's a previous operation to undo."""
        self.reverse_button.config(state="normal" if load_last_operation() else "disabled")

    def open_move_window(self):
        """Open the Move Files (CSV) window (only one at a time)."""
        existing = getattr(self, "move_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return
        self.move_window = MoveFilesWindow(self.root)

    def open_size_window(self):
        """Open the Folder Sizes window (only one at a time)."""
        existing = getattr(self, "size_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return
        self.size_window = FolderSizeWindow(self.root)

    def browse_source(self):
        """Open folder dialog for source."""
        selected = filedialog.askdirectory()
        if selected:
            self.source_var.set(selected)

    def browse_destination(self):
        """Open folder dialog for destination."""
        selected = filedialog.askdirectory()
        if selected:
            self.dest_var.set(selected)

    def show_instructions(self):
        """Show help dialog."""
        messagebox.showinfo(
            "How to Use",
            "FILE ARRANGER\n\n"
            "1. Select a source folder.\n"
            "2. Select a destination folder, unless arranging in the same folder.\n"
            "3. Choose date grouping: Month, Day, or None.\n"
            "4. Choose how filename conflicts should be handled.\n"
            "5. Click Arrange Files.\n\n"
            "Safety: system folders, project folders, program files (.exe/.dll) and hidden files are never moved.\n\n"
            "Tools > Move Files (CSV): move each listed user's folder (e.g. Downloads) from a source root to a destination root. "
            "Run the Dry Run first. This is not undone by Reverse Last.\n\n"
            "Tools > Folder Sizes (CSV): reads each user folder's size and saves FolderName, Domain Profile size, GB_MB. "
            "Read-only.\n\n"
            "Reverse Last undoes the most recent completed arrange operation.\n"
            "Existing files replaced by the app are backed up for undo.\n\n"
            "Created by Jose Antonio Acebuche",
        )

    def _validate_inputs(self):
        """Check if source and destination are valid before starting."""
        source = self.source_var.get().strip()
        destination = self.dest_var.get().strip()
        same_folder = self.same_folder_var.get()

        if not source or not os.path.isdir(source):
            messagebox.showerror("Invalid Source", "Please select a valid source folder.")
            return None

        if same_folder:
            destination = source
        elif not destination or not os.path.isdir(destination):
            messagebox.showerror("Invalid Destination", "Please select a valid destination folder.")
            return None

        for label, folder in (("Source", source), ("Destination", destination)):
            reason = restricted_reason(folder)
            if reason:
                messagebox.showerror("Restricted Folder", f"{label} folder is not allowed:\n{folder}\n\n{reason}")
                return None

        marker = project_marker(source)
        if marker:
            messagebox.showerror(
                "Project Folder",
                f"This looks like a project/app folder (found: {marker}).\n\n"
                "Arranging it could break the project. Choose a different folder.",
            )
            return None

        source_real = Path(source).resolve()
        destination_real = Path(destination).resolve()

        if not same_folder and source_real == destination_real:
            messagebox.showerror("Folder Selection", "Source and destination are the same.")
            return None

        if not same_folder and is_within(destination_real, source_real):
            messagebox.showerror("Folder Selection", "Destination cannot be inside the source folder.")
            return None

        return source, destination, same_folder

    def _build_confirm_text(self, files, stats, source, destination, same_folder, date_mode):
        """Build the detailed confirmation message shown before arranging."""
        counts = {}
        for path in files:
            category = get_category(os.path.basename(path))
            counts[category] = counts.get(category, 0) + 1
        breakdown = ", ".join(f"{name}: {count}" for name, count in sorted(counts.items(), key=lambda i: -i[1]))

        target = source if same_folder else destination
        date_text = {"month": "by month", "day": "by day", "none": "no date folders"}.get(date_mode, date_mode)

        lines = [
            "Files will be MOVED out of their current folders.",
            "",
            f"From:  {source}",
            f"To:      {target}",
            f"Layout: Category folders, {date_text}",
            "",
            f"Files to move: {len(files)}",
            breakdown,
            "",
            "Skipped automatically:",
            f"  Program/system files (.exe, .dll, ...): {stats['protected_files']}",
            f"  Hidden files: {stats['hidden_files']}",
            f"  Project folders: {len(stats['project_folders'])}",
            "",
            "Is this the right folder? Continue?",
        ]
        return "\n".join(lines)

    def start_arrange(self):
        """Start the arrange process in a background thread."""
        if self.busy:
            return

        validated = self._validate_inputs()
        if not validated:
            return

        source, destination, same_folder = validated
        date_mode = self.date_var.get()
        conflict_mode = self.conflict_var.get()

        files, stats = collect_files(source, destination, same_folder)
        if not files:
            messagebox.showinfo(
                "No Files",
                "No files to arrange.\n\n"
                f"Skipped program/system files: {stats['protected_files']}\n"
                f"Skipped hidden files: {stats['hidden_files']}\n"
                f"Skipped project folders: {len(stats['project_folders'])}",
            )
            return

        if not messagebox.askyesno("Confirm Arrange", self._build_confirm_text(
            files, stats, source, destination, same_folder, date_mode
        ), icon="warning"):
            return

        self.busy = True
        self.arrange_button.config(state="disabled")
        self.reverse_button.config(state="disabled")
        self.progress_var.set(0)
        self.status_label.config(text="Starting...")

        operation_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:8]
        self.worker = threading.Thread(
            target=self._arrange_worker,
            args=(operation_id, files, source, destination, same_folder, date_mode, conflict_mode),
            daemon=True,
        )
        self.worker.start()

    def _arrange_worker(self, operation_id, files, source, destination, same_folder, date_mode, conflict_mode):
        """Background thread that actually moves the files."""
        moves = []
        moved = 0
        skipped = 0
        total = len(files)
        backup_dir = BACKUP_ROOT / operation_id

        logger.info("ARRANGE START | %s", operation_id)

        for index, filepath in enumerate(files, start=1):
            filename = os.path.basename(filepath)
            category = get_category(filename)
            base_folder = source if same_folder else destination
            date_folder = get_date_folder(filepath, date_mode)
            destination_folder = Path(base_folder) / category
            if date_folder:
                destination_folder /= date_folder

            try:
                destination_folder.mkdir(parents=True, exist_ok=True)
            except OSError:
                skipped += 1
                self.events.put(("progress", index, total, moved, skipped))
                continue

            destination_path = destination_folder / filename
            backup_path = None

            if destination_path.exists():
                if conflict_mode == "ask":
                    response = threading.Event()
                    answer = {"value": "skip"}
                    self.events.put(("conflict", filename, answer, response))
                    response.wait()
                    action = answer["value"]
                else:
                    action = conflict_mode

                if action == "skip":
                    skipped += 1
                    self.events.put(("progress", index, total, moved, skipped))
                    continue

                if action == "append":
                    destination_path = unique_path(destination_path)

                elif action == "replace":
                    try:
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        backup_path = unique_path(backup_dir / filename)
                        shutil.move(str(destination_path), str(backup_path))
                    except OSError:
                        skipped += 1
                        self.events.put(("progress", index, total, moved, skipped))
                        continue

            try:
                shutil.move(filepath, str(destination_path))
                moves.append({
                    "original": filepath,
                    "destination": str(destination_path),
                    "backup": str(backup_path) if backup_path else None,
                })
                moved += 1
                logger.info("MOVED | %s | %s", filepath, destination_path)
            except Exception:
                logger.exception("Could not move: %s", filepath)
                if backup_path and backup_path.exists() and not destination_path.exists():
                    try:
                        shutil.move(str(backup_path), str(destination_path))
                    except OSError:
                        pass
                skipped += 1

            self.events.put(("progress", index, total, moved, skipped))

        operation = {
            "operation_id": operation_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "destination": destination,
            "moves": moves,
        }

        if moves:
            try:
                save_last_operation(operation)
            except OSError:
                logger.exception("Could not save undo history.")

        logger.info("ARRANGE END | moved=%d | skipped=%d", moved, skipped)
        self.events.put(("finished", moved, skipped, source if same_folder else destination, bool(moves)))

    def _process_events(self):
        """Update GUI from background thread events (progress, conflicts, finish)."""
        try:
            while True:
                event = self.events.get_nowait()
                event_type = event[0]

                if event_type == "progress":
                    _, current, total, moved, skipped = event
                    self.progress_var.set(current / total * 100 if total else 0)
                    self.status_label.config(text=f"Processing {current}/{total} | Moved: {moved} | Skipped: {skipped}")

                elif event_type == "conflict":
                    _, filename, answer, response = event
                    choice = messagebox.askyesnocancel(
                        "File Exists",
                        f"{filename}\n\nYes = Replace\nNo = Append\nCancel = Skip",
                    )
                    answer["value"] = "replace" if choice is True else "append" if choice is False else "skip"
                    response.set()

                elif event_type == "finished":
                    _, moved, skipped, output_folder, has_moves = event
                    self.busy = False
                    self.arrange_button.config(state="normal")
                    self.status_label.config(text=f"Done! Moved: {moved} | Skipped: {skipped}")
                    self._refresh_reverse_button()
                    messagebox.showinfo("Done", f"Moved: {moved}\nSkipped: {skipped}")
                    if has_moves and messagebox.askyesno("Open Folder", "Open the destination folder?"):
                        open_path(output_folder)

        except queue.Empty:
            pass

        self.root.after(100, self._process_events)

    def reverse_last(self):
        """Undo the last arrange operation using the saved JSON."""
        if self.busy:
            return

        operation = load_last_operation()
        if not operation or not operation.get("moves"):
            messagebox.showinfo("Reverse", "No operation to reverse.")
            self._refresh_reverse_button()
            return

        moves = operation["moves"]
        if not messagebox.askyesno("Reverse", f"Restore {len(moves)} files?"):
            return

        restored = 0
        skipped = 0

        for move in reversed(moves):
            original = Path(move["original"])
            current = Path(move["destination"])
            backup = Path(move["backup"]) if move.get("backup") else None

            try:
                if not current.exists():
                    skipped += 1
                    continue

                original.parent.mkdir(parents=True, exist_ok=True)

                if original.exists():
                    skipped += 1
                    continue

                shutil.move(str(current), str(original))

                if backup and backup.exists() and not current.exists():
                    shutil.move(str(backup), str(current))

                logger.info("REVERSED | %s", original)
                restored += 1

            except Exception:
                logger.exception("Reverse failed: %s", current)
                skipped += 1

        remaining = [m for m in moves if Path(m["destination"]).exists() or (m.get("backup") and Path(m["backup"]).exists())]
        if remaining:
            operation["moves"] = remaining
            save_last_operation(operation)
        else:
            clear_last_operation()

        self.status_label.config(text=f"Reversed: {restored} | Skipped: {skipped}")
        self._refresh_reverse_button()
        messagebox.showinfo("Reverse Done", f"Restored: {restored}\nSkipped: {skipped}")

    def _on_close(self):
        """Prevent closing while operation is running."""
        if self.busy:
            messagebox.showwarning("Busy", "Please wait for the operation to finish.")
            return
        for attribute, label in (("move_window", "Move Files"), ("size_window", "Folder Sizes")):
            child = getattr(self, attribute, None)
            if child is not None and child.winfo_exists() and child.busy:
                messagebox.showwarning("Busy", f"A {label} operation is still running.")
                return
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = FileArrangerApp(root)
    root.mainloop()
