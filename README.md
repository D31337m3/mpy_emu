# ESP32 Desktop Emulator

Desktop Python app for loading firmware directories and running them in an ESP32-like runtime on your computer.

## What it provides

- Firmware folder loader (for example, `boot2/`)
- Entry script selection (default: `main.py`)
- ESP32-compatible shims for `machine`, `network`, `urequests`, `usocket`, `esp`, and `esp32`
- Peripheral shim coverage: `Pin`, `ADC`, `PWM`, `Timer`, `RTC`, `unique_id`
- Runtime storage sandbox mapping `/...` paths into `firmware/.esp32fs/`
- Simulated flash quota enforcement (configurable KB)
- Simulated RAM counters via `gc.mem_free()` / `gc.mem_alloc()` and `machine.sim_alloc()` / `machine.sim_free()`
- Live stdout log view with start/stop controls
- Live peripheral monitor (pins, modes, ADC values, PWM state, memory/flash usage)
- Interactive runtime controls for setting GPIO values and ADC inputs while firmware runs
- Recent HTTP request monitor (method/url/status/error) for server workflow debugging
- Firmware image mode for launching real MicroPython firmware binaries with external emulation backends

## Why this helps

It lets you test workflow logic and server communications from firmware code without flashing hardware every iteration.

## Run

From workspace root:

```powershell
python esp32_desktop_emulator/app.py
```

MicroPython build manager app:

```powershell
python esp32_desktop_emulator/micropython_builder.py
```

Then:

1. Pick firmware directory (or use pre-filled `boot2`)
2. Set entry script (`main.py` for `boot2`)
3. Configure server URL / device type / WiFi values
4. Optionally tune networking, RAM, flash, and default ADC value
5. Click **Run Firmware**
6. Use the **Peripheral Monitor** pane to inspect pin state and inject pin/ADC changes

## Hardware-accurate image mode

Use this when you want to run actual firmware images (`.bin` / `.elf`) instead of Python source folders.

In the app:

1. Select **Firmware Image (backend)** in Firmware Source
2. Choose image file
3. Select backend (`qemu-esp32` or `renode`)
4. Select board profile (`esp32`, `esp32s3`, `esp32c3`)
6. Select flash layout preset (`single-image` or `split-idf`)
7. Optionally set bootloader / partition / app images for `split-idf`
8. (Recommended) Set **ESP-IDF build folder** and click **Auto-detect** to prefill artifacts automatically
8. Keep **Auto-install missing backend deps** enabled to bootstrap tools like QEMU automatically
9. Click **Run Firmware**

CLI equivalent:

```powershell
python esp32_desktop_emulator/app.py --run-image --image path/to/firmware.bin --backend qemu-esp32 --board esp32
```

Split layout CLI example:

```powershell
python esp32_desktop_emulator/app.py --run-image --backend qemu-esp32 --board esp32 --flash-layout split-idf --image firmware.bin --bootloader-image bootloader.bin --partition-image partition-table.bin --app-image app.bin
```

Auto-detect behavior uses common ESP-IDF outputs (including `flasher_args.json`, `bootloader/bootloader.bin`, `partition_table/partition-table.bin`, and app `.bin` files in build root).

Install dependencies (manual trigger):

```powershell
python esp32_desktop_emulator/app.py --install-deps --include-qemu 1 --include-renode 0
```

### Prerequisites

- `qemu-esp32` backend uses `qemu-system-xtensa` on PATH (typically Espressif QEMU build).
- `renode` backend uses `renode` on PATH.
- App can auto-attempt installs via `winget`, then fallback to `choco`/`scoop` when available.

### Important accuracy note

Image mode can be much closer to real board behavior, but exact fidelity still depends on backend support for your target SoC, peripherals, and machine model.

## Runtime bridge files

- Telemetry output: `firmware/.esp32fs/emulator_state.json`
- UI control input: `firmware/.esp32fs/emulator_control.json`

These files are managed automatically by the app and enable live state/control between GUI and firmware process.

## Notes

- If `requests` is installed, HTTP calls use it; otherwise a built-in urllib fallback is used.
- This is an emulator for firmware workflow testing, not a cycle-accurate ESP32 hardware simulator.
- If host networking is disabled, `urequests` / `usocket` calls raise runtime network errors by design.
- In image mode, telemetry/control panes depend on backend output and are not driven by shim state files.

## MicroPython Builder (new)

`micropython_builder.py` provides:

- MicroPython source root scanning (`ports/*` autodiscovery)
- Source sync controls: clone latest MicroPython and pull latest from selected branch
- Board listing by selected port (`ports/<port>/boards/*`)
- Variant listing per board (`variants/*` and `mpconfigvariant*.mk`)
- Option/variable listing from `mpconfigboard.mk` and variant makefiles
- Customizable build variables (`KEY=VAL ...`), target, jobs, and optional pre-clean
- Freeze folder support (auto-generates a manifest and bakes Python files/drivers into image)
- System/REPL tuning via generated macro override header (banner text, REPL mode, and custom macro list)
- Searchable macro preset catalog with one-click apply into macro overrides
- Compatible-first preset view by scanning selected board/variant config files (with optional "Only compatible" filter)
- Firmware output listing after build (`.bin/.elf/.uf2/.hex/.dfu`)
- One-click `Build + Run` into emulator image mode
- `Run Selected Output` to launch any built artifact directly in emulator
- Profile save/load (`.json`) for repeatable builds

Typical workflow:

1. Select MicroPython source root
2. Optionally use **Clone Latest** / **Pull Latest** to update source
3. Scan ports, then choose port/board/variant
4. Optionally select freeze folder and macro/banner/REPL overrides
5. Use macro preset search/apply for common feature toggles
6. Set custom vars and target if needed
7. Build firmware (or **Build + Run**)
8. Use **Run Selected Output** to launch a specific artifact
