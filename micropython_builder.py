import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple


STANDARD_BUILD_VARS = {
    "BOARD": "Board name from ports/<port>/boards",
    "BOARD_VARIANT": "Variant name/file for selected board",
    "USER_C_MODULES": "Path to user C modules directory",
    "FROZEN_MANIFEST": "Path to frozen manifest.py",
    "MICROPY_PY_BTREE": "Enable/disable feature (0/1)",
    "MICROPY_PY_SSL": "Enable/disable feature (0/1)",
    "DEBUG": "Enable debug build (0/1)",
    "CFLAGS_EXTRA": "Extra compiler flags",
    "LDFLAGS_EXTRA": "Extra linker flags",
}


EMULATOR_BACKENDS = ["qemu-esp32", "renode"]
EMULATOR_BOARD_PROFILES = ["esp32", "esp32s3", "esp32c3"]

MACRO_PRESETS = [
    {"name": "MICROPY_PY_SSL", "value": "1", "desc": "Enable SSL module"},
    {"name": "MICROPY_PY_BTREE", "value": "1", "desc": "Enable btree module"},
    {"name": "MICROPY_PY_THREAD", "value": "1", "desc": "Enable _thread support"},
    {"name": "MICROPY_REPL_EVENT_DRIVEN", "value": "1", "desc": "Use event-driven REPL"},
    {"name": "MICROPY_BANNER_NAME", "value": '"Custom Build"', "desc": "Customize system banner"},
    {"name": "MICROPY_ERROR_REPORTING", "value": "MICROPY_ERROR_REPORTING_DETAILED", "desc": "Detailed error reporting"},
    {"name": "MICROPY_ENABLE_SCHEDULER", "value": "1", "desc": "Enable scheduler"},
    {"name": "MICROPY_VFS", "value": "1", "desc": "Enable VFS support"},
    {"name": "MICROPY_PY_UJSON", "value": "1", "desc": "Enable ujson module"},
    {"name": "MICROPY_PY_UHASHLIB", "value": "1", "desc": "Enable uhashlib module"},
]


def parse_mk_variables(file_path: Path) -> Dict[str, str]:
    if not file_path.exists() or not file_path.is_file():
        return {}
    variables: Dict[str, str] = {}
    pattern = re.compile(r"^\s*([A-Za-z0-9_]+)\s*[:?+]?=\s*(.*)$")
    for line in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = pattern.match(line)
        if match:
            variables[match.group(1)] = match.group(2).strip()
    return variables


def parse_cmake_variables(file_path: Path) -> Dict[str, str]:
    if not file_path.exists() or not file_path.is_file():
        return {}
    variables: Dict[str, str] = {}
    pattern = re.compile(r"^\s*set\s*\(\s*([A-Za-z0-9_]+)\s+(.+?)\s*\)\s*$", re.IGNORECASE)
    for line in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = pattern.match(stripped)
        if match:
            variables[match.group(1)] = match.group(2).strip()
    return variables


def parse_header_defines(file_path: Path) -> Dict[str, str]:
    if not file_path.exists() or not file_path.is_file():
        return {}
    defines: Dict[str, str] = {}
    pattern = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)\s*(.*)$")
    for line in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*"):
            continue
        match = pattern.match(line)
        if not match:
            continue
        name = match.group(1).strip()
        if "(" in name:
            continue
        value = match.group(2).strip() or "1"
        defines[name] = value
    return defines


def discover_config_options(mp_root: Path, port: str, board: str, variant: str) -> List[Tuple[str, str, str, str]]:
    port_dir = mp_root / "ports" / port
    board_dir = port_dir / "boards" / board

    files: List[Tuple[Path, str]] = []

    for name in ["mpconfigport.mk", "mpconfigport.cmake", "mpconfigport.h"]:
        path = port_dir / name
        if path.exists():
            files.append((path, "port"))

    for name in ["mpconfigboard.mk", "mpconfigboard.cmake", "mpconfigboard.h"]:
        path = board_dir / name
        if path.exists():
            files.append((path, "board"))

    if variant and variant != "<none>":
        variant_candidates = [
            board_dir / "variants" / variant / "mpconfigvariant.mk",
            board_dir / "variants" / variant / "mpconfigvariant.cmake",
            board_dir / "variants" / variant / "mpconfigvariant.h",
            board_dir / f"mpconfigvariant_{variant}.mk",
            board_dir / f"mpconfigvariant_{variant}.cmake",
            board_dir / f"mpconfigvariant_{variant}.h",
            board_dir / f"mpconfigvariant{variant}.mk",
            board_dir / f"mpconfigvariant{variant}.cmake",
            board_dir / f"mpconfigvariant{variant}.h",
        ]
        for path in variant_candidates:
            if path.exists():
                files.append((path, "variant"))

    rows: List[Tuple[str, str, str, str]] = []
    seen_file = set()
    for path, scope in files:
        key = str(path.resolve())
        if key in seen_file:
            continue
        seen_file.add(key)

        suffix = path.suffix.lower()
        try:
            source_path = path.relative_to(mp_root).as_posix()
        except Exception:
            source_path = path.as_posix()

        if suffix == ".mk":
            for name, value in sorted(parse_mk_variables(path).items()):
                rows.append((name, value, source_path, f"{scope}:mk"))
        elif suffix == ".cmake":
            for name, value in sorted(parse_cmake_variables(path).items()):
                rows.append((name, value, source_path, f"{scope}:cmake"))
        elif suffix == ".h":
            for name, value in sorted(parse_header_defines(path).items()):
                rows.append((name, value, source_path, f"{scope}:define"))

    for name, desc in STANDARD_BUILD_VARS.items():
        rows.append((name, desc, "builder", "custom"))

    rows.sort(key=lambda item: (item[0], item[3], item[2]))
    return rows


def detect_ports(mp_root: Path) -> List[str]:
    ports_dir = mp_root / "ports"
    if not ports_dir.exists() or not ports_dir.is_dir():
        return []
    result = []
    for item in sorted(ports_dir.iterdir()):
        if not item.is_dir():
            continue
        if (item / "Makefile").exists() or (item / "CMakeLists.txt").exists():
            result.append(item.name)
    return result


def detect_boards(mp_root: Path, port: str) -> List[str]:
    boards_dir = mp_root / "ports" / port / "boards"
    if not boards_dir.exists() or not boards_dir.is_dir():
        return []
    boards = []
    for item in sorted(boards_dir.iterdir()):
        if not item.is_dir():
            continue
        if (
            (item / "mpconfigboard.mk").exists()
            or (item / "mpconfigboard.cmake").exists()
            or (item / "mpconfigboard.h").exists()
        ):
            boards.append(item.name)
    return boards


def detect_variants(mp_root: Path, port: str, board: str) -> List[str]:
    board_dir = mp_root / "ports" / port / "boards" / board
    variants: List[str] = []

    variants_dir = board_dir / "variants"
    if variants_dir.exists() and variants_dir.is_dir():
        for item in sorted(variants_dir.iterdir()):
            if item.is_dir():
                variants.append(item.name)

    for pattern in ("mpconfigvariant*.mk", "mpconfigvariant*.cmake", "mpconfigvariant*.h"):
        for item in sorted(board_dir.glob(pattern)):
            name = item.stem.replace("mpconfigvariant", "").lstrip("_")
            if not name:
                name = "default"
            if name not in variants:
                variants.append(name)

    return variants


def build_dir_candidates(mp_root: Path, port: str, board: str) -> List[Path]:
    port_dir = mp_root / "ports" / port
    candidates = [
        port_dir / f"build-{board}",
        port_dir / "build",
    ]
    return [path for path in candidates if path.exists()]


def find_firmware_outputs(mp_root: Path, port: str, board: str) -> List[Path]:
    exts = {".bin", ".elf", ".dfu", ".uf2", ".hex"}
    outputs: List[Path] = []
    for candidate in build_dir_candidates(mp_root, port, board):
        for file_path in candidate.rglob("*"):
            if file_path.is_file() and file_path.suffix.lower() in exts:
                outputs.append(file_path)
    outputs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return outputs


def infer_emulator_board_profile(port: str, board: str) -> str:
    value = f"{port}-{board}".lower()
    if "s3" in value:
        return "esp32s3"
    if "c3" in value:
        return "esp32c3"
    return "esp32"


def detect_supported_macros(mp_root: Path, port: str, board: str, variant: str) -> set[str]:
    board_dir = mp_root / "ports" / port / "boards" / board
    paths: List[Path] = [
        board_dir / "mpconfigboard.h",
        board_dir / "mpconfigboard.mk",
    ]

    if variant and variant != "<none>":
        paths.extend(
            [
                board_dir / "variants" / variant / "mpconfigvariant.h",
                board_dir / "variants" / variant / "mpconfigvariant.mk",
                board_dir / f"mpconfigvariant_{variant}.h",
                board_dir / f"mpconfigvariant_{variant}.mk",
                board_dir / f"mpconfigvariant{variant}.h",
                board_dir / f"mpconfigvariant{variant}.mk",
            ]
        )

    tokens: set[str] = set()
    pattern = re.compile(r"\bMICROPY_[A-Z0-9_]+\b")
    for path in paths:
        if not path.exists() or not path.is_file():
            continue
        for token in pattern.findall(path.read_text(encoding="utf-8", errors="ignore")):
            tokens.add(token)
    return tokens


def _to_int(value: str, default: int) -> int:
    try:
        return int(value)
    except Exception:
        return default


class ToolTip:
    def __init__(self, widget: tk.Widget, text: str):
        self.widget = widget
        self.text = text
        self.tip_window: Optional[tk.Toplevel] = None
        self.widget.bind("<Enter>", self._show)
        self.widget.bind("<Leave>", self._hide)

    def _show(self, _event=None):
        if self.tip_window or not self.text:
            return
        x = self.widget.winfo_rootx() + 16
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        tip_window = tk.Toplevel(self.widget)
        tip_window.wm_overrideredirect(True)
        tip_window.wm_geometry(f"+{x}+{y}")
        label = tk.Label(tip_window, text=self.text, background="#ffffe0", relief="solid", borderwidth=1, padx=6, pady=4)
        label.pack()
        self.tip_window = tip_window

    def _hide(self, _event=None):
        if self.tip_window is not None:
            self.tip_window.destroy()
            self.tip_window = None


class MicroPythonBuilderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("MicroPython Firmware Builder")
        self.root.geometry("1260x860")

        self.process: Optional[subprocess.Popen] = None
        self.profile_path: Optional[Path] = None
        self.last_outputs: List[Path] = []

        self.mp_root_var = tk.StringVar()
        self.port_var = tk.StringVar()
        self.board_var = tk.StringVar()
        self.variant_var = tk.StringVar()
        self.jobs_var = tk.StringVar(value="4")
        self.clean_first_var = tk.BooleanVar(value=False)
        self.custom_vars_var = tk.StringVar()
        self.target_var = tk.StringVar(value="all")
        self.status_var = tk.StringVar(value="Idle")
        self.source_repo_url_var = tk.StringVar(value="https://github.com/micropython/micropython.git")
        self.source_branch_var = tk.StringVar(value="master")

        self.frozen_dir_var = tk.StringVar()
        self.banner_text_var = tk.StringVar()
        self.repl_event_var = tk.BooleanVar(value=False)
        self.apply_repl_var = tk.BooleanVar(value=False)

        self.emu_backend_var = tk.StringVar(value="qemu-esp32")
        self.emu_board_var = tk.StringVar(value="esp32")
        self.emu_install_missing_var = tk.BooleanVar(value=True)
        self.emu_extra_args_var = tk.StringVar()

        self.port_combo: Optional[ttk.Combobox] = None
        self.board_combo: Optional[ttk.Combobox] = None
        self.variant_combo: Optional[ttk.Combobox] = None
        self.options_tree: Optional[ttk.Treeview] = None
        self.output_tree: Optional[ttk.Treeview] = None
        self.log_widget: Optional[tk.Text] = None
        self.macro_text: Optional[tk.Text] = None
        self.macro_filter_var = tk.StringVar()
        self.compat_only_var = tk.BooleanVar(value=False)
        self.fullcfg_filter_var = tk.StringVar()
        self.fullcfg_rows: List[Tuple[str, str, str, str]] = []
        self.macro_option_vars: Dict[str, tk.BooleanVar] = {
            item["name"]: tk.BooleanVar(value=False) for item in MACRO_PRESETS
        }
        self.macro_options_container: Optional[ttk.Frame] = None
        self.macro_tooltips: List[ToolTip] = []
        self.fullcfg_tree: Optional[ttk.Treeview] = None

        self._build_ui()

    def _build_ui(self):
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer, highlightthickness=0)
        v_scroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=v_scroll.set)

        v_scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        content = ttk.Frame(canvas, padding=12)
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")

        def _on_content_configure(_event):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(event):
            canvas.itemconfigure(window_id, width=event.width)

        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        content.bind("<Configure>", _on_content_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        canvas.bind_all("<MouseWheel>", _on_mousewheel)

        source_box = ttk.LabelFrame(content, text="MicroPython Source", padding=10)
        source_box.pack(fill="x")

        ttk.Label(source_box, text="MicroPython root").grid(row=0, column=0, sticky="w")
        ttk.Entry(source_box, textvariable=self.mp_root_var).grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=self._pick_mp_root).grid(row=1, column=1, sticky="ew")
        ttk.Button(source_box, text="Use Existing", command=self.use_existing_source).grid(row=1, column=2, sticky="ew", padx=(8, 0))
        ttk.Button(source_box, text="Scan", command=self.scan_tree).grid(row=1, column=3, sticky="ew", padx=(8, 0))

        ttk.Label(source_box, text="Source repo URL").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.source_repo_url_var).grid(row=3, column=0, sticky="ew", padx=(0, 8))
        ttk.Label(source_box, text="Branch").grid(row=2, column=1, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.source_branch_var, width=16).grid(row=3, column=1, sticky="ew")
        src_btns = ttk.Frame(source_box)
        src_btns.grid(row=3, column=2, columnspan=2, sticky="ew", padx=(8, 0))
        ttk.Button(src_btns, text="Clone Latest", command=self.clone_latest_source).pack(side="left")
        ttk.Button(src_btns, text="Pull Latest", command=self.pull_latest_source).pack(side="left", padx=(6, 0))
        source_box.columnconfigure(0, weight=1)

        cfg_box = ttk.LabelFrame(content, text="Build Selection", padding=10)
        cfg_box.pack(fill="x", pady=(10, 0))

        ttk.Label(cfg_box, text="Port").grid(row=0, column=0, sticky="w")
        self.port_combo = ttk.Combobox(cfg_box, textvariable=self.port_var, state="readonly")
        self.port_combo.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        self.port_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_port_changed())

        ttk.Label(cfg_box, text="Board").grid(row=0, column=1, sticky="w")
        self.board_combo = ttk.Combobox(cfg_box, textvariable=self.board_var, state="readonly")
        self.board_combo.grid(row=1, column=1, sticky="ew", padx=(0, 8))
        self.board_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_board_changed())

        ttk.Label(cfg_box, text="Variant").grid(row=0, column=2, sticky="w")
        self.variant_combo = ttk.Combobox(cfg_box, textvariable=self.variant_var, state="readonly")
        self.variant_combo.grid(row=1, column=2, sticky="ew", padx=(0, 8))
        self.variant_combo.bind(
            "<<ComboboxSelected>>",
            lambda _e: (self.refresh_options_view(), self.refresh_full_config_view(), self.refresh_macro_catalog()),
        )

        ttk.Label(cfg_box, text="Target").grid(row=0, column=3, sticky="w")
        ttk.Entry(cfg_box, textvariable=self.target_var, width=10).grid(row=1, column=3, sticky="ew")

        ttk.Label(cfg_box, text="Jobs (-j)").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(cfg_box, textvariable=self.jobs_var, width=8).grid(row=3, column=0, sticky="w")
        ttk.Checkbutton(cfg_box, text="Clean before build", variable=self.clean_first_var).grid(
            row=3, column=1, sticky="w"
        )

        ttk.Label(cfg_box, text="Custom make vars (KEY=VAL ...)").grid(
            row=2, column=2, columnspan=2, sticky="w", pady=(8, 0)
        )
        ttk.Entry(cfg_box, textvariable=self.custom_vars_var).grid(row=3, column=2, columnspan=2, sticky="ew")

        ttk.Label(cfg_box, text="Freeze Python files from folder").grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(cfg_box, textvariable=self.frozen_dir_var).grid(row=5, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        ttk.Button(cfg_box, text="Browse", command=self._pick_frozen_dir).grid(row=5, column=2, sticky="w")

        ttk.Label(cfg_box, text="System banner override (optional)").grid(row=6, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(cfg_box, textvariable=self.banner_text_var).grid(row=7, column=0, columnspan=3, sticky="ew", padx=(0, 8))
        ttk.Checkbutton(cfg_box, text="Apply REPL overrides", variable=self.apply_repl_var).grid(row=7, column=3, sticky="w")
        ttk.Checkbutton(cfg_box, text="REPL event-driven", variable=self.repl_event_var).grid(row=8, column=3, sticky="w")
        ttk.Button(cfg_box, text="Clear Variant Config", command=self.clear_variant_config).grid(
            row=8, column=2, sticky="e", pady=(8, 0)
        )

        for col in range(4):
            cfg_box.columnconfigure(col, weight=1)

        emu_box = ttk.LabelFrame(content, text="Build → Run Image", padding=10)
        emu_box.pack(fill="x", pady=(10, 0))

        ttk.Label(emu_box, text="Backend").grid(row=0, column=0, sticky="w")
        ttk.Combobox(emu_box, textvariable=self.emu_backend_var, values=EMULATOR_BACKENDS, state="readonly").grid(
            row=1, column=0, sticky="ew", padx=(0, 8)
        )

        ttk.Label(emu_box, text="Board profile").grid(row=0, column=1, sticky="w")
        ttk.Combobox(
            emu_box, textvariable=self.emu_board_var, values=EMULATOR_BOARD_PROFILES, state="readonly"
        ).grid(row=1, column=1, sticky="ew", padx=(0, 8))

        ttk.Label(emu_box, text="Extra backend args").grid(row=0, column=2, sticky="w")
        ttk.Entry(emu_box, textvariable=self.emu_extra_args_var).grid(row=1, column=2, sticky="ew", padx=(0, 8))

        ttk.Checkbutton(emu_box, text="Auto-install missing backend", variable=self.emu_install_missing_var).grid(
            row=1, column=3, sticky="w"
        )

        for col in range(4):
            emu_box.columnconfigure(col, weight=1)

        actions = ttk.Frame(content)
        actions.pack(fill="x", pady=(10, 0))

        ttk.Button(actions, text="Build", command=self.start_build).pack(side="left")
        ttk.Button(actions, text="Build + Run", command=self.start_build_and_run).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Run Selected Output", command=self.run_selected_output).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Stop", command=self.stop_build).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Save Profile", command=self.save_profile).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Load Profile", command=self.load_profile).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Clear All", command=self.clear_all).pack(side="left", padx=(8, 0))

        ttk.Label(actions, textvariable=self.status_var).pack(side="right")

        pane = ttk.PanedWindow(content, orient="horizontal")
        pane.pack(fill="both", expand=True, pady=(10, 0))

        left = ttk.LabelFrame(pane, text="Build Options / Variants", padding=8)
        right = ttk.LabelFrame(pane, text="Logs + Outputs", padding=8)
        pane.add(left, weight=2)
        pane.add(right, weight=3)

        self.options_tree = ttk.Treeview(left, columns=("key", "value"), show="headings", height=15)
        self.options_tree.heading("key", text="Option")
        self.options_tree.heading("value", text="Value / Description")
        self.options_tree.column("key", width=220, anchor="w")
        self.options_tree.column("value", width=450, anchor="w")
        self.options_tree.pack(fill="both", expand=True)

        fullcfg_box = ttk.LabelFrame(left, text="Discover Full Config", padding=6)
        fullcfg_box.pack(fill="both", expand=True, pady=(8, 0))
        fullcfg_filter_row = ttk.Frame(fullcfg_box)
        fullcfg_filter_row.pack(fill="x")
        ttk.Label(fullcfg_filter_row, text="Search").pack(side="left")
        fullcfg_filter_entry = ttk.Entry(fullcfg_filter_row, textvariable=self.fullcfg_filter_var)
        fullcfg_filter_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
        fullcfg_filter_entry.bind("<KeyRelease>", lambda _e: self.apply_full_config_filter())
        ttk.Button(fullcfg_filter_row, text="Refresh", command=self.refresh_full_config_view).pack(side="left")

        self.fullcfg_tree = ttk.Treeview(
            fullcfg_box,
            columns=("name", "value", "source", "kind"),
            show="headings",
            height=10,
        )
        self.fullcfg_tree.heading("name", text="Option")
        self.fullcfg_tree.heading("value", text="Value")
        self.fullcfg_tree.heading("source", text="Source")
        self.fullcfg_tree.heading("kind", text="Type")
        self.fullcfg_tree.column("name", width=200, anchor="w")
        self.fullcfg_tree.column("value", width=240, anchor="w")
        self.fullcfg_tree.column("source", width=260, anchor="w")
        self.fullcfg_tree.column("kind", width=110, anchor="center")
        self.fullcfg_tree.pack(fill="both", expand=True, pady=(6, 0))

        macro_box = ttk.LabelFrame(left, text="Macro Overrides (one per line: NAME=VALUE or #define NAME VALUE)", padding=6)
        macro_box.pack(fill="both", expand=True, pady=(8, 0))
        self.macro_text = tk.Text(macro_box, wrap="word", height=10)
        self.macro_text.pack(fill="both", expand=True)
        self.macro_text.insert(
            "1.0",
            "# Examples:\n# MICROPY_PY_SSL=1\n# MICROPY_PY_BTREE=1\n# MICROPY_HELPER_REPL=1\n",
        )

        preset_box = ttk.LabelFrame(left, text="Macro Presets", padding=6)
        preset_box.pack(fill="both", expand=True, pady=(8, 0))
        filter_row = ttk.Frame(preset_box)
        filter_row.pack(fill="x")
        ttk.Label(filter_row, text="Search").pack(side="left")
        macro_filter_entry = ttk.Entry(filter_row, textvariable=self.macro_filter_var)
        macro_filter_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
        macro_filter_entry.bind("<KeyRelease>", lambda _e: self.refresh_macro_catalog())
        ttk.Checkbutton(filter_row, text="Only compatible", variable=self.compat_only_var, command=self.refresh_macro_catalog).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(filter_row, text="Apply Checked", command=self.apply_selected_macro_preset).pack(side="left")

        macro_scroll_container = ttk.Frame(preset_box)
        macro_scroll_container.pack(fill="both", expand=True, pady=(6, 0))
        macro_canvas = tk.Canvas(macro_scroll_container, highlightthickness=0, height=180)
        macro_scroll = ttk.Scrollbar(macro_scroll_container, orient="vertical", command=macro_canvas.yview)
        macro_canvas.configure(yscrollcommand=macro_scroll.set)
        macro_scroll.pack(side="right", fill="y")
        macro_canvas.pack(side="left", fill="both", expand=True)

        self.macro_options_container = ttk.Frame(macro_canvas)
        macro_window_id = macro_canvas.create_window((0, 0), window=self.macro_options_container, anchor="nw")

        self.macro_options_container.bind(
            "<Configure>", lambda _e: macro_canvas.configure(scrollregion=macro_canvas.bbox("all"))
        )
        macro_canvas.bind("<Configure>", lambda e: macro_canvas.itemconfigure(macro_window_id, width=e.width))

        self.log_widget = tk.Text(right, wrap="word", height=17)
        self.log_widget.pack(fill="both", expand=True)
        self.log_widget.configure(state="disabled")

        out_box = ttk.LabelFrame(right, text="Firmware Outputs", padding=8)
        out_box.pack(fill="x", pady=(8, 0))

        self.output_tree = ttk.Treeview(out_box, columns=("path",), show="headings", height=6)
        self.output_tree.heading("path", text="Path")
        self.output_tree.column("path", width=720, anchor="w")
        self.output_tree.pack(fill="x", expand=True)

        self.refresh_macro_catalog()
        self.apply_full_config_filter()

    def _append_log(self, text: str):
        if not self.log_widget:
            return
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", text)
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def _pick_mp_root(self):
        directory = filedialog.askdirectory(title="Select MicroPython root")
        if directory:
            self.mp_root_var.set(directory)
            self.scan_tree()

    def use_existing_source(self):
        directory = filedialog.askdirectory(title="Select existing MicroPython folder (or its parent)")
        if not directory:
            return
        resolved = self._resolve_mp_root(Path(directory))
        if not resolved:
            messagebox.showerror(
                "Invalid source",
                "Could not find a MicroPython source tree (missing ports/).\n"
                "Select the micropython repo root or a parent containing a micropython folder.",
            )
            return
        self.mp_root_var.set(str(resolved))
        self.scan_tree()

    def _append_log_line(self, text: str):
        self.root.after(0, self._append_log, text)

    def _git_available(self) -> bool:
        return shutil.which("git") is not None

    def clone_latest_source(self):
        if not self._git_available():
            messagebox.showerror("Git missing", "Git is required for clone/pull operations.")
            return

        target = filedialog.askdirectory(title="Select parent folder for cloning MicroPython")
        if not target:
            return

        repo_url = self.source_repo_url_var.get().strip()
        branch = self.source_branch_var.get().strip() or "master"
        target_path = Path(target) / "micropython"

        if target_path.exists():
            resolved = self._resolve_mp_root(target_path)
            if resolved:
                use_existing = messagebox.askyesno(
                    "Folder exists",
                    f"Target already exists: {target_path}\nUse this existing source instead?",
                )
                if use_existing:
                    self.mp_root_var.set(str(resolved))
                    self.scan_tree()
                return
            messagebox.showerror(
                "Folder exists",
                f"Target exists but is not a valid MicroPython source: {target_path}\n"
                "Choose another folder or remove/rename the existing one.",
            )
            return

        command = ["git", "clone", "--branch", branch, "--depth", "1", repo_url, str(target_path)]
        self._append_log(f"\n[SOURCE] {' '.join(command)}\n")

        def _run():
            run = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self._append_log_line(run.stdout or "")
            if run.returncode == 0:
                self.mp_root_var.set(str(target_path))
                self.root.after(0, self.scan_tree)
                self._append_log_line("[SOURCE] Clone complete.\n")
            else:
                self._append_log_line(f"[SOURCE] Clone failed (exit {run.returncode}).\n")

        threading.Thread(target=_run, daemon=True).start()

    def pull_latest_source(self):
        if not self._git_available():
            messagebox.showerror("Git missing", "Git is required for clone/pull operations.")
            return

        mp_root = self._mp_root()
        if not mp_root or not (mp_root / ".git").exists():
            messagebox.showerror("Invalid source", "Select a valid git-based MicroPython root first.")
            return

        branch = self.source_branch_var.get().strip() or "master"
        command = ["git", "-C", str(mp_root), "pull", "origin", branch]
        self._append_log(f"\n[SOURCE] {' '.join(command)}\n")

        def _run():
            run = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self._append_log_line(run.stdout or "")
            if run.returncode == 0:
                self._append_log_line("[SOURCE] Pull complete.\n")
                self.root.after(0, self.scan_tree)
            else:
                self._append_log_line(f"[SOURCE] Pull failed (exit {run.returncode}).\n")

        threading.Thread(target=_run, daemon=True).start()

    def _pick_frozen_dir(self):
        directory = filedialog.askdirectory(title="Select folder with Python files to freeze")
        if directory:
            self.frozen_dir_var.set(directory)

    def _mp_root(self) -> Optional[Path]:
        path_text = self.mp_root_var.get().strip()
        if not path_text:
            return None
        path = Path(path_text)
        if not path.exists() or not path.is_dir():
            return None
        resolved = self._resolve_mp_root(path)
        if resolved and str(resolved) != path_text:
            self.mp_root_var.set(str(resolved))
        return resolved

    def _resolve_mp_root(self, selected_path: Path) -> Optional[Path]:
        if not selected_path.exists() or not selected_path.is_dir():
            return None

        candidates: List[Path] = [selected_path]
        if selected_path.name.lower() == "ports":
            candidates.append(selected_path.parent)
        candidates.append(selected_path / "micropython")

        current = selected_path
        for _ in range(3):
            parent = current.parent
            if parent == current:
                break
            candidates.append(parent)
            current = parent

        seen: set[str] = set()
        for candidate in candidates:
            key = str(candidate.resolve()) if candidate.exists() else str(candidate)
            if key in seen:
                continue
            seen.add(key)
            if (candidate / "ports").exists() and (candidate / "ports").is_dir():
                return candidate
        return None

    def _port_dir(self) -> Optional[Path]:
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        if not mp_root or not port:
            return None
        path = mp_root / "ports" / port
        if not path.exists() or not path.is_dir():
            return None
        return path

    def _parse_macro_lines(self) -> Dict[str, str]:
        if not self.macro_text:
            return {}
        raw = self.macro_text.get("1.0", "end").splitlines()
        macros: Dict[str, str] = {}
        for line in raw:
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            if value.startswith("#define "):
                parts = value.split(None, 2)
                if len(parts) >= 3:
                    macros[parts[1]] = parts[2]
                elif len(parts) == 2:
                    macros[parts[1]] = "1"
                continue
            if "=" in value:
                key, val = value.split("=", 1)
                macros[key.strip()] = val.strip()
            else:
                macros[value] = "1"
        return macros

    def refresh_macro_catalog(self):
        if not self.macro_options_container:
            return
        for child in self.macro_options_container.winfo_children():
            child.destroy()
        self.macro_tooltips = []

        needle = self.macro_filter_var.get().strip().lower()
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        variant = self.variant_var.get().strip()
        supported = set()
        if mp_root and port and board:
            supported = detect_supported_macros(mp_root, port, board, variant)

        rows: List[Tuple[str, dict]] = []
        for item in MACRO_PRESETS:
            label = f"{item['name']} {item['value']} {item['desc']}".lower()
            if needle and needle not in label:
                continue
            compat = "supported" if item["name"] in supported else "unknown"
            if self.compat_only_var.get() and compat != "supported":
                continue
            rows.append((compat, item))

        rows.sort(key=lambda pair: (0 if pair[0] == "supported" else 1, pair[1]["name"]))
        for compat, item in rows:
            row = ttk.Frame(self.macro_options_container)
            row.pack(fill="x", pady=2)

            option_var = self.macro_option_vars[item["name"]]
            check = ttk.Checkbutton(row, text=item["name"], variable=option_var)
            check.pack(side="left", padx=(0, 8))

            value_label = ttk.Label(row, text=item["value"], width=36)
            value_label.pack(side="left")

            desc_label = ttk.Label(row, text=item["desc"])
            desc_label.pack(side="left", padx=(8, 8))

            compat_label = ttk.Label(row, text=compat)
            compat_label.pack(side="right")

            tip_text = f"{item['desc']}\nDefines: {item['name']}={item['value']}"
            self.macro_tooltips.append(ToolTip(check, tip_text))
            self.macro_tooltips.append(ToolTip(desc_label, tip_text))

    def _selected_macro_overrides(self) -> Dict[str, str]:
        selected: Dict[str, str] = {}
        for item in MACRO_PRESETS:
            if self.macro_option_vars[item["name"]].get():
                selected[item["name"]] = item["value"]
        return selected

    def apply_selected_macro_preset(self):
        if not self.macro_text:
            return
        selected = self._selected_macro_overrides()
        if not selected:
            messagebox.showinfo("Select preset", "Select at least one macro preset first.")
            return

        existing_lines = self.macro_text.get("1.0", "end").splitlines()
        kv_map: Dict[str, str] = {}
        passthrough: List[str] = []
        for line in existing_lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                passthrough.append(stripped)
                continue
            if stripped.startswith("#define "):
                parts = stripped.split(None, 2)
                if len(parts) >= 3:
                    kv_map[parts[1]] = parts[2]
                elif len(parts) == 2:
                    kv_map[parts[1]] = "1"
                continue
            if "=" in stripped:
                key, val = stripped.split("=", 1)
                kv_map[key.strip()] = val.strip()
            else:
                kv_map[stripped] = "1"

        for key, value in selected.items():
            kv_map[key] = value

        lines: List[str] = []
        if passthrough:
            lines.extend(passthrough)
        for key in sorted(kv_map.keys()):
            lines.append(f"{key}={kv_map[key]}")

        self.macro_text.delete("1.0", "end")
        self.macro_text.insert("1.0", "\n".join(lines) + "\n")

    def _prepare_generated_inputs(self) -> List[str]:
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        if not mp_root or not port or not board:
            return []

        override_dir = mp_root / ".builder_overrides" / f"{port}_{board}"
        override_dir.mkdir(parents=True, exist_ok=True)

        args: List[str] = []

        frozen_dir_text = self.frozen_dir_var.get().strip()
        if frozen_dir_text:
            frozen_dir = Path(frozen_dir_text)
            if frozen_dir.exists() and frozen_dir.is_dir():
                manifest_path = override_dir / "auto_frozen_manifest.py"
                frozen_norm = frozen_dir.resolve().as_posix()
                manifest_path.write_text(
                    "# Auto-generated by micropython_builder.py\n"
                    f"freeze(r\"{frozen_norm}\")\n",
                    encoding="utf-8",
                )
                args.append(f"FROZEN_MANIFEST={manifest_path.as_posix()}")

        macros = self._selected_macro_overrides()
        macros.update(self._parse_macro_lines())

        banner_text = self.banner_text_var.get().strip()
        if banner_text:
            safe_banner = banner_text.replace('"', '\\"')
            macros["MICROPY_BANNER_NAME"] = f'\"{safe_banner}\"'

        if self.apply_repl_var.get():
            macros["MICROPY_REPL_EVENT_DRIVEN"] = "1" if self.repl_event_var.get() else "0"

        if macros:
            header_path = override_dir / "auto_mpy_overrides.h"
            lines = ["/* Auto-generated by micropython_builder.py */"]
            for key, value in sorted(macros.items()):
                lines.append(f"#ifndef {key}")
                lines.append(f"#define {key} {value}")
                lines.append("#endif")
            header_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            args.append(f"CFLAGS_EXTRA=-include {header_path.as_posix()}")

        return args

    def scan_tree(self):
        mp_root = self._mp_root()
        if not mp_root:
            messagebox.showerror(
                "Missing source",
                "Select a valid MicroPython source root first.\n"
                "Tip: use 'Use Existing' and pick either the repo root or its parent folder.",
            )
            return

        self.mp_root_var.set(str(mp_root))

        ports = detect_ports(mp_root)
        if not ports:
            messagebox.showerror(
                "No ports",
                f"No MicroPython ports were detected under: {mp_root / 'ports'}",
            )
            return

        if self.port_combo:
            self.port_combo["values"] = ports

        if self.port_var.get().strip() not in ports:
            self.port_var.set(ports[0])

        self.on_port_changed()

    def on_port_changed(self):
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        if not mp_root or not port:
            return
        boards = detect_boards(mp_root, port)
        if self.board_combo:
            self.board_combo["values"] = boards
        if not boards:
            self.board_var.set("")
            if self.variant_combo:
                self.variant_combo["values"] = ["<none>"]
            self.variant_var.set("<none>")
            self.refresh_options_view()
            self.refresh_full_config_view()
            self.refresh_macro_catalog()
            return
        if boards:
            if self.board_var.get().strip() not in boards:
                self.board_var.set(boards[0])
            self.on_board_changed()

    def on_board_changed(self):
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        if not mp_root or not port or not board:
            if self.variant_combo:
                self.variant_combo["values"] = ["<none>"]
            self.variant_var.set("<none>")
            self.refresh_options_view()
            self.refresh_full_config_view()
            self.refresh_macro_catalog()
            return

        self.emu_board_var.set(infer_emulator_board_profile(port, board))

        variants = detect_variants(mp_root, port, board)
        variant_values = ["<none>"] + variants
        if self.variant_combo:
            self.variant_combo["values"] = variant_values

        current_variant = self.variant_var.get().strip()
        if current_variant not in variant_values:
            self.variant_var.set("<none>")

        self.refresh_options_view()
        self.refresh_full_config_view()
        self.refresh_macro_catalog()

    def refresh_options_view(self):
        if not self.options_tree:
            return
        for row in self.options_tree.get_children():
            self.options_tree.delete(row)

        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        variant = self.variant_var.get().strip()
        if not mp_root or not port or not board:
            return

        self.options_tree.insert("", "end", values=("PORT", port))
        self.options_tree.insert("", "end", values=("BOARD", board))
        self.options_tree.insert("", "end", values=("VARIANT", variant if variant and variant != "<none>" else "<none>"))

        board_mk = mp_root / "ports" / port / "boards" / board / "mpconfigboard.mk"
        board_vars = parse_mk_variables(board_mk)
        for key, value in sorted(board_vars.items()):
            self.options_tree.insert("", "end", values=(f"board:{key}", value))

        if variant and variant != "<none>":
            board_dir = mp_root / "ports" / port / "boards" / board
            candidate_files = [
                board_dir / "variants" / variant / "mpconfigvariant.mk",
                board_dir / f"mpconfigvariant_{variant}.mk",
                board_dir / f"mpconfigvariant{variant}.mk",
            ]
            for candidate in candidate_files:
                if candidate.exists():
                    variant_vars = parse_mk_variables(candidate)
                    for key, value in sorted(variant_vars.items()):
                        self.options_tree.insert("", "end", values=(f"variant:{key}", value))
                    break

        for key, desc in STANDARD_BUILD_VARS.items():
            self.options_tree.insert("", "end", values=(f"custom:{key}", desc))

        self.options_tree.insert("", "end", values=("tweak:banner", "Set custom runtime banner text"))
        self.options_tree.insert("", "end", values=("tweak:repl", "Toggle event-driven REPL + custom macro overrides"))
        self.options_tree.insert("", "end", values=("tweak:frozen", "Freeze Python driver/module files into image"))

    def refresh_full_config_view(self):
        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        variant = self.variant_var.get().strip()

        if not mp_root or not port or not board:
            self.fullcfg_rows = []
            self.apply_full_config_filter()
            return

        self.fullcfg_rows = discover_config_options(mp_root, port, board, variant)
        self.apply_full_config_filter()

    def apply_full_config_filter(self):
        if not self.fullcfg_tree:
            return
        for row in self.fullcfg_tree.get_children():
            self.fullcfg_tree.delete(row)

        needle = self.fullcfg_filter_var.get().strip().lower()
        for name, value, source, kind in self.fullcfg_rows:
            haystack = f"{name} {value} {source} {kind}".lower()
            if needle and needle not in haystack:
                continue
            self.fullcfg_tree.insert("", "end", values=(name, value, source, kind))

    def _build_command(self, target_override: Optional[str] = None) -> Optional[Tuple[List[str], Path]]:
        port_dir = self._port_dir()
        if not port_dir:
            return None

        board = self.board_var.get().strip()
        if not board:
            return None

        jobs = max(1, _to_int(self.jobs_var.get().strip(), 4))
        target = target_override if target_override else (self.target_var.get().strip() or "all")

        command = ["make", "-C", str(port_dir), f"BOARD={board}"]

        variant = self.variant_var.get().strip()
        if variant and variant != "<none>":
            command.append(f"BOARD_VARIANT={variant}")

        command.extend(self._prepare_generated_inputs())

        custom_vars = self.custom_vars_var.get().strip()
        if custom_vars:
            command.extend(shlex.split(custom_vars))

        command.extend([f"-j{jobs}", target])
        return command, port_dir

    def start_build(self):
        self._start_build(run_after=False)

    def start_build_and_run(self):
        self._start_build(run_after=True)

    def _start_build(self, run_after: bool):
        if self.process and self.process.poll() is None:
            messagebox.showinfo("Build running", "A build is already in progress.")
            return

        prepared = self._build_command()
        if not prepared:
            messagebox.showerror("Invalid configuration", "Select valid MicroPython root / port / board first.")
            return
        command, port_dir = prepared

        self._append_log("\n===== Build started =====\n")
        self._append_log(f"Command: {' '.join(command)}\n")

        if self.clean_first_var.get():
            clean_prepared = self._build_command(target_override="clean")
            if clean_prepared is None:
                return
            clean_cmd, _ = clean_prepared
            self._append_log(f"Pre-clean: {' '.join(clean_cmd)}\n")
            clean_run = subprocess.run(clean_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self._append_log(clean_run.stdout or "")
            if clean_run.returncode != 0:
                self._append_log(f"\nClean failed with exit code {clean_run.returncode}\n")
                self.status_var.set(f"Clean failed ({clean_run.returncode})")
                return

        self.process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=str(port_dir),
        )
        self.status_var.set("Building")

        def _stream():
            assert self.process is not None
            if self.process.stdout:
                for line in self.process.stdout:
                    self.root.after(0, self._append_log, line)
            code = self.process.wait()
            self.root.after(0, self._build_finished, code, run_after)

        threading.Thread(target=_stream, daemon=True).start()

    def _build_finished(self, code: int, run_after: bool):
        self.status_var.set(f"Build finished ({code})")
        self._append_log(f"\n===== Build finished (exit {code}) =====\n")
        self.refresh_outputs_view()
        if code == 0 and run_after:
            self.run_latest_output()

    def refresh_outputs_view(self):
        if not self.output_tree:
            return
        for row in self.output_tree.get_children():
            self.output_tree.delete(row)

        mp_root = self._mp_root()
        port = self.port_var.get().strip()
        board = self.board_var.get().strip()
        if not mp_root or not port or not board:
            self.last_outputs = []
            return

        self.last_outputs = find_firmware_outputs(mp_root, port, board)[:40]
        for item in self.last_outputs:
            self.output_tree.insert("", "end", values=(str(item),))

    def stop_build(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.status_var.set("Stopping")

    def clear_variant_config(self):
        self.variant_var.set("<none>")
        self.target_var.set("all")
        self.jobs_var.set("4")
        self.clean_first_var.set(False)
        self.custom_vars_var.set("")
        self.frozen_dir_var.set("")
        self.banner_text_var.set("")
        self.apply_repl_var.set(False)
        self.repl_event_var.set(False)
        for option_var in self.macro_option_vars.values():
            option_var.set(False)
        if self.macro_text:
            self.macro_text.delete("1.0", "end")
            self.macro_text.insert(
                "1.0",
                "# Examples:\n# MICROPY_PY_SSL=1\n# MICROPY_PY_BTREE=1\n# MICROPY_HELPER_REPL=1\n",
            )
        self.refresh_full_config_view()
        self.refresh_macro_catalog()

    def clear_all(self):
        self.mp_root_var.set("")
        self.port_var.set("")
        self.board_var.set("")
        self.variant_var.set("<none>")
        self.clear_variant_config()

        self.source_repo_url_var.set("https://github.com/micropython/micropython.git")
        self.source_branch_var.set("master")

        self.emu_backend_var.set("qemu-esp32")
        self.emu_board_var.set("esp32")
        self.emu_install_missing_var.set(True)
        self.emu_extra_args_var.set("")

        if self.port_combo:
            self.port_combo["values"] = []
        if self.board_combo:
            self.board_combo["values"] = []
        if self.variant_combo:
            self.variant_combo["values"] = ["<none>"]

        if self.options_tree:
            for row in self.options_tree.get_children():
                self.options_tree.delete(row)
        if self.fullcfg_tree:
            for row in self.fullcfg_tree.get_children():
                self.fullcfg_tree.delete(row)
        if self.output_tree:
            for row in self.output_tree.get_children():
                self.output_tree.delete(row)

        self.fullcfg_rows = []
        self.fullcfg_filter_var.set("")
        self.last_outputs = []
        self.profile_path = None
        if self.log_widget:
            self.log_widget.configure(state="normal")
            self.log_widget.delete("1.0", "end")
            self.log_widget.configure(state="disabled")
        self.status_var.set("Idle")
        self.apply_full_config_filter()
        self.refresh_macro_catalog()

    def _run_image_in_emulator(self, image_path: Path):
        app_path = Path(__file__).resolve().parent / "app.py"
        if not app_path.exists():
            messagebox.showerror("Missing emulator", f"Cannot find emulator app: {app_path}")
            return

        command = [
            sys.executable,
            str(app_path),
            "--run-image",
            "--image",
            str(image_path),
            "--backend",
            self.emu_backend_var.get().strip() or "qemu-esp32",
            "--board",
            self.emu_board_var.get().strip() or "esp32",
            "--backend-args",
            self.emu_extra_args_var.get().strip(),
            "--install-missing",
            "1" if self.emu_install_missing_var.get() else "0",
        ]

        self._append_log(f"\n[RUN] Launching emulator: {' '.join(command)}\n")
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

    def run_latest_output(self):
        if not self.last_outputs:
            self.refresh_outputs_view()
        if not self.last_outputs:
            messagebox.showerror("No output", "No firmware outputs found to run.")
            return
        self._run_image_in_emulator(self.last_outputs[0])

    def run_selected_output(self):
        if not self.output_tree:
            return
        selected = self.output_tree.selection()
        if not selected:
            self.run_latest_output()
            return
        values = self.output_tree.item(selected[0], "values")
        if not values:
            self.run_latest_output()
            return
        path = Path(str(values[0]))
        if not path.exists():
            messagebox.showerror("Missing output", f"Selected output no longer exists: {path}")
            return
        self._run_image_in_emulator(path)

    def _current_profile(self) -> dict:
        macro_payload = ""
        if self.macro_text:
            macro_payload = self.macro_text.get("1.0", "end")
        return {
            "mp_root": self.mp_root_var.get().strip(),
            "port": self.port_var.get().strip(),
            "board": self.board_var.get().strip(),
            "variant": self.variant_var.get().strip(),
            "target": self.target_var.get().strip(),
            "jobs": self.jobs_var.get().strip(),
            "clean_first": bool(self.clean_first_var.get()),
            "custom_vars": self.custom_vars_var.get().strip(),
            "frozen_dir": self.frozen_dir_var.get().strip(),
            "banner_text": self.banner_text_var.get().strip(),
            "apply_repl": bool(self.apply_repl_var.get()),
            "repl_event": bool(self.repl_event_var.get()),
            "macro_text": macro_payload,
            "macro_options": {
                name: bool(var.get()) for name, var in self.macro_option_vars.items()
            },
            "compat_only": bool(self.compat_only_var.get()),
            "emu_backend": self.emu_backend_var.get().strip(),
            "emu_board": self.emu_board_var.get().strip(),
            "emu_extra_args": self.emu_extra_args_var.get().strip(),
            "emu_install_missing": bool(self.emu_install_missing_var.get()),
            "source_repo_url": self.source_repo_url_var.get().strip(),
            "source_branch": self.source_branch_var.get().strip(),
        }

    def save_profile(self):
        file_path = filedialog.asksaveasfilename(
            title="Save builder profile",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
        )
        if not file_path:
            return
        payload = self._current_profile()
        Path(file_path).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.profile_path = Path(file_path)
        self.status_var.set(f"Profile saved: {self.profile_path.name}")

    def load_profile(self):
        file_path = filedialog.askopenfilename(title="Load builder profile", filetypes=[("JSON", "*.json")])
        if not file_path:
            return
        payload = json.loads(Path(file_path).read_text(encoding="utf-8"))
        self.profile_path = Path(file_path)

        self.mp_root_var.set(str(payload.get("mp_root", "")))
        self.scan_tree()

        self.port_var.set(str(payload.get("port", "")))
        self.on_port_changed()
        self.board_var.set(str(payload.get("board", "")))
        self.on_board_changed()

        variant_value = str(payload.get("variant", "<none>"))
        if not variant_value:
            variant_value = "<none>"
        self.variant_var.set(variant_value)

        self.target_var.set(str(payload.get("target", "all")))
        self.jobs_var.set(str(payload.get("jobs", "4")))
        self.clean_first_var.set(bool(payload.get("clean_first", False)))
        self.custom_vars_var.set(str(payload.get("custom_vars", "")))

        self.frozen_dir_var.set(str(payload.get("frozen_dir", "")))
        self.banner_text_var.set(str(payload.get("banner_text", "")))
        self.apply_repl_var.set(bool(payload.get("apply_repl", False)))
        self.repl_event_var.set(bool(payload.get("repl_event", False)))

        self.emu_backend_var.set(str(payload.get("emu_backend", "qemu-esp32")))
        self.emu_board_var.set(str(payload.get("emu_board", "esp32")))
        self.emu_extra_args_var.set(str(payload.get("emu_extra_args", "")))
        self.emu_install_missing_var.set(bool(payload.get("emu_install_missing", True)))
        self.source_repo_url_var.set(str(payload.get("source_repo_url", "https://github.com/micropython/micropython.git")))
        self.source_branch_var.set(str(payload.get("source_branch", "master")))

        if self.macro_text:
            self.macro_text.delete("1.0", "end")
            self.macro_text.insert("1.0", str(payload.get("macro_text", "")))

        macro_options = payload.get("macro_options", {})
        if isinstance(macro_options, dict):
            for name, var in self.macro_option_vars.items():
                var.set(bool(macro_options.get(name, False)))

        self.compat_only_var.set(bool(payload.get("compat_only", False)))

        self.refresh_options_view()
        self.refresh_full_config_view()
        self.refresh_macro_catalog()
        self.status_var.set(f"Profile loaded: {self.profile_path.name}")


def main():
    root = tk.Tk()
    app = MicroPythonBuilderApp(root)

    default_mp = Path.cwd() / "micropython"
    if default_mp.exists():
        app.mp_root_var.set(str(default_mp))
        app.scan_tree()

    root.mainloop()


if __name__ == "__main__":
    main()
