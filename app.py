import argparse
import builtins
from collections import deque
import gc
import hashlib
import json
import os
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from types import ModuleType
from typing import Any, Callable, Dict, Optional


def _format_mac(seed: str) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()[:6]
    return ":".join(f"{byte:02X}" for byte in digest)


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except Exception:
        return int(default)


IMAGE_BACKEND_TEMPLATES = {
    "qemu-esp32": {
        "binary": "qemu-system-xtensa",
        "args": [
            "-nographic",
            "-machine",
            "{machine}",
            "-drive",
            "file={image},if=mtd,format=raw",
            "-serial",
            "mon:stdio",
        ],
    },
    "renode": {
        "binary": "renode",
        "args": [
            "--disable-gui",
            "--console",
            "-e",
            "mach create; machine LoadPlatformDescription @scripts/single-node/{renode_repl}; sysbus LoadBinary @{image} {flash_addr}; start",
        ],
    },
}


BOARD_PROFILES = {
    "esp32": {
        "machine": "esp32",
        "renode_repl": "esp32-wrover-kit.resc",
        "flash_addr": "0x1000",
        "boot_addr": "0x1000",
        "partition_addr": "0x8000",
        "app_addr": "0x10000",
    },
    "esp32s3": {
        "machine": "esp32s3",
        "renode_repl": "esp32-s3.repl",
        "flash_addr": "0x0",
        "boot_addr": "0x0",
        "partition_addr": "0x8000",
        "app_addr": "0x10000",
    },
    "esp32c3": {
        "machine": "esp32c3",
        "renode_repl": "esp32c3.repl",
        "flash_addr": "0x0",
        "boot_addr": "0x0",
        "partition_addr": "0x8000",
        "app_addr": "0x10000",
    },
}


FLASH_LAYOUT_PRESETS = {
    "single-image": "Single merged flash image",
    "split-idf": "Split ESP-IDF images (bootloader + partition + app)",
}


def _run_command_capture(command: list[str]) -> tuple[int, str]:
    process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return process.returncode, process.stdout or ""


def _backend_binary_for(backend: str) -> str:
    backend_cfg = IMAGE_BACKEND_TEMPLATES.get(backend, {})
    return str(backend_cfg.get("binary", ""))


def detect_esp_idf_artifacts(build_dir: Path, board: str) -> Dict[str, Optional[Path]]:
    board_cfg = BOARD_PROFILES.get(board, BOARD_PROFILES["esp32"])
    boot_addr = str(board_cfg.get("boot_addr", "0x1000")).lower()
    partition_addr = str(board_cfg.get("partition_addr", "0x8000")).lower()
    app_addr = str(board_cfg.get("app_addr", "0x10000")).lower()

    detected: Dict[str, Optional[Path]] = {
        "bootloader": None,
        "partition": None,
        "app": None,
        "image": None,
    }

    flasher_args = build_dir / "flasher_args.json"
    if flasher_args.exists():
        try:
            payload = json.loads(flasher_args.read_text(encoding="utf-8"))
            flash_files = payload.get("flash_files", {})
            for offset, rel in flash_files.items():
                rel_path = Path(str(rel))
                candidate = rel_path if rel_path.is_absolute() else build_dir / rel_path
                if not candidate.exists():
                    continue
                offset_key = str(offset).lower()
                if offset_key == boot_addr:
                    detected["bootloader"] = candidate
                elif offset_key == partition_addr:
                    detected["partition"] = candidate
                elif offset_key == app_addr:
                    detected["app"] = candidate
        except Exception:
            pass

    if detected["bootloader"] is None:
        for candidate in [build_dir / "bootloader" / "bootloader.bin", build_dir / "bootloader.bin"]:
            if candidate.exists():
                detected["bootloader"] = candidate
                break

    if detected["partition"] is None:
        for candidate in [build_dir / "partition_table" / "partition-table.bin", build_dir / "partition-table.bin"]:
            if candidate.exists():
                detected["partition"] = candidate
                break

    if detected["app"] is None:
        excluded = {"bootloader.bin", "partition-table.bin", "ota_data_initial.bin"}
        app_bins = [p for p in sorted(build_dir.glob("*.bin")) if p.name.lower() not in excluded]
        if app_bins:
            detected["app"] = app_bins[0]

    merged_candidates = [build_dir / "firmware.bin", build_dir / "flash.bin", build_dir / "merged.bin"]
    for candidate in merged_candidates:
        if candidate.exists():
            detected["image"] = candidate
            break

    if detected["image"] is None:
        detected["image"] = detected["app"]

    return detected


def install_runtime_dependencies(install_qemu: bool, install_renode: bool, log: Callable[[str], None] = print) -> bool:
    success = True

    log("[DEPS] Installing Python dependencies...")
    pip_cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "pip", "requests"]
    pip_code, pip_out = _run_command_capture(pip_cmd)
    if pip_out.strip():
        log(pip_out.rstrip())
    if pip_code != 0:
        log(f"[DEPS] Python dependency install failed with code {pip_code}")
        success = False

    package_manager_attempts = []
    if install_qemu:
        if shutil.which("qemu-system-xtensa") is None:
            log("[DEPS] qemu-system-xtensa not found; trying package managers...")
            package_manager_attempts.extend(
                [
                    ["winget", "install", "-e", "--id", "qemu.qemu", "--accept-package-agreements", "--accept-source-agreements"],
                    ["winget", "install", "-e", "--id", "Espressif.QEMU", "--accept-package-agreements", "--accept-source-agreements"],
                    ["choco", "install", "qemu", "-y"],
                    ["scoop", "install", "qemu"],
                ]
            )

    if install_renode:
        if shutil.which("renode") is None:
            log("[DEPS] renode not found; trying package managers...")
            package_manager_attempts.extend(
                [
                    ["winget", "install", "-e", "--id", "Antmicro.Renode", "--accept-package-agreements", "--accept-source-agreements"],
                    ["choco", "install", "renode", "-y"],
                    ["scoop", "install", "renode"],
                ]
            )

    for attempt in package_manager_attempts:
        if not attempt:
            continue
        manager = attempt[0]
        if shutil.which(manager) is None:
            continue
        log(f"[DEPS] Trying: {' '.join(attempt)}")
        code, output = _run_command_capture(attempt)
        if output.strip():
            log(output.rstrip())
        if code == 0:
            if install_qemu and shutil.which("qemu-system-xtensa"):
                log("[DEPS] QEMU install succeeded.")
                install_qemu = False
            if install_renode and shutil.which("renode"):
                log("[DEPS] Renode install succeeded.")
                install_renode = False
        if not install_qemu and not install_renode:
            break

    if install_qemu and shutil.which("qemu-system-xtensa") is None:
        log("[DEPS] QEMU still missing after automated install attempts.")
        success = False
    if install_renode and shutil.which("renode") is None:
        log("[DEPS] Renode still missing after automated install attempts.")
        success = False

    return success


def _build_image_backend_command(
    backend: str,
    board: str,
    image_path: Path,
    extra_args: str,
    flash_layout: str = "single-image",
    bootloader_image: Optional[Path] = None,
    partition_image: Optional[Path] = None,
    app_image: Optional[Path] = None,
) -> list[str]:
    backend_cfg = IMAGE_BACKEND_TEMPLATES.get(backend)
    if not backend_cfg:
        raise ValueError(f"Unsupported backend: {backend}")

    board_cfg = BOARD_PROFILES.get(board, BOARD_PROFILES["esp32"])
    format_args = {
        "image": str(image_path),
        "machine": board_cfg["machine"],
        "renode_repl": board_cfg["renode_repl"],
        "flash_addr": board_cfg["flash_addr"],
        "boot_addr": board_cfg.get("boot_addr", "0x1000"),
        "partition_addr": board_cfg.get("partition_addr", "0x8000"),
        "app_addr": board_cfg.get("app_addr", "0x10000"),
    }

    command = [backend_cfg["binary"]]
    for part in backend_cfg["args"]:
        command.append(part.format(**format_args))

    if backend == "qemu-esp32" and flash_layout == "split-idf":
        split_boot = bootloader_image if bootloader_image else image_path
        split_part = partition_image if partition_image else image_path
        split_app = app_image if app_image else image_path
        command.extend(
            [
                "-device",
                f"loader,file={split_boot},addr={format_args['boot_addr']}",
                "-device",
                f"loader,file={split_part},addr={format_args['partition_addr']}",
                "-device",
                f"loader,file={split_app},addr={format_args['app_addr']}",
            ]
        )

    if extra_args.strip():
        command.extend(shlex.split(extra_args.strip()))

    return command


def run_firmware_image_runtime(
    backend: str,
    board: str,
    image_path: Path,
    extra_args: str = "",
    flash_layout: str = "single-image",
    bootloader_image: Optional[Path] = None,
    partition_image: Optional[Path] = None,
    app_image: Optional[Path] = None,
    auto_install_missing: bool = False,
):
    if not image_path.exists() or not image_path.is_file():
        raise FileNotFoundError(f"Firmware image not found: {image_path}")

    command = _build_image_backend_command(
        backend=backend,
        board=board,
        image_path=image_path,
        extra_args=extra_args,
        flash_layout=flash_layout,
        bootloader_image=bootloader_image,
        partition_image=partition_image,
        app_image=app_image,
    )
    binary = _backend_binary_for(backend)
    if shutil.which(binary) is None and auto_install_missing:
        install_runtime_dependencies(
            install_qemu=(backend == "qemu-esp32"),
            install_renode=(backend == "renode"),
            log=print,
        )
    if shutil.which(binary) is None:
        raise FileNotFoundError(
            f"Emulator backend binary not found on PATH: {binary}. Install it or use auto-install, then retry."
        )

    print(f"[IMAGE] Backend: {backend}")
    print(f"[IMAGE] Board profile: {board}")
    print(f"[IMAGE] Flash layout: {flash_layout}")
    print(f"[IMAGE] Image: {image_path}")
    print(f"[IMAGE] Command: {' '.join(command)}")

    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    if process.stdout:
        for line in process.stdout:
            print(line, end="")
    raise SystemExit(process.wait())


def _dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


class _SimMemoryManager:
    def __init__(self, total_bytes: int):
        self.total_bytes = max(32 * 1024, int(total_bytes))
        self.used_bytes = 0

    def alloc(self, size: int):
        size = max(0, int(size))
        if self.used_bytes + size > self.total_bytes:
            raise MemoryError(f"Simulated RAM exhausted: requested={size}, free={self.mem_free()}")
        self.used_bytes += size

    def free(self, size: int):
        size = max(0, int(size))
        self.used_bytes = max(0, self.used_bytes - size)

    def mem_free(self) -> int:
        return max(0, self.total_bytes - self.used_bytes)

    def mem_alloc(self) -> int:
        return self.used_bytes


def _create_urequests_module(network_enabled_getter: Callable[[], bool], request_logger: Callable[[dict], None]) -> ModuleType:
    module = ModuleType("urequests")

    class _Response:
        def __init__(self, status_code: int, content: bytes, headers: Optional[dict] = None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}
            self._closed = False

        @property
        def text(self) -> str:
            return self.content.decode("utf-8", errors="replace")

        def json(self):
            return json.loads(self.text)

        def close(self):
            self._closed = True

    def _request(method: str, url: str, **kwargs):
        if not network_enabled_getter():
            request_logger({"time": int(time.time()), "method": method.upper(), "url": url, "error": "network-disabled"})
            raise OSError("Network disabled by emulator runtime")

        timeout = kwargs.pop("timeout", 20)
        headers = kwargs.pop("headers", None)
        data = kwargs.pop("data", None)
        payload_json = kwargs.pop("json", None)

        try:
            import requests  # type: ignore

            response = requests.request(
                method=method,
                url=url,
                timeout=timeout,
                headers=headers,
                data=data,
                json=payload_json,
            )
            request_logger(
                {"time": int(time.time()), "method": method.upper(), "url": url, "status": int(response.status_code)}
            )
            return _Response(response.status_code, response.content, dict(response.headers))
        except ModuleNotFoundError:
            import urllib.error
            import urllib.request

            request_headers = dict(headers or {})
            request_body = data
            if payload_json is not None:
                request_body = json.dumps(payload_json).encode("utf-8")
                request_headers["Content-Type"] = "application/json"
            if isinstance(request_body, str):
                request_body = request_body.encode("utf-8")

            req = urllib.request.Request(url=url, data=request_body, method=method.upper(), headers=request_headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as raw:
                    request_logger(
                        {"time": int(time.time()), "method": method.upper(), "url": url, "status": int(raw.getcode())}
                    )
                    return _Response(raw.getcode(), raw.read(), dict(raw.headers.items()))
            except urllib.error.HTTPError as exc:
                request_logger(
                    {
                        "time": int(time.time()),
                        "method": method.upper(),
                        "url": url,
                        "status": int(exc.code),
                        "error": "http",
                    }
                )
                return _Response(exc.code, exc.read(), dict(exc.headers.items()) if exc.headers else {})
            except Exception as exc:
                request_logger(
                    {
                        "time": int(time.time()),
                        "method": method.upper(),
                        "url": url,
                        "error": type(exc).__name__,
                    }
                )
                raise
        except Exception as exc:
            request_logger(
                {
                    "time": int(time.time()),
                    "method": method.upper(),
                    "url": url,
                    "error": type(exc).__name__,
                }
            )
            raise

    module.get = lambda url, **kwargs: _request("GET", url, **kwargs)
    module.post = lambda url, **kwargs: _request("POST", url, **kwargs)
    module.put = lambda url, **kwargs: _request("PUT", url, **kwargs)
    module.delete = lambda url, **kwargs: _request("DELETE", url, **kwargs)
    module.request = _request
    return module


def _create_usocket_module(network_enabled_getter: Callable[[], bool]) -> ModuleType:
    module = ModuleType("usocket")
    module.AF_INET = socket.AF_INET
    module.SOCK_STREAM = socket.SOCK_STREAM
    module.SOCK_DGRAM = socket.SOCK_DGRAM

    class _SocketWrapper:
        def __init__(self, *args, **kwargs):
            if not network_enabled_getter():
                raise OSError("Network disabled by emulator runtime")
            self._sock = socket.socket(*args, **kwargs)

        def connect(self, address):
            return self._sock.connect(address)

        def send(self, data):
            return self._sock.send(data)

        def sendall(self, data):
            return self._sock.sendall(data)

        def recv(self, size):
            return self._sock.recv(size)

        def close(self):
            return self._sock.close()

        def settimeout(self, value):
            return self._sock.settimeout(value)

        def bind(self, address):
            return self._sock.bind(address)

        def listen(self, backlog=1):
            return self._sock.listen(backlog)

        def accept(self):
            conn, addr = self._sock.accept()
            wrapper = _SocketWrapper.__new__(_SocketWrapper)
            wrapper._sock = conn
            return wrapper, addr

    module.socket = _SocketWrapper
    module.getaddrinfo = socket.getaddrinfo
    return module


def _install_esp32_shims(config: Dict[str, Any], storage_root: Path):
    mac_address = config.get("mac") or _format_mac(config.get("device_type", "ESP32"))
    ip_address = config.get("ip", "192.168.1.200")
    gateway = config.get("gateway", "192.168.1.1")
    dns = config.get("dns", "8.8.8.8")
    network_enabled = bool(config.get("network_enabled", True))
    flash_kb = int(config.get("flash_kb", 4096))
    ram_kb = int(config.get("ram_kb", 512))
    adc_default = int(config.get("adc_default", 2048))

    mem_manager = _SimMemoryManager(total_bytes=ram_kb * 1024)
    pin_states = {}
    pin_modes = {}
    pin_adc = {}
    pwm_states = {}
    timer_threads = {}
    request_events = deque(maxlen=48)
    network_state = {"enabled": network_enabled}
    control_state = {"last_seq": -1}
    state_lock = threading.Lock()
    started_at = time.time()

    telemetry_path = storage_root / "emulator_state.json"
    control_path = storage_root / "emulator_control.json"
    internal_files = {telemetry_path.resolve(), control_path.resolve()}

    def _network_enabled() -> bool:
        return bool(network_state["enabled"])

    def _log_request(payload: dict):
        with state_lock:
            request_events.append(payload)

    def _storage_usage() -> int:
        if not storage_root.exists():
            return 0
        total = 0
        for item in storage_root.rglob("*"):
            if not item.is_file():
                continue
            if item.resolve() in internal_files:
                continue
            total += item.stat().st_size
        return total

    def _enforce_flash_quota(_path_obj: Path, added_bytes: int):
        if flash_kb <= 0:
            return
        current_total = _storage_usage()
        projected = current_total + max(0, int(added_bytes))
        if projected > flash_kb * 1024:
            raise OSError("No space left on simulated flash")

    class _RTC:
        def __init__(self):
            now = time.gmtime()
            self._dt = (now.tm_year, now.tm_mon, now.tm_mday, now.tm_wday, now.tm_hour, now.tm_min, now.tm_sec, 0)

        def datetime(self, value=None):
            if value is None:
                return self._dt
            self._dt = tuple(value)
            return self._dt

    class _Pin:
        IN = 0
        OUT = 1
        OPEN_DRAIN = 2
        PULL_UP = 3
        PULL_DOWN = 4
        IRQ_RISING = 0x01
        IRQ_FALLING = 0x02

        def __init__(self, pin_id, mode=IN, value=0):
            self.pin_id = pin_id
            self.mode = mode
            with state_lock:
                pin_modes[pin_id] = mode
                if pin_id not in pin_states:
                    pin_states[pin_id] = 1 if value else 0

        def value(self, v=None):
            with state_lock:
                if v is None:
                    return pin_states.get(self.pin_id, 0)
                pin_states[self.pin_id] = 1 if v else 0
            return None

        def on(self):
            with state_lock:
                pin_states[self.pin_id] = 1

        def off(self):
            with state_lock:
                pin_states[self.pin_id] = 0

        def irq(self, handler=None, trigger=0):
            self._irq_handler = handler
            self._irq_trigger = trigger
            return self

        def deinit(self):
            return None

    class _ADC:
        ATTN_11DB = 0

        def __init__(self, pin):
            self.pin_id = pin.pin_id if hasattr(pin, "pin_id") else int(pin)
            with state_lock:
                if self.pin_id not in pin_adc:
                    pin_adc[self.pin_id] = adc_default

        def read(self):
            with state_lock:
                value = int(pin_adc.get(self.pin_id, adc_default))
            return max(0, min(4095, value))

        def read_u16(self):
            return int((self.read() / 4095.0) * 65535)

        def atten(self, _value):
            return None

        def width(self, _value):
            return None

    class _PWM:
        def __init__(self, pin, freq=1000, duty=0):
            self.pin_id = pin.pin_id if hasattr(pin, "pin_id") else int(pin)
            with state_lock:
                pwm_states[self.pin_id] = {"freq": int(freq), "duty": int(duty), "duty_u16": 0}

        def freq(self, value=None):
            with state_lock:
                if value is None:
                    return pwm_states[self.pin_id]["freq"]
                pwm_states[self.pin_id]["freq"] = int(value)

        def duty(self, value=None):
            with state_lock:
                if value is None:
                    return pwm_states[self.pin_id]["duty"]
                pwm_states[self.pin_id]["duty"] = int(value)

        def duty_u16(self, value=None):
            with state_lock:
                if value is None:
                    return pwm_states[self.pin_id]["duty_u16"]
                pwm_states[self.pin_id]["duty_u16"] = int(value)

        def deinit(self):
            with state_lock:
                pwm_states.pop(self.pin_id, None)

    class _Timer:
        ONE_SHOT = 0
        PERIODIC = 1

        def __init__(self, timer_id=-1):
            self.timer_id = timer_id

        def init(self, *, period, mode=PERIODIC, callback=None):
            self.deinit()
            if callback is None:
                return

            stop_event = threading.Event()

            def _runner():
                delay = max(0.001, float(period) / 1000.0)
                if mode == self.ONE_SHOT:
                    if not stop_event.wait(delay):
                        callback(self)
                    return
                while not stop_event.wait(delay):
                    callback(self)

            th = threading.Thread(target=_runner, daemon=True)
            with state_lock:
                timer_threads[self.timer_id] = (stop_event, th)
            th.start()

        def deinit(self):
            with state_lock:
                state = timer_threads.pop(self.timer_id, None)
            if state:
                stop_event, _th = state
                stop_event.set()

    class _WLAN:
        STA_IF = 0

        def __init__(self, _interface):
            self._active = False
            self._connected = False
            self._ssid = None

        def active(self, value=None):
            if value is None:
                return self._active
            self._active = bool(value)
            return self._active

        def isconnected(self):
            return self._connected

        def connect(self, ssid, _password):
            self._ssid = ssid
            if not _network_enabled():
                self._connected = False
                raise OSError("Network disabled by emulator runtime")
            self._connected = bool(ssid)

        def disconnect(self):
            self._connected = False

        def scan(self):
            return [(b"EmulatedWiFi", b"\x00\x00\x00\x00\x00\x00", 1, -45, 3, False)]

        def status(self):
            return 3 if self._connected else 0

        def ifconfig(self):
            return (ip_address, "255.255.255.0", gateway, dns)

        def config(self, key=None):
            if key == "mac":
                return bytes(int(part, 16) for part in mac_address.split(":"))
            if key == "essid":
                return self._ssid
            return None

    machine_module = ModuleType("machine")
    machine_module.Pin = _Pin
    machine_module.ADC = _ADC
    machine_module.PWM = _PWM
    machine_module.Timer = _Timer
    machine_module.STA_IF = 0
    machine_module.RTC = _RTC
    machine_module.unique_id = lambda: bytes(int(part, 16) for part in mac_address.split(":"))
    machine_module.freq = lambda value=None: (240_000_000 if value is None else int(value))
    machine_module.sim_alloc = mem_manager.alloc
    machine_module.sim_free = mem_manager.free
    machine_module.mem_free = mem_manager.mem_free
    machine_module.mem_alloc = mem_manager.mem_alloc
    machine_module.reset = lambda: (_ for _ in ()).throw(SystemExit(0))

    network_module = ModuleType("network")
    network_module.STA_IF = 0
    network_module.WLAN = _WLAN
    network_module.getaddrinfo = socket.getaddrinfo

    esp_module = ModuleType("esp")
    esp_module.osdebug = lambda *_args, **_kwargs: None

    esp32_module = ModuleType("esp32")
    esp32_module.raw_temperature = lambda: 36.5
    esp32_module.hall_sensor = lambda: 0

    gc.mem_free = mem_manager.mem_free
    gc.mem_alloc = mem_manager.mem_alloc

    sys.modules["machine"] = machine_module
    sys.modules["network"] = network_module
    sys.modules["esp"] = esp_module
    sys.modules["esp32"] = esp32_module
    sys.modules["urequests"] = _create_urequests_module(
        network_enabled_getter=_network_enabled,
        request_logger=_log_request,
    )
    sys.modules["usocket"] = _create_usocket_module(network_enabled_getter=_network_enabled)

    storage_root.mkdir(parents=True, exist_ok=True)

    original_open = builtins.open
    original_remove = os.remove

    def _write_json_atomic(path_obj: Path, payload: dict):
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path_obj.with_suffix(path_obj.suffix + ".tmp")
        with original_open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(temp_path, path_obj)

    def _load_json(path_obj: Path) -> Optional[dict]:
        if not path_obj.exists():
            return None
        try:
            with original_open(path_obj, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except Exception:
            return None

    def _map_path(path_value):
        path_text = str(path_value)
        if path_text.startswith("/"):
            return storage_root / path_text.lstrip("/")
        return Path(path_text)

    def _open_proxy(path_value, *args, **kwargs):
        mapped = _map_path(path_value)
        mapped.parent.mkdir(parents=True, exist_ok=True)
        mode = "r"
        if args:
            mode = args[0]
        if "mode" in kwargs:
            mode = kwargs["mode"]

        previous_size = mapped.stat().st_size if mapped.exists() else 0
        handle = original_open(mapped, *args, **kwargs)

        writes = any(flag in mode for flag in ("w", "a", "x", "+"))
        if not writes:
            return handle

        class _FlashAwareFile:
            def __init__(self, file_handle):
                self._file = file_handle

            def __getattr__(self, name):
                return getattr(self._file, name)

            def write(self, payload):
                payload_len = len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)
                _enforce_flash_quota(mapped, max(0, payload_len))
                return self._file.write(payload)

            def writelines(self, lines):
                total_bytes = 0
                for line in lines:
                    total_bytes += len(line.encode("utf-8")) if isinstance(line, str) else len(line)
                _enforce_flash_quota(mapped, max(0, total_bytes))
                return self._file.writelines(lines)

            def truncate(self, size=None):
                size = self._file.tell() if size is None else int(size)
                growth = max(0, size - previous_size)
                _enforce_flash_quota(mapped, growth)
                return self._file.truncate(size)

            def __enter__(self):
                self._file.__enter__()
                return self

            def __exit__(self, exc_type, exc_val, exc_tb):
                return self._file.__exit__(exc_type, exc_val, exc_tb)

        return _FlashAwareFile(handle)

    def _remove_proxy(path_value, *args, **kwargs):
        mapped = _map_path(path_value)
        return original_remove(mapped, *args, **kwargs)

    def _apply_controls():
        payload = _load_json(control_path)
        if not payload:
            return
        seq = _safe_int(payload.get("seq", -1), -1)
        if seq <= control_state["last_seq"]:
            return

        with state_lock:
            for pin_id, value in payload.get("set_pins", {}).items():
                pin_states[_safe_int(pin_id, 0)] = 1 if value else 0
            for pin_id, value in payload.get("set_adc", {}).items():
                pin_adc[_safe_int(pin_id, 0)] = max(0, min(4095, _safe_int(value, adc_default)))
            if "network_enabled" in payload:
                network_state["enabled"] = bool(payload["network_enabled"])
            control_state["last_seq"] = seq

    def _publish_state():
        with state_lock:
            payload = {
                "time": int(time.time()),
                "uptime_s": round(time.time() - started_at, 3),
                "network_enabled": _network_enabled(),
                "ram_total": mem_manager.total_bytes,
                "ram_alloc": mem_manager.mem_alloc(),
                "ram_free": mem_manager.mem_free(),
                "flash_total": flash_kb * 1024,
                "flash_used": _storage_usage(),
                "pins": {str(pin): int(value) for pin, value in pin_states.items()},
                "pin_modes": {str(pin): int(mode) for pin, mode in pin_modes.items()},
                "adc": {str(pin): int(value) for pin, value in pin_adc.items()},
                "pwm": {str(pin): dict(state) for pin, state in pwm_states.items()},
                "requests": list(request_events),
            }
        _write_json_atomic(telemetry_path, payload)

    def _state_loop():
        while True:
            _apply_controls()
            _publish_state()
            time.sleep(0.25)

    threading.Thread(target=_state_loop, daemon=True).start()

    builtins.open = _open_proxy
    os.remove = _remove_proxy


def run_firmware_runtime(firmware_dir: Path, entry_file: str, runtime_config: Dict[str, Any]):
    firmware_dir = firmware_dir.resolve()
    storage_root = firmware_dir / ".esp32fs"
    os.environ["ESP32_EMULATOR"] = "1"
    os.environ["ESP32_EMULATOR_STORAGE"] = str(storage_root)

    _install_esp32_shims(runtime_config, storage_root)

    target = firmware_dir / entry_file
    if not target.exists():
        raise FileNotFoundError(f"Entry file not found: {target}")

    sys.path.insert(0, str(firmware_dir))
    os.chdir(firmware_dir)

    print(f"[EMULATOR] Firmware directory: {firmware_dir}")
    print(f"[EMULATOR] Entry file: {target.name}")
    print("[EMULATOR] Runtime initialized (MicroPython-compatible shims active)")
    runpy.run_path(str(target), run_name="__main__")


class EmulatorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("ESP32 Desktop Emulator")
        self.root.geometry("1100x760")

        self.process: Optional[subprocess.Popen] = None
        self.log_thread: Optional[threading.Thread] = None
        self.state_poll_job: Optional[str] = None
        self.state_file: Optional[Path] = None
        self.control_file: Optional[Path] = None
        self.control_seq = 0

        self.firmware_dir_var = tk.StringVar()
        self.entry_file_var = tk.StringVar(value="main.py")
        self.execution_mode_var = tk.StringVar(value="python-shim")
        self.image_file_var = tk.StringVar()
        self.backend_var = tk.StringVar(value="qemu-esp32")
        self.board_profile_var = tk.StringVar(value="esp32")
        self.flash_layout_var = tk.StringVar(value="single-image")
        self.idf_build_dir_var = tk.StringVar()
        self.bootloader_image_var = tk.StringVar()
        self.partition_image_var = tk.StringVar()
        self.app_image_var = tk.StringVar()
        self.backend_extra_args_var = tk.StringVar()
        self.auto_install_deps_var = tk.BooleanVar(value=True)
        self.server_var = tk.StringVar(value="https://d31337m3.com")
        self.device_type_var = tk.StringVar(value="ESP32-S3")
        self.ssid_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.network_enabled_var = tk.BooleanVar(value=True)
        self.ram_kb_var = tk.StringVar(value="512")
        self.flash_kb_var = tk.StringVar(value="4096")
        self.adc_default_var = tk.StringVar(value="2048")

        self.pin_control_var = tk.StringVar(value="5")
        self.pin_value_var = tk.StringVar(value="1")
        self.adc_pin_var = tk.StringVar(value="34")
        self.adc_value_var = tk.StringVar(value="2048")

        self.runtime_summary_var = tk.StringVar(value="No telemetry yet")

        self._build_ui()

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)

        source_box = ttk.LabelFrame(outer, text="Firmware Source", padding=10)
        source_box.pack(fill="x")

        mode_row = ttk.Frame(source_box)
        mode_row.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Radiobutton(
            mode_row,
            text="Python Shim (folder)",
            variable=self.execution_mode_var,
            value="python-shim",
        ).pack(side="left")
        ttk.Radiobutton(
            mode_row,
            text="Firmware Image (backend)",
            variable=self.execution_mode_var,
            value="firmware-image",
        ).pack(side="left", padx=(12, 0))

        ttk.Label(source_box, text="Firmware directory").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(source_box, textvariable=self.firmware_dir_var).grid(row=2, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=self._pick_firmware_dir).grid(row=2, column=1, sticky="ew")
        ttk.Label(source_box, text="Entry script").grid(row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.entry_file_var).grid(row=4, column=0, sticky="ew", padx=(0, 8))

        ttk.Label(source_box, text="Firmware image file (.bin/.elf)").grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.image_file_var).grid(row=6, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=self._pick_image_file).grid(row=6, column=1, sticky="ew")

        ttk.Label(source_box, text="Backend").grid(row=7, column=0, sticky="w", pady=(8, 0))
        ttk.Combobox(
            source_box,
            textvariable=self.backend_var,
            values=tuple(IMAGE_BACKEND_TEMPLATES.keys()),
            state="readonly",
        ).grid(row=8, column=0, sticky="ew", padx=(0, 8))

        ttk.Label(source_box, text="Board profile").grid(row=7, column=1, sticky="w", pady=(8, 0))
        ttk.Combobox(
            source_box,
            textvariable=self.board_profile_var,
            values=tuple(BOARD_PROFILES.keys()),
            state="readonly",
        ).grid(row=8, column=1, sticky="ew")

        ttk.Label(source_box, text="Backend extra args").grid(row=9, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.backend_extra_args_var).grid(row=10, column=0, columnspan=2, sticky="ew")

        ttk.Label(source_box, text="Flash layout preset").grid(row=11, column=0, sticky="w", pady=(8, 0))
        ttk.Combobox(
            source_box,
            textvariable=self.flash_layout_var,
            values=tuple(FLASH_LAYOUT_PRESETS.keys()),
            state="readonly",
        ).grid(row=12, column=0, sticky="ew", padx=(0, 8))

        ttk.Checkbutton(source_box, text="Auto-install missing backend deps", variable=self.auto_install_deps_var).grid(
            row=12, column=1, sticky="w"
        )

        ttk.Label(source_box, text="Bootloader image (optional)").grid(row=13, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.bootloader_image_var).grid(row=14, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=lambda: self._pick_image_target(self.bootloader_image_var)).grid(
            row=14, column=1, sticky="ew"
        )

        ttk.Label(source_box, text="Partition image (optional)").grid(row=15, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.partition_image_var).grid(row=16, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=lambda: self._pick_image_target(self.partition_image_var)).grid(
            row=16, column=1, sticky="ew"
        )

        ttk.Label(source_box, text="App image (optional)").grid(row=17, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.app_image_var).grid(row=18, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(source_box, text="Browse", command=lambda: self._pick_image_target(self.app_image_var)).grid(
            row=18, column=1, sticky="ew"
        )

        ttk.Label(source_box, text="ESP-IDF build folder (optional)").grid(row=19, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(source_box, textvariable=self.idf_build_dir_var).grid(row=20, column=0, sticky="ew", padx=(0, 8))
        build_btn_row = ttk.Frame(source_box)
        build_btn_row.grid(row=20, column=1, sticky="ew")
        ttk.Button(build_btn_row, text="Browse", command=self._pick_idf_build_dir).pack(side="left")
        ttk.Button(build_btn_row, text="Auto-detect", command=self._autodetect_idf_artifacts).pack(side="left", padx=(6, 0))

        source_box.columnconfigure(0, weight=1)

        config_box = ttk.LabelFrame(outer, text="Runtime Configuration", padding=10)
        config_box.pack(fill="x", pady=(12, 0))

        ttk.Label(config_box, text="Server URL").grid(row=0, column=0, sticky="w")
        ttk.Entry(config_box, textvariable=self.server_var).grid(row=1, column=0, sticky="ew", padx=(0, 8))

        ttk.Label(config_box, text="Device Type").grid(row=0, column=1, sticky="w")
        ttk.Entry(config_box, textvariable=self.device_type_var).grid(row=1, column=1, sticky="ew")

        ttk.Label(config_box, text="WiFi SSID").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(config_box, textvariable=self.ssid_var).grid(row=3, column=0, sticky="ew", padx=(0, 8))

        ttk.Label(config_box, text="WiFi Password").grid(row=2, column=1, sticky="w", pady=(8, 0))
        ttk.Entry(config_box, textvariable=self.password_var, show="*").grid(row=3, column=1, sticky="ew")

        ttk.Checkbutton(config_box, text="Enable host networking", variable=self.network_enabled_var).grid(
            row=4, column=0, sticky="w", pady=(8, 0)
        )

        ttk.Label(config_box, text="RAM (KB)").grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(config_box, textvariable=self.ram_kb_var).grid(row=6, column=0, sticky="ew", padx=(0, 8))

        ttk.Label(config_box, text="Flash (KB)").grid(row=5, column=1, sticky="w", pady=(8, 0))
        ttk.Entry(config_box, textvariable=self.flash_kb_var).grid(row=6, column=1, sticky="ew")

        ttk.Label(config_box, text="Default ADC (0-4095)").grid(row=7, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(config_box, textvariable=self.adc_default_var).grid(row=8, column=0, sticky="ew", padx=(0, 8))

        config_box.columnconfigure(0, weight=1)
        config_box.columnconfigure(1, weight=1)

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(12, 0))

        self.run_btn = ttk.Button(controls, text="Run Firmware", command=self.start_firmware)
        self.stop_btn = ttk.Button(controls, text="Stop", command=self.stop_firmware, state="disabled")
        self.install_btn = ttk.Button(controls, text="Install Deps", command=self.install_dependencies)
        self.run_btn.pack(side="left")
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.install_btn.pack(side="left", padx=(8, 0))

        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(controls, textvariable=self.status_var).pack(side="right")

        panel = ttk.PanedWindow(outer, orient="horizontal")
        panel.pack(fill="both", expand=True, pady=(12, 0))

        left = ttk.LabelFrame(panel, text="Runtime Logs", padding=10)
        right = ttk.LabelFrame(panel, text="Peripheral Monitor", padding=10)
        panel.add(left, weight=3)
        panel.add(right, weight=2)

        self.log_widget = tk.Text(left, wrap="word", height=20)
        self.log_widget.pack(fill="both", expand=True)
        self.log_widget.configure(state="disabled")

        ttk.Label(right, textvariable=self.runtime_summary_var).pack(anchor="w")

        pin_tree_wrap = ttk.Frame(right)
        pin_tree_wrap.pack(fill="both", expand=True, pady=(8, 0))
        self.pin_tree = ttk.Treeview(
            pin_tree_wrap,
            columns=("pin", "mode", "value", "adc", "pwm"),
            show="headings",
            height=10,
        )
        for heading, width in (("pin", 50), ("mode", 60), ("value", 55), ("adc", 80), ("pwm", 190)):
            self.pin_tree.heading(heading, text=heading.upper())
            self.pin_tree.column(heading, width=width, anchor="center")
        self.pin_tree.pack(fill="both", expand=True)

        control_box = ttk.LabelFrame(right, text="Live Controls", padding=8)
        control_box.pack(fill="x", pady=(10, 0))

        ttk.Label(control_box, text="Pin").grid(row=0, column=0, sticky="w")
        ttk.Entry(control_box, textvariable=self.pin_control_var, width=8).grid(row=1, column=0, sticky="w")
        ttk.Label(control_box, text="Value (0/1)").grid(row=0, column=1, sticky="w")
        ttk.Entry(control_box, textvariable=self.pin_value_var, width=8).grid(row=1, column=1, sticky="w")
        ttk.Button(control_box, text="Set Pin", command=self._set_pin_control).grid(row=1, column=2, sticky="w", padx=(8, 0))

        ttk.Label(control_box, text="ADC Pin").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(control_box, textvariable=self.adc_pin_var, width=8).grid(row=3, column=0, sticky="w")
        ttk.Label(control_box, text="ADC (0-4095)").grid(row=2, column=1, sticky="w", pady=(8, 0))
        ttk.Entry(control_box, textvariable=self.adc_value_var, width=10).grid(row=3, column=1, sticky="w")
        ttk.Button(control_box, text="Set ADC", command=self._set_adc_control).grid(row=3, column=2, sticky="w", padx=(8, 0))
        ttk.Button(control_box, text="Apply Net Toggle", command=self._set_network_control).grid(
            row=4, column=2, sticky="w", padx=(8, 0), pady=(8, 0)
        )

        request_box = ttk.LabelFrame(right, text="Recent HTTP Requests", padding=8)
        request_box.pack(fill="both", expand=True, pady=(10, 0))
        self.request_widget = tk.Text(request_box, wrap="word", height=8)
        self.request_widget.pack(fill="both", expand=True)
        self.request_widget.configure(state="disabled")

    def _pick_firmware_dir(self):
        directory = filedialog.askdirectory()
        if directory:
            self.firmware_dir_var.set(directory)

    def _pick_image_file(self):
        file_path = filedialog.askopenfilename(
            title="Select firmware image",
            filetypes=[("Firmware images", "*.bin *.elf *.img"), ("All files", "*.*")],
        )
        if file_path:
            self.image_file_var.set(file_path)

    def _pick_image_target(self, variable: tk.StringVar):
        file_path = filedialog.askopenfilename(
            title="Select firmware image",
            filetypes=[("Firmware images", "*.bin *.elf *.img"), ("All files", "*.*")],
        )
        if file_path:
            variable.set(file_path)

    def _pick_idf_build_dir(self):
        directory = filedialog.askdirectory(title="Select ESP-IDF build directory")
        if directory:
            self.idf_build_dir_var.set(directory)

    def _autodetect_idf_artifacts(self):
        build_dir_text = self.idf_build_dir_var.get().strip()
        if not build_dir_text:
            messagebox.showerror("Missing build folder", "Select an ESP-IDF build folder first.")
            return

        build_dir = Path(build_dir_text)
        if not build_dir.exists() or not build_dir.is_dir():
            messagebox.showerror("Invalid build folder", "Build folder does not exist.")
            return

        board = self.board_profile_var.get().strip() or "esp32"
        detected = detect_esp_idf_artifacts(build_dir, board)

        found_count = 0
        if detected.get("image"):
            self.image_file_var.set(str(detected["image"]))
            found_count += 1
        if detected.get("bootloader"):
            self.bootloader_image_var.set(str(detected["bootloader"]))
            found_count += 1
        if detected.get("partition"):
            self.partition_image_var.set(str(detected["partition"]))
            found_count += 1
        if detected.get("app"):
            self.app_image_var.set(str(detected["app"]))
            found_count += 1

        if detected.get("bootloader") and detected.get("partition") and detected.get("app"):
            self.flash_layout_var.set("split-idf")

        if found_count == 0:
            messagebox.showwarning("No artifacts found", "No ESP-IDF artifacts were detected in that folder.")
            return

        self._append_log(
            f"\n[DETECT] ESP-IDF artifacts detected for {board}: image={detected.get('image')} boot={detected.get('bootloader')} part={detected.get('partition')} app={detected.get('app')}\n"
        )

    def _append_log(self, line: str):
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", line)
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def install_dependencies(self):
        self._append_log("\n===== Installing dependencies =====\n")
        include_qemu = self.backend_var.get().strip() in ("", "qemu-esp32")
        include_renode = self.backend_var.get().strip() == "renode"
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--install-deps",
            "--include-qemu",
            "1" if include_qemu else "0",
            "--include-renode",
            "1" if include_renode else "0",
        ]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

        def _pipe_output():
            if process.stdout:
                for line in process.stdout:
                    self.root.after(0, self._append_log, line)
            code = process.wait()
            self.root.after(0, self._append_log, f"\n===== Dependency install finished (exit {code}) =====\n")

        threading.Thread(target=_pipe_output, daemon=True).start()

    def _emulator_storage_dir(self) -> Optional[Path]:
        firmware_dir = self.firmware_dir_var.get().strip()
        if not firmware_dir:
            return None
        return Path(firmware_dir) / ".esp32fs"

    def _write_control(self, payload: dict):
        if not self.control_file:
            storage = self._emulator_storage_dir()
            if not storage:
                return
            self.control_file = storage / "emulator_control.json"
        self.control_seq += 1
        data = dict(payload)
        data["seq"] = self.control_seq
        self.control_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.control_file.with_suffix(".tmp")
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temp, self.control_file)

    def _set_pin_control(self):
        try:
            pin_id = _safe_int(self.pin_control_var.get().strip(), -1)
            pin_value = 1 if _safe_int(self.pin_value_var.get().strip(), 0) else 0
            if pin_id < 0:
                raise ValueError
            self._write_control({"set_pins": {str(pin_id): pin_value}})
        except Exception:
            messagebox.showerror("Invalid pin", "Pin must be >=0 and value must be 0 or 1.")

    def _set_adc_control(self):
        try:
            pin_id = _safe_int(self.adc_pin_var.get().strip(), -1)
            adc_value = max(0, min(4095, _safe_int(self.adc_value_var.get().strip(), -1)))
            if pin_id < 0:
                raise ValueError
            self._write_control({"set_adc": {str(pin_id): adc_value}})
        except Exception:
            messagebox.showerror("Invalid ADC", "ADC pin must be >=0 and value between 0 and 4095.")

    def _set_network_control(self):
        self._write_control({"network_enabled": bool(self.network_enabled_var.get())})

    def _schedule_state_poll(self):
        if self.state_poll_job:
            self.root.after_cancel(self.state_poll_job)
        self.state_poll_job = self.root.after(350, self._poll_state)

    def _poll_state(self):
        if self.state_file and self.state_file.exists():
            try:
                with open(self.state_file, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                self._render_state(payload)
            except Exception:
                pass
        if self.process and self.process.poll() is None:
            self._schedule_state_poll()

    def _render_state(self, payload: dict):
        ram_alloc = _safe_int(payload.get("ram_alloc", 0), 0)
        ram_total = _safe_int(payload.get("ram_total", 0), 0)
        flash_used = _safe_int(payload.get("flash_used", 0), 0)
        flash_total = _safe_int(payload.get("flash_total", 0), 0)
        net = "ON" if payload.get("network_enabled") else "OFF"
        self.runtime_summary_var.set(
            f"NET:{net}  RAM:{ram_alloc}/{ram_total} bytes  FLASH:{flash_used}/{flash_total} bytes  UPTIME:{payload.get('uptime_s', 0)}s"
        )

        for row_id in self.pin_tree.get_children():
            self.pin_tree.delete(row_id)

        pins = payload.get("pins", {}) or {}
        modes = payload.get("pin_modes", {}) or {}
        adc = payload.get("adc", {}) or {}
        pwm = payload.get("pwm", {}) or {}

        all_ids = sorted(
            {
                _safe_int(key, -1)
                for key in list(pins.keys()) + list(modes.keys()) + list(adc.keys()) + list(pwm.keys())
                if _safe_int(key, -1) >= 0
            }
        )
        for pin_id in all_ids:
            key = str(pin_id)
            pwm_state = pwm.get(key, {})
            pwm_text = ""
            if pwm_state:
                pwm_text = f"f={pwm_state.get('freq', '')} d={pwm_state.get('duty', '')}"
            self.pin_tree.insert(
                "",
                "end",
                values=(
                    pin_id,
                    modes.get(key, ""),
                    pins.get(key, ""),
                    adc.get(key, ""),
                    pwm_text,
                ),
            )

        requests = payload.get("requests", []) or []
        lines = []
        for event in requests[-12:]:
            ts = event.get("time", "")
            method = event.get("method", "")
            url = event.get("url", "")
            status = event.get("status", "")
            error = event.get("error", "")
            suffix = f"status={status}" if status != "" else f"error={error}"
            lines.append(f"{ts} {method} {url} {suffix}")

        self.request_widget.configure(state="normal")
        self.request_widget.delete("1.0", "end")
        self.request_widget.insert("end", "\n".join(lines))
        self.request_widget.configure(state="disabled")

    def _runtime_config(self) -> Dict[str, Any]:
        seed = f"{self.device_type_var.get()}:{self.server_var.get()}"
        ram_kb = _safe_int(self.ram_kb_var.get().strip() or "512", 512)
        flash_kb = _safe_int(self.flash_kb_var.get().strip() or "4096", 4096)
        adc_default = _safe_int(self.adc_default_var.get().strip() or "2048", 2048)
        return {
            "server": self.server_var.get().strip(),
            "device_type": self.device_type_var.get().strip() or "ESP32",
            "wifi_ssid": self.ssid_var.get(),
            "wifi_password": self.password_var.get(),
            "mac": _format_mac(seed),
            "ip": "192.168.1.200",
            "network_enabled": self.network_enabled_var.get(),
            "ram_kb": max(32, ram_kb),
            "flash_kb": max(128, flash_kb),
            "adc_default": max(0, min(4095, adc_default)),
        }

    def start_firmware(self):
        if self.process and self.process.poll() is None:
            messagebox.showinfo("Already running", "A firmware process is already running.")
            return

        mode = self.execution_mode_var.get().strip() or "python-shim"

        command = []
        env = dict(os.environ)

        if mode == "firmware-image":
            image_file = self.image_file_var.get().strip()
            if not image_file:
                messagebox.showerror("Missing image", "Select a firmware image file first.")
                return
            image_path = Path(image_file)
            if not image_path.exists() or not image_path.is_file():
                messagebox.showerror("Invalid image", "Firmware image file does not exist.")
                return

            backend = self.backend_var.get().strip() or "qemu-esp32"
            board = self.board_profile_var.get().strip() or "esp32"
            extra_args = self.backend_extra_args_var.get().strip()
            flash_layout = self.flash_layout_var.get().strip() or "single-image"
            bootloader_image = self.bootloader_image_var.get().strip()
            partition_image = self.partition_image_var.get().strip()
            app_image = self.app_image_var.get().strip()

            self.state_file = None
            self.control_file = None
            self.control_seq = 0
            self.runtime_summary_var.set("Firmware image mode (external backend): telemetry depends on backend output")

            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--run-image",
                "--image",
                str(image_path),
                "--backend",
                backend,
                "--board",
                board,
                "--flash-layout",
                flash_layout,
                "--backend-args",
                extra_args,
                "--bootloader-image",
                bootloader_image,
                "--partition-image",
                partition_image,
                "--app-image",
                app_image,
                "--install-missing",
                "1" if self.auto_install_deps_var.get() else "0",
            ]
        else:
            firmware_dir = self.firmware_dir_var.get().strip()
            if not firmware_dir:
                messagebox.showerror("Missing firmware", "Select a firmware directory first.")
                return

            firmware_path = Path(firmware_dir)
            if not firmware_path.exists() or not firmware_path.is_dir():
                messagebox.showerror("Invalid path", "Firmware directory does not exist.")
                return

            entry = self.entry_file_var.get().strip() or "main.py"
            if not (firmware_path / entry).exists():
                messagebox.showerror("Missing entry script", f"Entry file not found: {entry}")
                return

            runtime_payload = json.dumps(self._runtime_config())

            storage_dir = firmware_path / ".esp32fs"
            self.state_file = storage_dir / "emulator_state.json"
            self.control_file = storage_dir / "emulator_control.json"
            self.control_seq = 0

            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--run-firmware",
                "--firmware-dir",
                str(firmware_path),
                "--entry",
                entry,
                "--runtime",
                runtime_payload,
            ]

        self._append_log("\n===== Starting firmware =====\n")
        env["ESP32_EMULATOR_SERVER"] = self.server_var.get().strip()
        env["ESP32_EMULATOR_WIFI_SSID"] = self.ssid_var.get()
        env["ESP32_EMULATOR_WIFI_PASSWORD"] = self.password_var.get()

        self.process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )

        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("Running")

        self.log_thread = threading.Thread(target=self._stream_logs, daemon=True)
        self.log_thread.start()
        if self.state_file is not None:
            self._schedule_state_poll()

    def _stream_logs(self):
        if not self.process or not self.process.stdout:
            return
        for line in self.process.stdout:
            self.root.after(0, self._append_log, line)

        exit_code = self.process.wait()
        self.root.after(0, self._on_process_exit, exit_code)

    def _on_process_exit(self, exit_code: int):
        self.status_var.set(f"Stopped (exit {exit_code})")
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self._append_log(f"\n===== Firmware stopped (exit {exit_code}) =====\n")
        if self.state_poll_job:
            self.root.after_cancel(self.state_poll_job)
            self.state_poll_job = None

    def stop_firmware(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.status_var.set("Stopping...")


def parse_args():
    parser = argparse.ArgumentParser(description="ESP32 Desktop Emulator")
    parser.add_argument("--run-firmware", action="store_true")
    parser.add_argument("--run-image", action="store_true")
    parser.add_argument("--install-deps", action="store_true")
    parser.add_argument("--firmware-dir")
    parser.add_argument("--entry")
    parser.add_argument("--runtime")
    parser.add_argument("--image")
    parser.add_argument("--backend", default="qemu-esp32")
    parser.add_argument("--board", default="esp32")
    parser.add_argument("--flash-layout", default="single-image")
    parser.add_argument("--bootloader-image", default="")
    parser.add_argument("--partition-image", default="")
    parser.add_argument("--app-image", default="")
    parser.add_argument("--install-missing", default="0")
    parser.add_argument("--include-qemu", default="1")
    parser.add_argument("--include-renode", default="0")
    parser.add_argument("--backend-args", default="")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.install_deps:
        ok = install_runtime_dependencies(
            install_qemu=bool(_safe_int(args.include_qemu, 1)),
            install_renode=bool(_safe_int(args.include_renode, 0)),
            log=print,
        )
        raise SystemExit(0 if ok else 1)

    if args.run_firmware:
        if not args.firmware_dir or not args.entry:
            raise ValueError("--firmware-dir and --entry are required with --run-firmware")
        runtime = json.loads(args.runtime or "{}")
        run_firmware_runtime(Path(args.firmware_dir), args.entry, runtime)
        return

    if args.run_image:
        if not args.image:
            raise ValueError("--image is required with --run-image")
        run_firmware_image_runtime(
            backend=args.backend,
            board=args.board,
            image_path=Path(args.image),
            extra_args=args.backend_args,
            flash_layout=args.flash_layout,
            bootloader_image=(Path(args.bootloader_image) if args.bootloader_image else None),
            partition_image=(Path(args.partition_image) if args.partition_image else None),
            app_image=(Path(args.app_image) if args.app_image else None),
            auto_install_missing=bool(_safe_int(args.install_missing, 0)),
        )
        return

    root = tk.Tk()
    app = EmulatorApp(root)

    default_boot2 = Path(__file__).resolve().parents[1] / "boot2"
    if default_boot2.exists():
        app.firmware_dir_var.set(str(default_boot2))

    root.mainloop()


if __name__ == "__main__":
    main()
