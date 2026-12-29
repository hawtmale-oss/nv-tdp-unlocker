# Hardware Safety Guide & Verified Failure Modes (`nv-tdp-unlocker`)

Every guardrail in `nv_tdp_unlocker.py`, `nv_unlock_suite.py`, and `ga102_silicon_tuner.py` is derived from physical hardware validation on GA102 (RTX 3080 Ti FE) and cross-SKU NVIDIA power policy architecture. Read this guide before raising power, OCP, or voltage ceilings.

---

## 1. PCIe x16 Slot & MSVDD Row 18 Hard Lock (NEVER Raised)

- **PCIe x16 Slot Power (`slot_power_rated_w = 66 W`, `slot_power_max_w = 78 W`)** and **PCIe Slot Current (`slot_current_threshold_rated_ma = 11,350 mA`, `max_ma = 12,500 mA`)** are **hard-locked untouched**.
  - Motherboard PCIe x16 12 V pins are specified for `75 W` (`66 W` continuous + brief transient). Raising slot limits risks overheating motherboard 24-pin / PCIe slot traces with zero performance benefit, because external 8-pin / 12-pin connectors carry the extra power safely.
- **MSVDD Row 18 BA OCP (`121.5 / 135 A`)** and all `msvdd_*` voltage rail fields are **hard-locked untouched**.
  - Even with `ClkPropTopRels` unlocked to `1.00x–1.05x` (`2,100 MHz` XBAR), physical `ch20` MSVDD current stays `<= 102.7 A` — comfortably below the stock `121.5 A` rated / `135 A` max threshold.
- **Programmatic Enforcement:** `nv_tdp_unlocker.py` runs `assert_manifest_safe()` both *before* invoking `nvbios.exe` and *after* parsing `nvbios edit`'s `affected_fields`. Any manifest touching `slot_*` or `*msvdd*` raises `SafetyViolationError` and aborts immediately.

---

## 2. External Power Connectors & PSU Cable Requirements

| Connector Class | Hard Cap in `nv_tdp_unlocker.py` | Physical Wiring Requirement |
| --- | --- | --- |
| **0-Connector / Laptop / Mobile / MXM** | **HARD REFUSED** (all write modes) | Motherboard/laptop VRM & EC power budgets cannot safely exceed OEM TGP. |
| **1x 8-Pin (`1` connector)** | `<= 125%` TDP · `<= 270 W` TGP · `<= 195 W` / `19.5 A` connector | Single dedicated 8-pin PCIe cable (`18 AWG` or heavier). |
| **2x 8-Pin / FE 12-Pin Dual-8-Pin (`2` connectors)** | `<= 143%` (`<= 500 W`, `<= 220 W` / `21.5 A` per leg); `144–150%` (`<= 525 W`, `<= 225 W` / `22.0 A` per leg, `<= 450 W` sum) requires **`--allow-150pct`** | **TWO separate, dedicated 8-pin cables from separate PSU ports.** NEVER use a single daisy-chained pigtail cable (`2x 8-pin` on one PSU leg melts connectors above ~300 W). Use a quality `>= 850 W` PSU for `>= 450 W`. |
| **3x 8-Pin / 12VHPWR (`3+` connectors)** | `100%–150%`, **absolute hard cap `<= 600 W` TGP**, `<= 220 W` / `21.5 A` per 8-pin | Three dedicated 8-pin cables (or native `600 W` 12VHPWR / 12V-2x6 cable fully seated flush with zero bend strain). |

---

## 3. Stage-2 OCP "Fake-Pass" Clamping & V/F Curve Re-Validation

Raising board TGP (`power_max_w`) alone on high-core-count cards (like RTX 3080 Ti / 3090) leaves dense workloads throttled by **Row 13 NVVDD BA OCP (`243 / 270 A`)**, **Row 16 NVVDD power (`93.75 / 107 W`)**, and **Rows 9–10 connector current (`16.0 / 19.2 A`)**.

- **The "Fake-Pass" Trap:** Under stock `270 A` BA OCP, an aggressive GPU core overclock (`+200+ MHz`) can appear stable only because OCP silently drops clocks by `-200` to `-300 MHz` during heavy shader/Tensor bursts.
- **Required Action:** When `nv_tdp_unlocker.py` scales Stage-2 OCP in lockstep (`300 / 330 A`), your GPU will actually hold its higher V/F bins under load. **Always re-validate your core V/F curve** after enabling Stage-2 OCP, and reduce core offset if you see CUDA errors (`error 700`) or TDRs.

---

## 4. Reverted Kernel-RM Registry Warning — Do NOT Set `RMForceStaticBar1 = 2`

> [!CAUTION]
> **DO NOT set `RMForceStaticBar1 = 2`** (or apply the reverted 3-key Kernel-RM batch `RML2MaxWaysSysmem = 0`, `RmSetPCIERelaxedOrdering = 1`, `RMForceStaticBar1 = 2`).
>
> On **Windows 11 `26H2` (`26300.10251`) + NVIDIA Driver `621.47` LEGACY + 16 GiB ReBAR**, setting those keys caused a **hard boot crash** requiring Safe Mode / offline registry recovery (`hivexsh` / BCD). Removing those 3 registry keys immediately restored normal Windows boot. `nv-tdp-unlocker` NEVER touches any `RM*` Kernel-RM tuning keys.

---

## 5. GDDR6X PAM4/EDCC Silent Rollover Cliff (`+1,500 MHz`)

Micron GDDR6X (`MT61K256M32JE-19G`, PAM4 signaling with on-die EDCC error correction/replay) does **not** crash or report CRC errors when pushed past its clean eye-opening margin — instead it silently replays transfers and collapses real memory bandwidth:

| MCLK Offset (`ga102_silicon_tuner.py`) | Effective Speed | Real STREAM / Copy Result (Warm `T_j` `76–78 °C`) | Verdict |
| --- | ---: | --- | --- |
| `+0 MHz` (stock) | `9,502 MHz` (`19.0 Gbps`) | `816.0 / 824.9 GB/s` | Baseline |
| **`+1,050 MHz` (`daily` profile)** | **`10,551 MHz` (`21.1 Gbps`)** | **`910.4 / 922.0 GB/s`** (`0` errors) | **Recommended daily (`250 MHz` below EDCC onset)** |
| `+1,200 MHz` (hard ceiling in tuner) | `10,702 MHz` (`21.4 Gbps`) | **`923.3 / 924.1 GB/s`** (`+13.1%`, `0` errors) | Clean peak |
| `+1,500 MHz` (blocked by tuner) | `11,002 MHz` | **`-70%` to `-73%` real bandwidth collapse (`192–227 GB/s`, `0` CRC errors!)** | **Silent PAM4 replay cliff — DO NOT USE** |
| `+1,600 MHz` (blocked by tuner) | `11,102 MHz` | `-88%` stall | **Severe replay collapse** |

`ga102_silicon_tuner.py` hard-clamps `--mclk` to `[0, 1200]` MHz.

---

## 6. `ClkPropTopRels` Hard Silicon Wall (`>= 1.08x` Causes TDR Reboot)

> [!CAUTION]
> Keep Rail 1 **`MSVDD` strictly at stock `1,081.25 mV`** and cap `--xbar-ratio` at **`<= 1.05x`** (`ga102_silicon_tuner.py` hard-clamps `[0.95, 1.05]`).
>
> - `0.95x` (stock default): best choice for `500 W`-capped dense GEMM (`T1`).
> - `1.00x` (`0x00010000`): true `1:1` `GPC:XBAR` tracking (`2,516.8 GB/s` L2 Read `+5.65%`, `-7.22%` latency, `0` errors) for gaming and sub-`500 W` L2-bound workloads.
> - `1.05x` (`0x00010CCC`): isolated L2 benchmark peak (`2,644.3 GB/s` `+11.0%`, `2,100 MHz` XBAR, stock `MSVDD`, `0` errors).
> - **`1.08x` (`0x0001147A`) + `XBAR +270 MHz` + `MSVDD 1,100 mV` (`~2,175 MHz`):** immediately triggered `CUDA Driver error 999` -> Windows TDR -> OS reboot (`Kernel-Power 41`). Never exceed `1.05x` or raise `MSVDD`.

---

## 7. Watchdog, Clean Rollback & Malware Caution

1. **Zero SPI Flash:** Your card's physical EEPROM/SPI flash chip is **never** written. Every VIX override lives solely as a Windows driver registry value under `HKLM\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\000x`.
2. **Mandatory Pre-Write Backup:** Before calling `vbios-loader.exe load`, `nv_tdp_unlocker.py` runs `reg export` on your active display class subkey and generates **`UNLOAD-VIX-OVERRIDE.bat`**.
3. **Instant Recovery:**
   - Runtime tuner (`Stage 3`): Press `Ctrl-C`, close the window (`SetConsoleCtrlHandler` auto-reverts), or run `python ga102_silicon_tuner.py --reset`. Watchdog auto-reverts at `T_core >= 87 °C`, `T_hot >= 95 °C`, `GDDR6X T_j >= 100 °C`, `MSVDD >= 118 A`, or `NVVDD >= 340 A`.
   - Zero-flash TDP override (`Stage 2`): Run `UNLOAD-VIX-OVERRIDE.bat` (or `vbios-loader.exe unload --gpu 0`) as Administrator and reboot (works from Safe Mode too!).
   - UEFI unlocker (`Stage 1`): Cold power-off and boot normally without the USB stick.
4. **Supply-Chain / Malware Warning:** Never run random `"34 -> 36 TPC"` PowerShell one-liners (`iex (irm ...)`) posted in GitHub comments (e.g. `nv-uefi-unlocker#368`). Only run binaries verified against pinned SHA-256 digests in [`upstream_releases.json`](../upstream_releases.json).
