# NV-TDP-UNLOCKER — Unified 3-Stage Zero-Flash NVIDIA Unlock Suite (Up to 150% TDP + Stage-2 OCP)

[![License: GPL-2.0-only](https://img.shields.io/badge/License-GPL--2.0--only-blue.svg)](LICENSE)

A **100% zero-flash, reversible Windows unlock suite** that pairs:
1. **Stage 1 (`nv-uefi-unlocker` `v2.3.0-rc6`):** Volatile UEFI `2x` Tensor Core + Default-ON Quadro hardware OpenGL (`physicsdolphin/nv-uefi-unlocker`).
2. **Stage 2 (`nv_tdp_unlocker.py`):** Connector-aware **100%–150% TDP Power Scalars + Lockstep Stage-2 OCP** via Windows driver registry VBIOS overlay (`Panchovix/nvidia-vbios-vix-editor` + `Panchovix/nvidia-windows-vbios-vix-loader`) — **zero SPI/EEPROM flashing**.
3. **Stage 3 (`ga102_silicon_tuner.py`):** Pure-NVAPI volatile runtime `XBARCLK` / `ClkPropTopRels` (`0.95x–1.05x`) / EDCC-safe GDDR6X `MCLK` / `90 °C` acoustic target / `<= 1.125 V` NVVDD with a **`0.5 s` thermal & OCP auto-revert watchdog**.

![500 W RTX 3080 Ti FE Confirmed vs Unlocked 3080 Ti, RTX 3090, and 480 W RTX 3090 Ti](docs/ga102-3080ti-fe-results.svg)

> **Zero Proprietary Binaries Shipped:** This repository contains **only** auditable Python scripts, PowerShell/Batch installers, automated tests, documentation, and [`upstream_releases.json`](upstream_releases.json). Official binaries (`nvbios.exe`, `vbios-loader.exe`, `nv-uefi-unlocker`, `ssdiag`) are downloaded directly from upstream GitHub Releases and **strictly SHA-256 verified** (fail-closed on mismatch).

---

## 1-Command Windows Install & Launch

Requires **Windows 10/11 (x64)** and **Python 3.9+** on `PATH`.

```powershell
# Clone and run the 1-click SHA-256-verified installer:
git clone https://github.com/hawtmale-oss/nv-tdp-unlocker.git
cd nv-tdp-unlocker
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Or double-click **`INSTALL-NV-TDP-UNLOCKER.bat`**, then launch the unified 3-stage control center via **`START-NV-UNLOCK-SUITE.bat`** (installed to `%LOCALAPPDATA%\nv-tdp-unlocker\`).

### Installer Flags

| Command | Behavior |
| --- | --- |
| `.\install.ps1` | Checks Python 3.9+ & GPU, downloads & SHA-256-verifies `nvbios.exe` + `vbios-loader.exe`, installs launchers to `%LOCALAPPDATA%\nv-tdp-unlocker\` |
| `.\install.ps1 -IncludeUefiTools` | Also downloads & SHA-256-verifies `nv-uefi-unlocker-v2.3.0-rc6.zip` & `ssdiag-x86_64-windows-0.9.13.exe` |
| `.\install.ps1 -DryRun` | Previews all install & download actions with zero disk or system changes |
| `.\install.ps1 -SelfTest -SkipDownload` | Runs PowerShell AST check, pinned SHA-256 audit, and isolated temp-dir sandbox install/uninstall test |
| `.\install.ps1 -Uninstall` | Cleanly removes the installation folder (use `UNINSTALL-NV-TDP-UNLOCKER.bat` to unload VIX first) |

---

## CLI Quickstart (`nv_tdp_unlocker.py` & `nv_unlock_suite.py`)

`--dry-run` is the **default** mode of `nv_tdp_unlocker.py`. Live writes require explicit `--apply --yes` in an Administrator shell, which exports a `reg export` backup of the active NVIDIA display class subkey (`{4d36e968-e325-11ce-bfc1-08002be10318}\000x`) and writes **`UNLOAD-VIX-OVERRIDE.bat`** *before* staging the override.

```powershell
# 1. Read-only 3-stage live dashboard (NVAPI + VIX + runtime tuner)
python nv_unlock_suite.py --dashboard

# 2. Read-only NVAPI power/OCP audit + SHA-256 verification of VIX tools
python nv_tdp_unlocker.py --inspect --verify-sha256

# 3. Dump your card's own stock VBIOS (double-read SHA-256 verified via read-only NVAPI 0xFC13EE11)
python nv_tdp_unlocker.py --dump-rom stock.rom

# 4. Preview a preset or custom 100..150% scalar (--dry-run is DEFAULT, zero writes)
python nv_tdp_unlocker.py --preset daily --rom stock.rom --dry-run
python nv_tdp_unlocker.py --preset verified-500w --rom stock.rom --dry-run
python nv_tdp_unlocker.py --tdp-pct 135 --rom stock.rom --dry-run
python nv_tdp_unlocker.py --preset extreme-150pct --allow-150pct --rom stock.rom --dry-run

# 5. Apply in Administrator PowerShell (auto-exports .reg backup + writes UNLOAD-VIX-OVERRIDE.bat):
# python nv_tdp_unlocker.py --preset verified-500w --rom stock.rom --apply --yes

# 6. Optional Stage 3 runtime silicon tuner (100% volatile, 0.5 s auto-revert watchdog)
python ga102_silicon_tuner.py --status
python ga102_silicon_tuner.py --profile daily
python ga102_silicon_tuner.py --profile max
python ga102_silicon_tuner.py --reset
```

---

## Up-to-150% Hardware Safety Matrix (Hard-Enforced in Code)

`nv_tdp_unlocker.py` auto-detects GPU architecture (`ampere-relocated-v1`, `ada-relocated-v1`, `turing-e0-end-v1`) and external power connectors directly from `nvbios inspect --json`. All caps below are enforced programmatically and verified by automated tests (`tests/test_tdp_unlocker.py`):

| GPU Power Topology | Allowed TDP Scalar | Hard TGP Ceiling | Per-Connector Power / Current Cap | Stage-2 OCP Lockstep | PCIe Slot (`66/78 W`) & MSVDD Row 18 (`121.5/135 A`) |
| --- | --- | --- | --- | --- | --- |
| **0-Connector / Laptop / Mobile / MXM / Unknown** | **HARD REFUSED** | Refused | Refused | Refused | Untouched |
| **1x 8-Pin (`1` connector)** | `100%–125%` (`> 125%` refused) | `<= 270 W` | `<= 195 W` / `<= 19.5 A` | Lockstep scaled (`<= 265 A` cap) | **Hard-Locked Stock** |
| **2x 8-Pin / FE 12-Pin (`2` connectors) — Verified Tier** | `100%–143%` (`verified-500w` = `500 W` on 350 W FE) | `<= 500 W` | `<= 220 W` / `<= 21.5 A` per 8-pin (`<= 440 W` sum) | `300/330 A` NVVDD OCP · `110/125 W` NVVDD power | **Hard-Locked Stock** |
| **2x 8-Pin / FE 12-Pin (`2` connectors) — Extreme Tier** | `144%–150%` (**requires `--allow-150pct`** + loud cooling/PSU warning) | `<= 525 W` | `<= 225 W` / `<= 22.0 A` per 8-pin (`<= 450 W` sum) | `315/345 A` NVVDD OCP · `115/132 W` NVVDD power | **Hard-Locked Stock** |
| **3x 8-Pin / 12VHPWR (`3+` connectors)** | Full `100%–150%` (`> 150%` refused) | **`<= 600 W` absolute cap** | `<= 220 W` / `<= 21.5 A` per 8-pin (or `<= 550 W` 12VHPWR) | Lockstep scaled (`<= 400 A` cap) | **Hard-Locked Stock** |

> [!IMPORTANT]
> Read **[`docs/SAFETY.md`](docs/SAFETY.md)** before applying any power override or runtime voltage unlock. Never use daisy-chained PSU pigtails on `>= 430 W`, never set `RMForceStaticBar1 = 2`, and keep `ClkPropTopRels <= 1.05x` with `MSVDD` strictly stock (`1,081.25 mV`).

---

## Verified 500 W RTX 3080 Ti FE Benchmarks (Zero Flash · `0 ms` HW Slowdown)

Measured on an **NVIDIA GeForce RTX 3080 Ti Founders Edition (`GA102`, `10de:2208`, Win11 26H2, Driver `621.47` LEGACY, Secure Boot ON)** using reproducible same-boot `cuBLAS 13` (`8192³` random high-power) and STREAM sweeps, compared against reference unlocked 3080 Ti (`T0` / `#312`), unlocked RTX 3090 (`S46`), and unlocked `480 W` RTX 3090 Ti (`#195`):

| Configuration | `8192³ BF16` (`2x`) | `8192³ FP16` (`2x`) | `8192³ TF32` (`2x`) | `8192³ FP32` | Notes |
| --- | ---: | ---: | ---: | ---: | --- |
| Locked RTX 3080 Ti FE (`#373`, `500 W`) | `68.47 TF` | `68.43 TF` | `39.31 TF` | `23.12 TF` | Factory half-rate FP32-acc Tensor clamp |
| Unlocked RTX 3080 Ti (`T0`, `350 W / 270 A`) | `115.36 TF` | `112.42 TF` | `62.29 TF` | `25.19 TF` | Stock `350 W` + `270 A` OCP ceiling |
| Unlocked RTX 3090 20G (`S46`, stock) | `116.8 TF` | `115.2 TF` | `72.8 TF` | — | Upstream reference |
| Unlocked RTX 3090 Ti (`#195`, `480 W`) | `120.4 TF` | `99.5 TF` | `64.1 TF` | — | Upstream reference |
| **500 W RTX 3080 Ti FE (`T1`: Stage-2 `330 A` OCP + `1.125 V` + `XBAR +210` + `MCLK +1,050`)** | **`136.80 TF`** (`+18.6%` vs `T0`, `+13.6%` vs 3090 Ti) | **`134.01 TF`** (`+19.2%` vs `T0`) | **`72.56 TF`** (`+16.5%` vs `T0`) | **`29.26 TF`** (`+16.2%` vs `T0`; const peak `30.37 TF`) | **`0 ms` HW slowdown · `0` crashes · `85 min` GTA 6 gaming @ `2,115–2,235 MHz` (`456.5 W`, `0` trips)** |

- **VRAM STREAM (`512 MiB`):** `816.01 / 824.93 GB/s` (stock) -> `910.44 / 921.96 GB/s` (`+1,050 MHz` daily) -> **`923.30 / 924.13 GB/s`** (`+1,200 MHz`, `+13.1%`, `0` PAM4 errors).
- **6 MiB L2 Read:** `1,982.85 GB/s` -> `2,164.47 GB/s` (`+9.2%`, `1.00x` ratio) and **`2,644.32 GB/s`** isolated (`+11.0%` at `1.05x`, `2,100 MHz` XBAR, stock `1,081.25 mV` MSVDD).
- **Quadro Hardware OpenGL (Stage 1 `v2.3.0-rc6` Default-ON):** `30.50x` CAD wireframe (`29.8 -> 908.8 fps`), `27.95x` `GL_LINE_SMOOTH`, `25.68x` `GL_LIGHT_MODEL_TWO_SIDE` on consumer GeForce drivers.

---

## Pinned Official Releases (`upstream_releases.json`)

Every downloaded tool is verified against these exact SHA-256 digests before use:

| Tool | Upstream Repository | Pinned Tag | SHA-256 |
| --- | --- | --- | --- |
| `nvbios.exe` | [`Panchovix/nvidia-vbios-vix-editor`](https://github.com/Panchovix/nvidia-vbios-vix-editor/releases/tag/v0.1.54) | `v0.1.54` | `a8ade8d9173e87ddb171493cf35db1997e4d81ed09c83ad69918296bd146d948` |
| `vbios-loader.exe` | [`Panchovix/nvidia-windows-vbios-vix-loader`](https://github.com/Panchovix/nvidia-windows-vbios-vix-loader/releases/tag/v0.5.1) | `v0.5.1` | `716e374974963ab858ad2db32d2468ea85609da81df113aa26269aaef3e27a38` |
| `nv-uefi-unlocker-v2.3.0-rc6.zip` | [`physicsdolphin/nv-uefi-unlocker`](https://github.com/physicsdolphin/nv-uefi-unlocker/releases/tag/v2.3.0-rc6) | `v2.3.0-rc6` | `d5791793de5dd36eee5cfc8e539c4330c2cea7a3aad8136addcc870b05dabb7c` |
| `ssdiag-x86_64-windows-0.9.13.exe` | [`physicsdolphin/nv-uefi-unlocker`](https://github.com/physicsdolphin/nv-uefi-unlocker/releases/tag/v2.3.0-rc6) | `v2.3.0-rc6` | `12ba7dac7bbe6ba4884cdcb309c8c839687c47ee6b59ab131cb57f1f86b4ddea` |

---

## Credits & License

- **VBIOS Offline Editor & Windows VIX Overlay Loader:** [`Panchovix/nvidia-vbios-vix-editor`](https://github.com/Panchovix/nvidia-vbios-vix-editor) and [`Panchovix/nvidia-windows-vbios-vix-loader`](https://github.com/Panchovix/nvidia-windows-vbios-vix-loader) by **Panchovix**.
- **UEFI `2x` Tensor Core & Quadro Unlocker:** [`physicsdolphin/nv-uefi-unlocker`](https://github.com/physicsdolphin/nv-uefi-unlocker) by **physicsdolphin** and contributors.
- **License:** [`GPL-2.0-only`](LICENSE).
