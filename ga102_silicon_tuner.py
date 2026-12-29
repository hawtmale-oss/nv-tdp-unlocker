#!/usr/bin/env python3
"""
GA102 Silicon Tuner — Standalone Pure-NVAPI Runtime Unlock & Safety Watchdog CLI
Target: NVIDIA GeForce RTX 3080 Ti FE (GA102, Windows 11, Driver 621.47 LEGACY)

Combines all verified volatile GA102 NVAPI runtime unlocks under one unified 0.5 s watchdog:
  1. Hidden XBARCLK / L2 Cache / SYSCLK / VIDCLK unlock via ClkDomainsSetControl
     (0xF58938F5 -> 0xD14B69CF, RM 0x2080D01C, v2: 0x000261A4, single-dword 0x534 diff guard)
     + optional conservative GPC->XBAR propagation ratio override via ClkPropTopRelsSetControl
     (0xCBFF71D0 -> 0xEF3D20EA, RM 0x2080D084, v1: 0x0001075C, single-dword +0x68 diff guard;
     stock 0.95x=0xF330 default, opt-in hard-clamped [0.95, 1.05] with stock 1081.25 mV MSVDD)
  2. EDCC-safe >1 TB/s GDDR6X MCLK offset via ClientClkVfPointsSetControl
     (0x23F1B133 -> 0x0733E009, RM 0x2080D02D, pt[130..131] only, GPC curve preserved verbatim)
  3. Acoustic thermal target unlock (thermPol[2]: 83 -> 90 C) via ClientThermalPoliciesSetStatus
     (0xE9C425A1 -> 0x34C0B13D, RM 0x2080C52D; leaves 93/95/98 C limits & fan curve untouched)
  4. Pure-NVAPI NVVDD voltage-rail ceiling unlock (up to 1125.0 mV) via VoltVoltRailsSetControl
     (0xA3070DB0 -> 0x87C55C8A, RM 0x2080F214; MSVDD Rail 1 strictly untouched at stock 1081.25 mV)

100% VOLATILE NVAPI ONLY — zero VIX, SPI, registry, or fan-curve modifications.
All changes automatically revert to exact stock on Ctrl-C, Ctrl-Break, window close (X),
logoff/shutdown (via Win32 SetConsoleCtrlHandler), SIGTERM, error, or watchdog trip:
  T_core >= 87.0 C | T_hotspot >= 95.0 C | T_j >= 100.0 C | MSVDD >= 118.0 A | NVVDD >= 340.0 A

Examples:
  python ga102_silicon_tuner.py --status
  python ga102_silicon_tuner.py --status --json
  python ga102_silicon_tuner.py --profile daily
  python ga102_silicon_tuner.py --profile max
  python ga102_silicon_tuner.py --profile max --xbar-ratio 1.00
  python ga102_silicon_tuner.py --profile max --nvdd-mv 1112.5 --xbar 180 --mclk 1050
  python ga102_silicon_tuner.py --reset
"""
import argparse
import ctypes
import json
import signal
import struct
import sys
import threading
import time

# =============================================================================
# VERIFIED NVAPI INTERFACE IDS (nvapi64.dll / nvapi64_impl.dll 621.47)
# =============================================================================
NVAPI_INITIALIZE                 = 0x0150E828
NVAPI_ENUM_PHYSICAL_GPUS         = 0xE5AC921F
NVAPI_ALL_CLOCKS_PRIV            = 0x1BD69F49  # v2: 0x00020484 (288 dwords: A[0..63], B[64..287])
NVAPI_CLK_MEASURE_FREQ           = 0x527FC458  # v1: 0x0001000C ([ver, dom_idx, out_khz])
NVAPI_CLKDOM_GET_CONTROL         = 0xF58938F5  # v2: 0x000261A4 (hdr=0x124, stride=0x304, mask@+0x08, freq@+0x10C)
NVAPI_CLKDOM_SET_CONTROL         = 0xD14B69CF  # RM 0x2080D01C (flags=0x44)
NVAPI_CLK_PROP_RELS_GET_CONTROL  = 0xCBFF71D0  # v1: 0x0001075C (rel[0] GPC->XBAR UFXP16.16 @ +0x68)
NVAPI_CLK_PROP_RELS_SET_CONTROL  = 0xEF3D20EA  # RM 0x2080D084 (flags=0x44)
NVAPI_CLIENT_VF_GET_INFO         = 0x507B4B59  # v1: 0x0001182C
NVAPI_CLIENT_VF_GET_STATUS       = 0x21537AD4  # v1: 0x00011C28
NVAPI_CLIENT_VF_GET_CONTROL      = 0x23F1B133  # v1: 0x00012420
NVAPI_CLIENT_VF_SET_CONTROL      = 0x0733E009  # RM 0x2080D02D (flags=0x44)
NVAPI_VOLT_RAILS_GET_STATUS      = 0x5D0634EE  # v2: 0x00021620
NVAPI_VOLT_RAILS_GET_CONTROL     = 0xA3070DB0  # v1: 0x00010AC8
NVAPI_VOLT_RAILS_SET_CONTROL     = 0x87C55C8A  # RM 0x2080F214 (flags=0x44)
NVAPI_CLIENT_THERM_GET_STATUS    = 0xE9C425A1  # v1: 0x00010028 (temp * 256 @ +0x0C)
NVAPI_CLIENT_THERM_SET_STATUS    = 0x34C0B13D  # RM 0x2080C52D (flags=0x44)
NVAPI_THERM_SENSORS_STATUS       = 0x65FE3AAD  # v2: 0x000200A8
NVAPI_PMON_GET_STATUS            = 0xF40238EF  # v1: 0x0001059C
NVAPI_CLIENT_VOLT_GET_STATUS     = 0x465F9BCF  # v1: 0x0001004C
NVAPI_POWER_POLICY_GET_INFO      = 0x67F31384  # v8: 0x00082FEC

# =============================================================================
# STRUCT CONSTANTS & HARD SAFETY BOUNDS
# =============================================================================
SAFE_BUF_SZ        = 0x20000     # 128 KiB safe allocation for all internal NVAPI structs
CLKDOM_VER         = 0x000261A4
CLKDOM_SIZE        = 0x61A4
CLKDOM_HDR         = 0x124
CLKDOM_STRIDE      = 0x304
CLKDOM_MASK_OFF    = 0x08
CLKDOM_MODE_OFF    = 0x000
CLKDOM_FREQ_OFF    = 0x10C
CLKDOM_XBAR_IDX    = 1           # byte offset 0x124 + 1*0x304 + 0x10C == 0x534
CLKDOM_XBAR_DW_OFF = 0x534
CLKDOM_DRAM_IDX    = 2
CLKDOM_MODE_AMPERE = 10

CLKPROP_VER          = 0x0001075C
CLKPROP_SIZE         = 0x1075C   # 0x64 + 255 * 0x108
CLKPROP_REL0_OFF     = 0x68      # rel[0]: GPC -> XBAR propagation ratio (UFXP16.16)
STOCK_XBAR_RATIO_FXP = 0x0000F330  # 0.949951x (stock 0.95x)
MAX_XBAR_RATIO_FXP   = 0x00010CCC  # 1.049988x (1.05x hard ceiling; >=1.08x + +270 MHz TDRs!)

PMON_MASK          = 0x001E9FF7
STOCK_REL_UV       = 1081250
STOCK_ALT_UV       = 1100000
STOCK_OV_UV        = 1100000
PWM_STEP_UV        = 6250
STOCK_THERM_C      = 83.0

# Hard input clamp limits (cannot be bypassed by CLI flags)
XBAR_MIN_MHZ       = 0
XBAR_MAX_MHZ       = 240
XBAR_RATIO_MIN     = 0.95
XBAR_RATIO_MAX     = 1.05        # strictly <=1.05x (1.00x conservative daily; MSVDD stays stock 1081.25 mV -> XBAR <=2100 MHz)
MCLK_MIN_MHZ       = 0
MCLK_MAX_MHZ       = 1200
THERM_MIN_C        = 65.0
THERM_MAX_C        = 90.0
NVVDD_MIN_MV       = 1081.0      # snaps cleanly to 1081.25 mV stock
NVVDD_MAX_MV       = 1125.0

# Hard watchdog trip limits (auto-reverts ALL knobs to exact stock immediately)
WD_CORE_C          = 87.0
WD_HOTSPOT_C       = 95.0
WD_GDDR6X_C        = 100.0
WD_MSVDD_A         = 118.0
WD_NVVDD_A         = 340.0

# Win32 kernel32.SetConsoleCtrlHandler event codes
CTRL_C_EVENT        = 0
CTRL_BREAK_EVENT    = 1
CTRL_CLOSE_EVENT    = 2
CTRL_LOGOFF_EVENT   = 5
CTRL_SHUTDOWN_EVENT = 6
CONSOLE_EXIT_EVENTS = (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT)
CONSOLE_ALL_EVENTS  = (
    CTRL_C_EVENT,
    CTRL_BREAK_EVENT,
    CTRL_CLOSE_EVENT,
    CTRL_LOGOFF_EVENT,
    CTRL_SHUTDOWN_EVENT,
)

# Verified profiles (keep stock 0.95x GPC->XBAR ratio by default; opt-in via --xbar-ratio 1.00)
PROFILES = {
    "daily": {
        "xbar_mhz":   210,       # up to 2070 MHz XBAR (+2-3.3% cuBLAS, +7-12% L2 BW, 0 errors)
        "xbar_ratio": 0.95,      # stock 0.95x (0x0000F330); opt-in --xbar-ratio 1.00 for 1:1 tracking
        "mclk_mhz":   1050,      # 10551 MHz (21.10 Gbps, 1012.9 GB/s theo; 250 MHz below EDCC onset)
        "therm_c":    90.0,      # removes premature 83 C acoustic clipping (93/95/98 C untouched)
        "nvdd_mv":    1081.25,   # stock NVVDD
    },
    "max": {
        "xbar_mhz":   210,
        "xbar_ratio": 0.95,      # stock 0.95x default; opt-in --xbar-ratio 1.00 (capped <=2070 MHz @ stock MSVDD)
        "mclk_mhz":   1050,      # safe daily margin; override up to --mclk 1200 for bench runs
        "therm_c":    90.0,
        "nvdd_mv":    1125.0,    # requires Stage-2 VIX OCP (>=500 W TGP & >=300 A Row 13)
    },
}

PRIV_DOMAINS = (
    ("GPC",  0),
    ("XBAR", 1),
    ("SYS",  2),
    ("HUB",  3),
    ("DRAM", 4),
    ("HOST", 5),
    ("VID",  21),
)


class GA102SiliconTuner:
    def __init__(self, gpu_index=0):
        self.dll = ctypes.WinDLL(r"C:\Windows\System32\nvapi64.dll")
        self.qi = self.dll.nvapi_QueryInterface
        self.qi.restype = ctypes.c_void_p
        self.qi.argtypes = [ctypes.c_uint32]

        if self._req_fn(NVAPI_INITIALIZE, [])() != 0:
            raise RuntimeError("NvAPI_Initialize failed")

        gpus = (ctypes.c_void_p * 64)()
        ngpu = ctypes.c_uint32(0)
        rc = self._req_fn(NVAPI_ENUM_PHYSICAL_GPUS, [ctypes.c_void_p, ctypes.c_void_p])(
            ctypes.byref(gpus), ctypes.byref(ngpu)
        )
        if rc != 0 or gpu_index >= ngpu.value:
            raise RuntimeError(f"EnumPhysicalGPUs failed (rc={rc}, ngpu={ngpu.value}, idx={gpu_index})")
        self.gpu = gpus[gpu_index]

        self._f_allclk   = self._req_fn(NVAPI_ALL_CLOCKS_PRIV, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_meas     = self._opt_fn(NVAPI_CLK_MEASURE_FREQ, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_cd_get   = self._req_fn(NVAPI_CLKDOM_GET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_cd_set   = self._req_fn(NVAPI_CLKDOM_SET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_prop_get = self._opt_fn(NVAPI_CLK_PROP_RELS_GET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_prop_set = self._opt_fn(NVAPI_CLK_PROP_RELS_SET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vfi      = self._req_fn(NVAPI_CLIENT_VF_GET_INFO, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vfs      = self._req_fn(NVAPI_CLIENT_VF_GET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vfc_get  = self._req_fn(NVAPI_CLIENT_VF_GET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vfc_set  = self._req_fn(NVAPI_CLIENT_VF_SET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vstat    = self._req_fn(NVAPI_VOLT_RAILS_GET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vctl_get = self._req_fn(NVAPI_VOLT_RAILS_GET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_vctl_set = self._req_fn(NVAPI_VOLT_RAILS_SET_CONTROL, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_th_get   = self._req_fn(NVAPI_CLIENT_THERM_GET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_th_set   = self._req_fn(NVAPI_CLIENT_THERM_SET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_tsens    = self._req_fn(NVAPI_THERM_SENSORS_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_pmon     = self._req_fn(NVAPI_PMON_GET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_cvolt    = self._req_fn(NVAPI_CLIENT_VOLT_GET_STATUS, [ctypes.c_void_p, ctypes.c_void_p])
        self._f_pwrinfo  = self._req_fn(NVAPI_POWER_POLICY_GET_INFO, [ctypes.c_void_p, ctypes.c_void_p])

    def _opt_fn(self, fid, argtypes):
        p = self.qi(fid)
        return ctypes.CFUNCTYPE(ctypes.c_int32, *argtypes)(p) if p else None

    def _req_fn(self, fid, argtypes):
        fn = self._opt_fn(fid, argtypes)
        if fn is None:
            raise RuntimeError(f"Required NVAPI interface 0x{fid:08X} unavailable on this driver")
        return fn

    # -------------------------------------------------------------------------
    # READ-ONLY CLOCKS, TELEMETRY & OCP SENSORS
    # -------------------------------------------------------------------------
    def get_clocks(self):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", b, 0, 0x00020484)
        rc = self._f_allclk(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"GetAllClocksPriv v2 failed rc={rc}")
        w = struct.unpack_from("<288I", b, 4)
        clks = {}
        for name, dom in PRIV_DOMAINS:
            hw_direct = None
            if self._f_meas and dom in (0, 1, 2, 4):
                mb = ctypes.create_string_buffer(SAFE_BUF_SZ)
                struct.pack_into("<III", mb, 0, 0x0001000C, dom, 0)
                if self._f_meas(self.gpu, mb) == 0:
                    khz = struct.unpack_from("<I", mb, 8)[0]
                    if 1000 <= khz <= 40000000:
                        hw_direct = round(khz / 1000.0, 2)
            clks[name] = {
                "dom": dom,
                "prog_mhz": round(w[dom * 2] / 1000.0, 2),
                "meas_mhz": round(w[64 + dom * 7] / 1000.0, 2),
                "hw_direct_mhz": hw_direct,
            }
        return clks

    def get_telemetry(self):
        bp = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<II", bp, 0, 0x0001059C, PMON_MASK)
        ch = {}
        if self._f_pmon(self.gpu, bp) == 0:
            for idx in (0, 4, 5, 6, 15, 18, 19, 20):
                w = struct.unpack_from("<5I", bp, 0x1C + idx * 0x2C)
                ch[f"ch{idx}"] = {
                    "pwr_w": round(w[0] / 1000.0, 2),
                    "cur_a": round(w[3] / 1000.0, 2),
                    "v_mv":  round(w[4] / 1000.0, 1),
                }

        bv = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", bv, 0, 0x0001004C)
        core_mv = round(struct.unpack_from("<I", bv, 0x28)[0] / 1000.0, 2) if self._f_cvolt(self.gpu, bv) == 0 else None

        bt = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<II", bt, 0, 0x000200A8, 0xFF)
        if self._f_tsens(self.gpu, bt) != 0:
            raise RuntimeError("ThermalSensorsGetStatus failed")
        tv = struct.unpack_from("<16i", bt, 0x28)
        core_c    = round(tv[0] / 256.0, 2)
        hotspot_c = round(tv[1] / 256.0, 2)
        gddr6x_c  = round(max(tv[6], tv[7]) / 256.0, 2)

        return {
            "core_c": core_c,
            "hotspot_c": hotspot_c,
            "gddr6x_c": gddr6x_c,
            "core_mv": core_mv,
            "tgp_w": ch.get("ch0", {}).get("pwr_w", 0.0),
            "connsum_w": ch.get("ch15", {}).get("pwr_w", 0.0),
            "ch18_nvvdd_w": ch.get("ch18", {}).get("pwr_w", 0.0),
            "ch19_nvvdd_a": ch.get("ch19", {}).get("cur_a", 0.0),
            "ch20_msvdd_a": ch.get("ch20", {}).get("cur_a", 0.0),
            "ch5_conn1_a":  ch.get("ch5", {}).get("cur_a", 0.0),
            "ch6_conn2_a":  ch.get("ch6", {}).get("cur_a", 0.0),
        }

    def get_active_ocp_limits(self):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", b, 0, 0x00082FEC)
        if self._f_pwrinfo(self.gpu, b) != 0:
            return None

        def row_vals(r):
            w = struct.unpack_from("<10I", b, 0x70 + r * 0xA8)
            return {"min": w[5] / 1000.0, "rated": w[6] / 1000.0, "max": w[7] / 1000.0}

        r2  = row_vals(2)
        r9  = row_vals(9)
        r13 = row_vals(13)
        r16 = row_vals(16)
        stage2_ok = (r2["max"] >= 500.0 and r13["rated"] >= 300.0 and r13["max"] >= 300.0)
        return {
            "row2_tgp_w": r2,
            "row13_nvvdd_ocp_a": r13,
            "row16_nvvdd_pwr_w": r16,
            "row9_conn1_cur_a": r9,
            "stage2_ocp_ready": stage2_ok,
        }

    # -------------------------------------------------------------------------
    # 1. XBAR / CLKDOM CONTROL (0xF58938F5 -> 0xD14B69CF, SINGLE-DWORD GUARD)
    # -------------------------------------------------------------------------
    def _clkdom_get_raw(self, mask):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", b, 0, CLKDOM_VER)
        struct.pack_into("<I", b, CLKDOM_MASK_OFF, mask)
        rc = self._f_cd_get(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"ClkDomainsGetControl(mask=0x{mask:X}) failed rc={rc}")
        ver_e = struct.unpack_from("<I", b, 0)[0]
        msk_e = struct.unpack_from("<I", b, CLKDOM_MASK_OFF)[0]
        if ver_e != CLKDOM_VER or msk_e != mask:
            raise RuntimeError(f"ClkDomainsGetControl echo mismatch: ver=0x{ver_e:X}, mask=0x{msk_e:X}")
        return bytes(b[:CLKDOM_SIZE])

    def get_clkdom_offset(self, dom_idx):
        raw = self._clkdom_get_raw(1 << dom_idx)
        base = CLKDOM_HDR + dom_idx * CLKDOM_STRIDE
        return {
            "dom": dom_idx,
            "mode": struct.unpack_from("<I", raw, base + CLKDOM_MODE_OFF)[0],
            "freq_khz": struct.unpack_from("<i", raw, base + CLKDOM_FREQ_OFF)[0],
            "nvvdd_uv": struct.unpack_from("<i", raw, base + 0x110)[0],
            "msvdd_uv": struct.unpack_from("<i", raw, base + 0x114)[0],
        }

    def set_xbar_offset_mhz(self, mhz):
        mhz = int(round(mhz))
        if mhz < XBAR_MIN_MHZ or mhz > XBAR_MAX_MHZ:
            raise ValueError(f"XBAR offset {mhz} MHz outside hard-clamped [{XBAR_MIN_MHZ}, {XBAR_MAX_MHZ}] MHz")
        target_khz = mhz * 1000
        mask = 1 << CLKDOM_XBAR_IDX
        base = CLKDOM_HDR + CLKDOM_XBAR_IDX * CLKDOM_STRIDE
        dw_byte = base + CLKDOM_FREQ_OFF
        assert dw_byte == CLKDOM_XBAR_DW_OFF

        raw1 = self._clkdom_get_raw(mask)
        raw2 = self._clkdom_get_raw(mask)
        if raw1 != raw2:
            raise RuntimeError("ClkDomainsGetControl block changed between double-reads; refusing write")
        mode = struct.unpack_from("<I", raw1, base + CLKDOM_MODE_OFF)[0]
        if mode != CLKDOM_MODE_AMPERE:
            raise RuntimeError(f"Unexpected XBAR clkdom mode={mode} (expected {CLKDOM_MODE_AMPERE}); refusing write")

        was_khz = struct.unpack_from("<i", raw1, dw_byte)[0]
        if was_khz == target_khz:
            return {"was_khz": was_khz, "set_khz": target_khz, "readback_khz": was_khz, "noop": True}

        mut = bytearray(raw1)
        struct.pack_into("<i", mut, dw_byte, target_khz)
        diffs = [o for o in range(0, CLKDOM_SIZE, 4) if raw1[o:o+4] != mut[o:o+4]]
        if diffs != [CLKDOM_XBAR_DW_OFF]:
            raise RuntimeError(f"SINGLE-DWORD DIFF GUARD TRIPPED: diffs={[hex(x) for x in diffs]}, expected [0x534]")

        buf = ctypes.create_string_buffer(bytes(mut), SAFE_BUF_SZ)
        rc = self._f_cd_set(self.gpu, buf)
        if rc != 0:
            raise RuntimeError(f"ClkDomainsSetControl(XBAR={target_khz} kHz) failed rc={rc}")

        rb = self._clkdom_get_raw(mask)
        rb_khz = struct.unpack_from("<i", rb, dw_byte)[0]
        if rb_khz != target_khz:
            raise RuntimeError(f"XBAR readback mismatch: set {target_khz} kHz, read {rb_khz} kHz")
        return {"was_khz": was_khz, "set_khz": target_khz, "readback_khz": rb_khz, "noop": False}

    def reset_dram_clkdom_if_nonzero(self):
        cur = self.get_clkdom_offset(CLKDOM_DRAM_IDX)
        if cur["freq_khz"] == 0:
            return {"was_khz": 0, "readback_khz": 0, "noop": True}
        mask = 1 << CLKDOM_DRAM_IDX
        base = CLKDOM_HDR + CLKDOM_DRAM_IDX * CLKDOM_STRIDE
        dw_byte = base + CLKDOM_FREQ_OFF
        raw1 = self._clkdom_get_raw(mask)
        raw2 = self._clkdom_get_raw(mask)
        if raw1 != raw2:
            raise RuntimeError("DRAM ClkDomainsGetControl changed between double-reads")
        mode = struct.unpack_from("<I", raw1, base + CLKDOM_MODE_OFF)[0]
        if mode != CLKDOM_MODE_AMPERE:
            raise RuntimeError(f"Unexpected DRAM clkdom mode={mode} (expected {CLKDOM_MODE_AMPERE}); refusing write")
        mut = bytearray(raw1)
        struct.pack_into("<i", mut, dw_byte, 0)
        diffs = [o for o in range(0, CLKDOM_SIZE, 4) if raw1[o:o+4] != mut[o:o+4]]
        if diffs != [dw_byte]:
            raise RuntimeError(f"DRAM diff guard tripped: {[hex(x) for x in diffs]}")
        buf = ctypes.create_string_buffer(bytes(mut), SAFE_BUF_SZ)
        rc = self._f_cd_set(self.gpu, buf)
        if rc != 0:
            raise RuntimeError(f"DRAM ClkDomainsSetControl(0) failed rc={rc}")
        rb = self._clkdom_get_raw(mask)
        return {"was_khz": cur["freq_khz"], "readback_khz": struct.unpack_from("<i", rb, dw_byte)[0], "noop": False}

    # -------------------------------------------------------------------------
    # 1b. GPC->XBAR PROPAGATION RATIO (0xCBFF71D0 -> 0xEF3D20EA, +0x68 GUARD)
    # -------------------------------------------------------------------------
    def _clkprop_get_raw(self, mask=0x1):
        if not self._f_prop_get:
            return None
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<II", b, 0, CLKPROP_VER, mask)
        rc = self._f_prop_get(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"ClkPropTopRelsGetControl(mask=0x{mask:X}) failed rc={rc}")
        ver_e, msk_e = struct.unpack_from("<II", b, 0)
        if ver_e != CLKPROP_VER or msk_e != mask:
            raise RuntimeError(f"ClkPropTopRelsGetControl echo mismatch: ver=0x{ver_e:X}, mask=0x{msk_e:X}")
        return bytes(b[:CLKPROP_SIZE])

    def get_xbar_prop_ratio(self):
        raw = self._clkprop_get_raw(0x1)
        if raw is None:
            return None
        val = struct.unpack_from("<I", raw, CLKPROP_REL0_OFF)[0]
        return {
            "raw": val,
            "raw_hex": f"0x{val:08X}",
            "ratio": round(val / 65536.0, 5),
            "is_stock": (val == STOCK_XBAR_RATIO_FXP),
        }

    def set_xbar_prop_ratio(self, ratio):
        if not self._f_prop_get or not self._f_prop_set:
            raise RuntimeError("ClkPropTopRels NVAPI interface (0xCBFF71D0/0xEF3D20EA) unavailable on this driver")
        if ratio < XBAR_RATIO_MIN - 1e-6 or ratio > XBAR_RATIO_MAX + 1e-6:
            raise ValueError(
                f"XBAR propagation ratio {ratio:.4f}x outside hard-clamped [{XBAR_RATIO_MIN:.2f}, {XBAR_RATIO_MAX:.2f}] "
                f"(>=1.08x + +270 MHz TDRs GA102 XBAR fabric)"
            )
        if abs(ratio - XBAR_RATIO_MIN) < 1e-4:
            target_fxp = STOCK_XBAR_RATIO_FXP
        else:
            target_fxp = int(round(ratio * 65536.0))
            target_fxp = min(MAX_XBAR_RATIO_FXP, max(STOCK_XBAR_RATIO_FXP, target_fxp))

        raw1 = self._clkprop_get_raw(0x1)
        raw2 = self._clkprop_get_raw(0x1)
        if raw1 != raw2:
            raise RuntimeError("ClkPropTopRelsGetControl changed between double-reads; refusing write")
        was_fxp = struct.unpack_from("<I", raw1, CLKPROP_REL0_OFF)[0]
        if was_fxp == target_fxp:
            return {
                "was_hex": f"0x{was_fxp:08X}",
                "set_hex": f"0x{target_fxp:08X}",
                "readback_hex": f"0x{was_fxp:08X}",
                "ratio": round(was_fxp / 65536.0, 5),
                "noop": True,
            }

        mut = bytearray(raw1)
        struct.pack_into("<I", mut, CLKPROP_REL0_OFF, target_fxp)
        diffs = [o for o in range(0, CLKPROP_SIZE, 4) if raw1[o:o+4] != mut[o:o+4]]
        if diffs != [CLKPROP_REL0_OFF]:
            raise RuntimeError(
                f"SINGLE-DWORD +0x68 DIFF GUARD TRIPPED: diffs={[hex(x) for x in diffs]}, expected [0x68]"
            )

        buf = ctypes.create_string_buffer(bytes(mut), SAFE_BUF_SZ)
        rc = self._f_prop_set(self.gpu, buf)
        if rc != 0:
            raise RuntimeError(f"ClkPropTopRelsSetControl(0x{target_fxp:08X}) failed rc={rc}")

        rb = self._clkprop_get_raw(0x1)
        rb_fxp = struct.unpack_from("<I", rb, CLKPROP_REL0_OFF)[0]
        if rb_fxp != target_fxp:
            raise RuntimeError(f"XBAR ratio readback mismatch: set 0x{target_fxp:08X}, read 0x{rb_fxp:08X}")
        return {
            "was_hex": f"0x{was_fxp:08X}",
            "set_hex": f"0x{target_fxp:08X}",
            "readback_hex": f"0x{rb_fxp:08X}",
            "ratio": round(rb_fxp / 65536.0, 5),
            "noop": False,
        }

    # -------------------------------------------------------------------------
    # 2. GDDR6X MCLK OFFSET VIA CLIENT VF POINTS (pt[130..131] ONLY)
    # -------------------------------------------------------------------------
    def _client_vf_mask(self):
        bi = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", bi, 0, 0x0001182C)
        for k in range(4, 36):
            bi[k] = 0xFF
        if self._f_vfi(self.gpu, bi) != 0:
            raise RuntimeError("ClientClkVfPointsGetInfo failed")
        return bytes(bi[4:36])

    def get_vf_summary(self):
        m = self._client_vf_mask()
        bs = ctypes.create_string_buffer(SAFE_BUF_SZ)
        bc = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", bs, 0, 0x00011C28)
        struct.pack_into("<I", bc, 0, 0x00012420)
        for k in range(32):
            bs[4 + k] = m[k]
            bc[4 + k] = m[k]
        if self._f_vfs(self.gpu, bs) != 0 or self._f_vfc_get(self.gpu, bc) != 0:
            raise RuntimeError("ClientClkVfPointsGetStatus/Control failed")
        gpc_freqs = [struct.unpack_from("<7I", bs, 0x44 + i * 0x1C)[1] for i in range(127)]
        mem_deltas = [struct.unpack_from("<i", bc, 0x44 + i * 0x24 + 0x14)[0] for i in range(127, 132)]
        p0_mclk_khz = struct.unpack_from("<7I", bs, 0x44 + 131 * 0x1C)[1]
        return {
            "gpc_monotonic": all(gpc_freqs[i] <= gpc_freqs[i + 1] for i in range(126)),
            "gpc_1081mv_mhz": round(gpc_freqs[101] / 1000.0, 1),
            "gpc_1125mv_mhz": round(gpc_freqs[108] / 1000.0, 1),
            "mem_p0_mhz": round(p0_mclk_khz / 1000.0, 1),
            "mem_deltas_khz": mem_deltas,
        }

    def set_mclk_offset_mhz(self, mhz):
        mhz = int(round(mhz))
        if mhz < MCLK_MIN_MHZ or mhz > MCLK_MAX_MHZ:
            raise ValueError(f"MCLK offset {mhz} MHz outside hard-clamped [{MCLK_MIN_MHZ}, {MCLK_MAX_MHZ}] MHz (EDCC cliff at +1300 MHz)")
        delta_khz = mhz * 1000
        m = self._client_vf_mask()
        bc = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", bc, 0, 0x00012420)
        for k in range(32):
            bc[4 + k] = m[k]
        if self._f_vfc_get(self.gpu, bc) != 0:
            raise RuntimeError("ClientClkVfPointsGetControl failed")

        orig_gpc = [struct.unpack_from("<i", bc, 0x44 + i * 0x24 + 0x14)[0] for i in range(127)]
        for i in (130, 131):
            struct.pack_into("<i", bc, 0x44 + i * 0x24 + 0x14, delta_khz)
        if delta_khz == 0:
            for i in (127, 128, 129):
                struct.pack_into("<i", bc, 0x44 + i * 0x24 + 0x14, 0)

        rc = self._f_vfc_set(self.gpu, bc)
        if rc != 0:
            raise RuntimeError(f"ClientClkVfPointsSetControl(MCLK=+{mhz} MHz) failed rc={rc}")

        # Verify GPC untouched & MCLK updated
        bc2 = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", bc2, 0, 0x00012420)
        for k in range(32):
            bc2[4 + k] = m[k]
        if self._f_vfc_get(self.gpu, bc2) != 0:
            raise RuntimeError("ClientClkVfPointsGetControl readback failed")
        new_gpc = [struct.unpack_from("<i", bc2, 0x44 + i * 0x24 + 0x14)[0] for i in range(127)]
        if new_gpc != orig_gpc:
            raise RuntimeError("SAFETY VIOLATION: GPC VF deltas changed during MCLK write")
        rb_mem = [struct.unpack_from("<i", bc2, 0x44 + i * 0x24 + 0x14)[0] for i in range(127, 132)]
        if rb_mem[3] != delta_khz or rb_mem[4] != delta_khz:
            raise RuntimeError(f"MCLK readback mismatch: expected {delta_khz}, got {rb_mem}")
        return rb_mem

    # -------------------------------------------------------------------------
    # 3. NVVDD RAIL LIMIT UNLOCK (0xA3070DB0 -> 0x87C55C8A, MSVDD UNTOUCHED!)
    # -------------------------------------------------------------------------
    def get_volt_status(self):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<II", b, 0, 0x00021620, 0x3)
        rc = self._f_vstat(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"VoltVoltRailsGetStatus failed rc={rc}")
        out = {}
        for idx, name in ((0, "NVVDD"), (1, "MSVDD")):
            w = struct.unpack_from("<9I", b, 0xA0 + idx * 0xAC)
            out[name] = {
                "curr_mv": w[1] / 1000.0,
                "rel_mv":  w[2] / 1000.0,
                "alt_mv":  w[3] / 1000.0,
                "ov_mv":   w[4] / 1000.0,
                "max_mv":  w[5] / 1000.0,
                "vmin_mv": w[6] / 1000.0,
            }
        return out

    def get_volt_control(self):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<II", b, 0, 0x00010AC8, 0x3)
        rc = self._f_vctl_get(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"VoltVoltRailsGetControl failed rc={rc}")
        raw = bytes(b[:0x0AC8])
        return raw, {
            "pct": raw[8],
            "nvvdd_deltas_uv": list(struct.unpack_from("<6i", raw, 0x4C)),
            "msvdd_deltas_uv": list(struct.unpack_from("<6i", raw, 0x4C + 0x54)),
        }

    def set_nvvdd_target_mv(self, target_mv, allow_stock_ocp=False):
        if target_mv < NVVDD_MIN_MV or target_mv > NVVDD_MAX_MV:
            raise ValueError(f"NVVDD target {target_mv} mV outside hard-clamped [{NVVDD_MIN_MV}, {NVVDD_MAX_MV}] mV")
        target_uv = int(round((target_mv * 1000.0) / PWM_STEP_UV)) * PWM_STEP_UV
        target_uv = min(int(NVVDD_MAX_MV * 1000), max(STOCK_REL_UV, target_uv))

        if target_uv > STOCK_ALT_UV and not allow_stock_ocp:
            ocp = self.get_active_ocp_limits()
            if not ocp or not ocp["stage2_ocp_ready"]:
                raise RuntimeError(
                    f"REFUSED >1100 mV: Stage-2 VIX OCP (>=500 W TGP & >=300 A Row 13) not active ({ocp}). "
                    f"Use --allow-stock-ocp only if intentional."
                )

        rel_uv = max(0, target_uv - STOCK_REL_UV)
        alt_uv = max(0, target_uv - STOCK_ALT_UV)
        ov_uv  = max(0, target_uv - STOCK_OV_UV)

        base_raw, _ = self.get_volt_control()
        r0_id = struct.unpack_from("<I", base_raw, 0x48)[0]
        r1_id = struct.unpack_from("<I", base_raw, 0x48 + 0x54)[0]
        if r0_id != 1 or r1_id != 3:
            raise RuntimeError(f"Unexpected GA102 volt-rail layout (rail0={r0_id}, rail1={r1_id}, expected 1 & 3); refusing write")
        b = ctypes.create_string_buffer(base_raw, SAFE_BUF_SZ)
        struct.pack_into("<II", b, 0, 0x00010AC8, 0x3)
        b[8] = 0
        struct.pack_into("<I", b, 0x48, 1)  # Rail 0 = NVVDD
        struct.pack_into("<6i", b, 0x4C, rel_uv, alt_uv, ov_uv, 0, 0, 0)
        struct.pack_into("<I", b, 0x48 + 0x54, 3)  # Rail 1 = MSVDD strictly stock [0]*6!
        struct.pack_into("<6i", b, 0x4C + 0x54, 0, 0, 0, 0, 0, 0)

        rc = self._f_vctl_set(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"VoltVoltRailsSetControl({target_uv/1000:.2f} mV) failed rc={rc}")
        st = self.get_volt_status()
        if abs(st["NVVDD"]["max_mv"] - target_uv / 1000.0) > 0.05:
            raise RuntimeError(f"NVVDD readback mismatch: expected {target_uv/1000:.2f} mV, got {st['NVVDD']['max_mv']}")
        if abs(st["MSVDD"]["rel_mv"] - 1081.25) > 0.05:
            raise RuntimeError(f"SAFETY VIOLATION: MSVDD changed unexpectedly: {st['MSVDD']}")
        return st

    # -------------------------------------------------------------------------
    # 4. THERMAL ACOUSTIC TARGET (thermPol[2]: 65..90 C, 0xE9C425A1 -> 0x34C0B13D)
    # -------------------------------------------------------------------------
    def get_therm_target_c(self):
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", b, 0, 0x00010028)
        rc = self._f_th_get(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"ClientThermalPoliciesGetStatus failed rc={rc}")
        val_q8 = struct.unpack_from("<I", b, 0x0C)[0]
        return round(val_q8 / 256.0, 2)

    def set_therm_target_c(self, target_c):
        if target_c < THERM_MIN_C or target_c > THERM_MAX_C:
            raise ValueError(f"Thermal target {target_c} C outside hard-clamped [{THERM_MIN_C}, {THERM_MAX_C}] C")
        b = ctypes.create_string_buffer(SAFE_BUF_SZ)
        struct.pack_into("<I", b, 0, 0x00010028)
        if self._f_th_get(self.gpu, b) != 0:
            raise RuntimeError("ClientThermalPoliciesGetStatus failed")
        struct.pack_into("<I", b, 0x0C, int(round(target_c * 256.0)))
        rc = self._f_th_set(self.gpu, b)
        if rc != 0:
            raise RuntimeError(f"ClientThermalPoliciesSetStatus({target_c} C) failed rc={rc}")
        rb = self.get_therm_target_c()
        if abs(rb - target_c) > 0.05:
            raise RuntimeError(f"Thermal target readback mismatch: set {target_c} C, read {rb} C")
        return rb

    # -------------------------------------------------------------------------
    # FULL SNAPSHOT & UNCONDITIONAL CLEAN STOCK RESTORE
    # -------------------------------------------------------------------------
    def get_full_status(self):
        clks = self.get_clocks()
        xbar_cd = self.get_clkdom_offset(CLKDOM_XBAR_IDX)
        dram_cd = self.get_clkdom_offset(CLKDOM_DRAM_IDX)
        xbar_prop = self.get_xbar_prop_ratio()
        vf = self.get_vf_summary()
        vst = self.get_volt_status()
        _, vct = self.get_volt_control()
        therm_c = self.get_therm_target_c()
        tel = self.get_telemetry()
        ocp = self.get_active_ocp_limits()
        return {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "clocks": clks,
            "clkdom_xbar": xbar_cd,
            "clkdom_dram": dram_cd,
            "clk_prop_xbar_ratio": xbar_prop,
            "client_vf": vf,
            "volt_status": vst,
            "volt_control": vct,
            "therm_target_c": therm_c,
            "telemetry": tel,
            "ocp_limits": ocp,
        }

    def reset_all(self):
        errs = []
        steps = [
            ("XBAR_ratio->0.95x", lambda: self.set_xbar_prop_ratio(XBAR_RATIO_MIN) if self._f_prop_set else None),
            ("XBAR->0",           lambda: self.set_xbar_offset_mhz(0)),
            ("DRAM_dom->0",       lambda: self.reset_dram_clkdom_if_nonzero()),
            ("MCLK_vf->0",        lambda: self.set_mclk_offset_mhz(0)),
            ("NVVDD->stock",      lambda: self.set_nvvdd_target_mv(1081.25, allow_stock_ocp=True)),
            ("thermPol2->83",     lambda: self.set_therm_target_c(STOCK_THERM_C)),
        ]
        for lbl, fn in steps:
            try:
                fn()
            except Exception as exc:
                errs.append(f"{lbl}: {exc}")
        time.sleep(0.15)
        st = self.get_full_status()
        prop_ok = (st["clk_prop_xbar_ratio"] is None) or st["clk_prop_xbar_ratio"]["is_stock"]
        ok = (
            len(errs) == 0
            and prop_ok
            and st["clkdom_xbar"]["freq_khz"] == 0
            and st["clkdom_dram"]["freq_khz"] == 0
            and all(x == 0 for x in st["client_vf"]["mem_deltas_khz"])
            and st["volt_control"]["nvvdd_deltas_uv"] == [0] * 6
            and st["volt_control"]["msvdd_deltas_uv"] == [0] * 6
            and abs(st["volt_status"]["NVVDD"]["max_mv"] - 1081.25) < 0.05
            and abs(st["volt_status"]["MSVDD"]["max_mv"] - 1081.25) < 0.05
            and abs(st["therm_target_c"] - STOCK_THERM_C) < 0.05
        )
        return ok, errs, st


def print_status(st):
    c = st["clocks"]
    t = st["telemetry"]
    vn = st["volt_status"]["NVVDD"]
    vm = st["volt_status"]["MSVDD"]
    vc = st["volt_control"]
    vf = st["client_vf"]
    ocp = st["ocp_limits"]

    def fmt_clk(k):
        d = c[k]
        hw = f" (HW {d['hw_direct_mhz']:.1f})" if d["hw_direct_mhz"] is not None else ""
        return f"{d['prog_mhz']:.1f}/{d['meas_mhz']:.1f}{hw}"

    xp = st.get("clk_prop_xbar_ratio")
    xp_str = f"{xp['ratio']:.4f}x ({xp['raw_hex']})" if xp else "N/A"
    print(f"=== GA102 Silicon Tuner Status ({st['timestamp']}) ===")
    print(f"CLOCKS (prog/meas MHz) : GPC={fmt_clk('GPC')} | XBAR={fmt_clk('XBAR')} | SYS={fmt_clk('SYS')} | VID={fmt_clk('VID')} | DRAM={fmt_clk('DRAM')} | HOST={c['HOST']['prog_mhz']:.0f} | HUB={c['HUB']['prog_mhz']:.0f}")
    print(f"OFFSETS                : XBAR={st['clkdom_xbar']['freq_khz']//1000:+d} MHz (mode={st['clkdom_xbar']['mode']}, ratio={xp_str}) | DRAM_dom={st['clkdom_dram']['freq_khz']//1000:+d} MHz | MCLK_vf={vf['mem_deltas_khz'][-1]//1000:+d} MHz (P0={vf['mem_p0_mhz']:.0f} MHz) | GPC_VF_mono={vf['gpc_monotonic']} (@1.081V={vf['gpc_1081mv_mhz']:.0f}, @1.125V={vf['gpc_1125mv_mhz']:.0f})")
    print(f"NVVDD (Rail 0)         : curr={vn['curr_mv']:.2f} mV | REL={vn['rel_mv']:.2f} ALT={vn['alt_mv']:.2f} OV={vn['ov_mv']:.2f} MAX={vn['max_mv']:.2f} VMIN={vn['vmin_mv']:.2f} | deltas_uV={vc['nvvdd_deltas_uv']}")
    print(f"MSVDD (Rail 1, Stock)  : curr={vm['curr_mv']:.2f} mV | REL={vm['rel_mv']:.2f} ALT={vm['alt_mv']:.2f} OV={vm['ov_mv']:.2f} MAX={vm['max_mv']:.2f} VMIN={vm['vmin_mv']:.2f} | deltas_uV={vc['msvdd_deltas_uv']}")
    print(f"THERMAL                : thermPol[2] target={st['therm_target_c']:.1f} C | Core={t['core_c']:.2f} C | Hotspot={t['hotspot_c']:.2f} C | GDDR6X Tj={t['gddr6x_c']:.2f} C")
    print(f"POWER / CURRENT        : TGP={t['tgp_w']:.2f} W | ConnSum={t['connsum_w']:.2f} W | ch18_NVVDD={t['ch18_nvvdd_w']:.2f} W | ch19_NVVDD={t['ch19_nvvdd_a']:.2f} A | ch20_MSVDD={t['ch20_msvdd_a']:.2f} A | ch5/ch6={t['ch5_conn1_a']:.2f}/{t['ch6_conn2_a']:.2f} A")
    if ocp:
        print(f"VIX STAGE-2 OCP        : {'READY' if ocp['stage2_ocp_ready'] else 'STOCK/NOT-READY'} | TGP max={ocp['row2_tgp_w']['max']:.0f} W | Row13 OCP={ocp['row13_nvvdd_ocp_a']['rated']:.0f}/{ocp['row13_nvvdd_ocp_a']['max']:.0f} A | Row16 NVVDD={ocp['row16_nvvdd_pwr_w']['rated']:.1f}/{ocp['row16_nvvdd_pwr_w']['max']:.0f} W | Row9 ConnCur={ocp['row9_conn1_cur_a']['rated']:.1f}/{ocp['row9_conn1_cur_a']['max']:.1f} A")


def check_watchdog_trip(tel):
    reasons = []
    if tel["core_c"]       >= WD_CORE_C:    reasons.append(f"T_core={tel['core_c']:.1f}>={WD_CORE_C}")
    if tel["hotspot_c"]    >= WD_HOTSPOT_C: reasons.append(f"T_hot={tel['hotspot_c']:.1f}>={WD_HOTSPOT_C}")
    if tel["gddr6x_c"]     >= WD_GDDR6X_C:  reasons.append(f"T_j={tel['gddr6x_c']:.1f}>={WD_GDDR6X_C}")
    if tel["ch20_msvdd_a"] >= WD_MSVDD_A:   reasons.append(f"MSVDD={tel['ch20_msvdd_a']:.1f}A>={WD_MSVDD_A}A")
    if tel["ch19_nvvdd_a"] >= WD_NVVDD_A:   reasons.append(f"NVVDD={tel['ch19_nvvdd_a']:.1f}A>={WD_NVVDD_A}A")
    return reasons


def install_win_console_ctrl_handler(on_event):
    """Register a Win32 kernel32.SetConsoleCtrlHandler callback for safe exit on Ctrl-C/Break/Close/Logoff/Shutdown."""
    if sys.platform != "win32":
        return None
    handler_proto = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetConsoleCtrlHandler.argtypes = [handler_proto, ctypes.c_int]
    k32.SetConsoleCtrlHandler.restype = ctypes.c_int
    cb = handler_proto(on_event)
    if not k32.SetConsoleCtrlHandler(cb, 1):
        return None
    return (k32, cb)


def remove_win_console_ctrl_handler(handle):
    """Unregister a previously installed Win32 console control handler."""
    if not handle:
        return
    k32, cb = handle
    try:
        k32.SetConsoleCtrlHandler(cb, 0)
    except Exception:
        pass


def _safe_print(*args, **kwargs):
    try:
        print(*args, **kwargs)
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(
        description="RTX 3080 Ti FE (GA102) Standalone Pure-NVAPI Silicon Tuner & Watchdog"
    )
    ap.add_argument("--gpu", type=int, default=0, help="Physical GPU index (default 0)")
    ap.add_argument("--status", action="store_true", help="100%% read-only live status & telemetry dump")
    ap.add_argument("--json", action="store_true", help="Output --status as JSON")
    ap.add_argument("--reset", action="store_true", help="Restore XBAR_ratio=0.95x, XBAR=0, MCLK=0, NVVDD=1081.25 mV, thermPol[2]=83 C")
    ap.add_argument("--profile", choices=("daily", "max"), help="Apply verified 'daily' or 'max' profile")
    ap.add_argument("--xbar", type=int, default=None, help=f"XBARCLK offset MHz (hard-clamped {XBAR_MIN_MHZ}..{XBAR_MAX_MHZ})")
    ap.add_argument("--xbar-ratio", type=float, default=None, help=f"Opt-in GPC->XBAR propagation ratio via ClkPropTopRels (hard-clamped {XBAR_RATIO_MIN:.2f}..{XBAR_RATIO_MAX:.2f}; stock 0.95, conservative 1.00)")
    ap.add_argument("--mclk", type=int, default=None, help=f"GDDR6X MCLK offset MHz (hard-clamped {MCLK_MIN_MHZ}..{MCLK_MAX_MHZ})")
    ap.add_argument("--therm", type=float, default=None, help=f"Acoustic temp target C (hard-clamped {THERM_MIN_C:.0f}..{THERM_MAX_C:.0f})")
    ap.add_argument("--nvdd-mv", type=float, default=None, help=f"NVVDD limit mV (hard-clamped {NVVDD_MIN_MV:.0f}..{NVVDD_MAX_MV:.0f}, 6.25 mV steps; MSVDD untouched)")
    ap.add_argument("--allow-stock-ocp", action="store_true", help="Allow >1100 mV NVVDD even if Stage-2 OCP is absent")
    ap.add_argument("--no-watchdog", action="store_true", help="Apply once and exit (run --reset manually when done)")
    ap.add_argument("--poll-sec", type=float, default=0.5, help="Watchdog poll interval in seconds (default 0.5)")
    args = ap.parse_args()

    has_apply = any(x is not None for x in (args.profile, args.xbar, args.xbar_ratio, args.mclk, args.therm, args.nvdd_mv))
    if not (args.status or args.reset or has_apply):
        ap.print_help()
        return 1
    if (args.status and (args.reset or has_apply)) or (args.reset and has_apply):
        print("ERROR: --status, --reset, and apply flags (--profile/--xbar/--xbar-ratio/--mclk/--therm/--nvdd-mv) are mutually exclusive.", file=sys.stderr)
        return 2

    # Validate bounds BEFORE touching NVAPI
    if args.xbar is not None and not (XBAR_MIN_MHZ <= args.xbar <= XBAR_MAX_MHZ):
        print(f"REFUSED: --xbar {args.xbar} outside hard-clamped [{XBAR_MIN_MHZ}, {XBAR_MAX_MHZ}] MHz.", file=sys.stderr)
        return 2
    if args.xbar_ratio is not None and not (XBAR_RATIO_MIN - 1e-6 <= args.xbar_ratio <= XBAR_RATIO_MAX + 1e-6):
        print(f"REFUSED: --xbar-ratio {args.xbar_ratio} outside hard-clamped [{XBAR_RATIO_MIN:.2f}, {XBAR_RATIO_MAX:.2f}] (>=1.08x + +270 MHz TDRs GA102).", file=sys.stderr)
        return 2
    if args.mclk is not None and not (MCLK_MIN_MHZ <= args.mclk <= MCLK_MAX_MHZ):
        print(f"REFUSED: --mclk {args.mclk} outside hard-clamped [{MCLK_MIN_MHZ}, {MCLK_MAX_MHZ}] MHz (EDCC cliff at +1300 MHz).", file=sys.stderr)
        return 2
    if args.therm is not None and not (THERM_MIN_C <= args.therm <= THERM_MAX_C):
        print(f"REFUSED: --therm {args.therm} outside hard-clamped [{THERM_MIN_C}, {THERM_MAX_C}] C.", file=sys.stderr)
        return 2
    if args.nvdd_mv is not None and not (NVVDD_MIN_MV <= args.nvdd_mv <= NVVDD_MAX_MV):
        print(f"REFUSED: --nvdd-mv {args.nvdd_mv} outside hard-clamped [{NVVDD_MIN_MV}, {NVVDD_MAX_MV}] mV.", file=sys.stderr)
        return 2
    if not (0.1 <= args.poll_sec <= 5.0):
        print(f"REFUSED: --poll-sec {args.poll_sec} outside safe watchdog interval [0.1, 5.0] s.", file=sys.stderr)
        return 2

    tuner = GA102SiliconTuner(gpu_index=args.gpu)

    if args.status:
        st = tuner.get_full_status()
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            print_status(st)
        return 0

    if args.reset:
        ok, errs, st = tuner.reset_all()
        print(f"RESET ALL TO STOCK: {'PASS' if ok else 'FAIL'} (errors={errs})")
        print_status(st)
        return 0 if ok else 3

    # Build target configuration from profile + custom overrides
    base_cfg = dict(PROFILES[args.profile]) if args.profile else {}
    target_xbar       = args.xbar       if args.xbar       is not None else base_cfg.get("xbar_mhz")
    target_xbar_ratio = args.xbar_ratio if args.xbar_ratio is not None else base_cfg.get("xbar_ratio")
    target_mclk       = args.mclk       if args.mclk       is not None else base_cfg.get("mclk_mhz")
    target_therm      = args.therm      if args.therm      is not None else base_cfg.get("therm_c")
    target_nvdd       = args.nvdd_mv    if args.nvdd_mv    is not None else base_cfg.get("nvdd_mv")

    # Pre-flight safety checks BEFORE writing any NVAPI state
    pre_tel = tuner.get_telemetry()
    pre_trips = check_watchdog_trip(pre_tel)
    if pre_trips:
        print(f"REFUSED: GPU already outside safe envelope before apply: {', '.join(pre_trips)}", file=sys.stderr)
        return 4
    if target_nvdd is not None and target_nvdd > (STOCK_ALT_UV / 1000.0) and not args.allow_stock_ocp:
        ocp = tuner.get_active_ocp_limits()
        if not ocp or not ocp["stage2_ocp_ready"]:
            print(
                f"REFUSED >1100 mV: Stage-2 VIX OCP (>=500 W TGP & >=300 A Row 13) not active ({ocp}). "
                f"Use --allow-stock-ocp only if intentional.",
                file=sys.stderr,
            )
            return 5

    stop_event = threading.Event()
    done_event = threading.Event()
    restore_lock = threading.Lock()
    nvapi_lock = threading.Lock()
    restored = [False]
    exit_reason = [None]

    def restore_once(quiet=False):
        with restore_lock:
            if restored[0]:
                return True
            restored[0] = True
            try:
                if not quiet:
                    why = f" ({exit_reason[0]})" if exit_reason[0] else ""
                    _safe_print(f"\nRestoring ALL volatile NVAPI knobs to exact stock{why}...", flush=True)
                with nvapi_lock:
                    ok, errs, st = tuner.reset_all()
                if not quiet:
                    _safe_print(f"RESTORE: {'PASS' if ok else 'FAIL'} (errors={errs})", flush=True)
                    try:
                        print_status(st)
                    except OSError:
                        pass
                return ok
            except Exception as exc:
                if not quiet:
                    _safe_print(f"\nRESTORE ERROR: {exc}", file=sys.stderr, flush=True)
                return False
            finally:
                done_event.set()

    def _on_sig(signum, frame):
        exit_reason[0] = f"signal {signum}"
        stop_event.set()

    def _on_console_ctrl(ctrl_type):
        if ctrl_type not in CONSOLE_ALL_EVENTS:
            return 0
        names = {
            CTRL_C_EVENT: "CTRL_C_EVENT",
            CTRL_BREAK_EVENT: "CTRL_BREAK_EVENT",
            CTRL_CLOSE_EVENT: "CTRL_CLOSE_EVENT",
            CTRL_LOGOFF_EVENT: "CTRL_LOGOFF_EVENT",
            CTRL_SHUTDOWN_EVENT: "CTRL_SHUTDOWN_EVENT",
        }
        exit_reason[0] = names.get(ctrl_type, f"CTRL_{ctrl_type}")
        stop_event.set()
        if ctrl_type in CONSOLE_EXIT_EVENTS:
            # Windows terminates the process as soon as HandlerRoutine returns for
            # CTRL_CLOSE / CTRL_LOGOFF / CTRL_SHUTDOWN (~5 s grace window). Wait
            # for the main thread's finally-block reset_all(), or restore directly.
            if not done_event.wait(timeout=3.5):
                restore_once(quiet=True)
        return 1

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _on_sig)
    win_ctrl_handle = install_win_console_ctrl_handler(_on_console_ctrl)

    apply_ok = False
    try:
        print(f"Applying GA102 Silicon Tuner (profile={args.profile or 'custom'}): XBAR={target_xbar} MHz | XBAR_ratio={target_xbar_ratio} | MCLK={target_mclk} MHz | thermPol[2]={target_therm} C | NVVDD={target_nvdd} mV (MSVDD strictly stock 1081.25 mV)")
        with nvapi_lock:
            if target_therm is not None:
                tuner.set_therm_target_c(target_therm)
            if target_xbar is not None:
                tuner.set_xbar_offset_mhz(target_xbar)
            if target_xbar_ratio is not None:
                tuner.set_xbar_prop_ratio(target_xbar_ratio)
            if target_mclk is not None:
                tuner.set_mclk_offset_mhz(target_mclk)
            if target_nvdd is not None:
                tuner.set_nvvdd_target_mv(target_nvdd, allow_stock_ocp=args.allow_stock_ocp)
        apply_ok = True

        with nvapi_lock:
            print_status(tuner.get_full_status())
        if args.no_watchdog:
            print("Applied (--no-watchdog). Run `python ga102_silicon_tuner.py --reset` to restore stock.")
            return 0

        print(
            f"\nWatchdog ACTIVE (poll={args.poll_sec}s | trips: core>={WD_CORE_C}C, hot>={WD_HOTSPOT_C}C, "
            f"Tj>={WD_GDDR6X_C}C, MSVDD>={WD_MSVDD_A}A, NVVDD>={WD_NVVDD_A}A). "
            f"Press Ctrl-C or close window (X) to revert cleanly to stock."
        )
        while not stop_event.wait(args.poll_sec):
            with nvapi_lock:
                tel = tuner.get_telemetry()
            trips = check_watchdog_trip(tel)
            if trips:
                exit_reason[0] = f"WATCHDOG TRIP: {', '.join(trips)}"
                _safe_print(f"\n[WATCHDOG TRIP] {', '.join(trips)} -> AUTO-REVERTING ALL KNOBS TO STOCK!", flush=True)
                return 10
            with nvapi_lock:
                clks = tuner.get_clocks()
            _safe_print(
                f"\r[LIVE] GPC={clks['GPC']['prog_mhz']:6.0f} XBAR={clks['XBAR']['prog_mhz']:6.0f} SYS={clks['SYS']['prog_mhz']:6.0f} DRAM={clks['DRAM']['prog_mhz']:7.0f} | "
                f"V={tel['core_mv'] or 0:6.1f}mV | TGP={tel['tgp_w']:5.1f}W NV={tel['ch19_nvvdd_a']:5.1f}A MS={tel['ch20_msvdd_a']:4.1f}A | "
                f"T={tel['core_c']:4.1f}/{tel['hotspot_c']:4.1f}/{tel['gddr6x_c']:4.1f}C",
                end="",
                flush=True,
            )
    finally:
        if (not args.no_watchdog) or (not apply_ok):
            restore_once(quiet=False)
        else:
            done_event.set()
        remove_win_console_ctrl_handler(win_ctrl_handle)
    return 0


if __name__ == "__main__":
    sys.exit(main())
