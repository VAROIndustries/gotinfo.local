"""Per-adapter GPU usage for every GPU (NVIDIA, Intel/AMD integrated...) without vendor tools.

Adapters (name, vendor, memory sizes, LUID) come from DXGI. Usage comes from the PDH counters
Task Manager reads: 'GPU Engine' utilization per process and engine, and 'GPU Adapter Memory'.
Adapter utilization = busiest engine, summed over processes (Task Manager's method). Pure ctypes.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from collections import defaultdict

VENDORS = {0x10DE: "NVIDIA", 0x8086: "Intel", 0x1002: "AMD", 0x1414: "Microsoft"}


class _GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


class _DESC1(ctypes.Structure):  # DXGI_ADAPTER_DESC1
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", wt.UINT), ("DeviceId", wt.UINT),
                ("SubSysId", wt.UINT), ("Revision", wt.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("LuidLow", wt.DWORD), ("LuidHigh", wt.LONG), ("Flags", wt.UINT)]


_IID_FACTORY1 = _GUID(0x770AAE78, 0xF26F, 0x4DBA, (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))


def _vcall(obj, idx, *argtypes):
    """Fetch COM vtable slot idx of obj as a callable(obj, *args) -> HRESULT."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[idx])


def adapters() -> list[dict]:
    """Hardware GPUs: [{luid, name, vendor, dedicated, shared, integrated}]. Skips software adapters."""
    factory = ctypes.c_void_p()
    if ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(_IID_FACTORY1), ctypes.byref(factory)) < 0:
        return []
    out, i = [], 0
    try:
        while True:
            ad = ctypes.c_void_p()
            # IDXGIFactory1::EnumAdapters1 = slot 12 (IUnknown 3 + IDXGIObject 4 + IDXGIFactory 5)
            if _vcall(factory, 12, wt.UINT, ctypes.POINTER(ctypes.c_void_p))(factory, i, ctypes.byref(ad)) < 0:
                break  # DXGI_ERROR_NOT_FOUND: no more adapters
            d = _DESC1()
            hr = _vcall(ad, 10, ctypes.POINTER(_DESC1))(ad, ctypes.byref(d))  # IDXGIAdapter1::GetDesc1
            _vcall(ad, 2)(ad)  # Release
            i += 1
            if hr < 0 or d.Flags & 2 or d.VendorId == 0x1414:  # DXGI_ADAPTER_FLAG_SOFTWARE / Basic Render
                continue
            luid = f"luid_0x{d.LuidHigh & 0xFFFFFFFF:08x}_0x{d.LuidLow:08x}"
            if any(a["luid"] == luid for a in out):
                continue
            out.append({"luid": luid, "name": d.Description.strip(), "vendor": VENDORS.get(d.VendorId, "GPU"),
                        "dedicated": d.DedicatedVideoMemory, "shared": d.SharedSystemMemory,
                        # ponytail: <1 GiB dedicated = integrated (iGPUs carve a small stub); good enough to pick a memory pool
                        "integrated": d.DedicatedVideoMemory < 2**30})
    finally:
        _vcall(factory, 2)(factory)
    return out


class _FmtItem(ctypes.Structure):  # PDH_FMT_COUNTERVALUE_ITEM_W with the double member of the union
    _fields_ = [("szName", wt.LPWSTR), ("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


assert ctypes.sizeof(_FmtItem) == 24 and _FmtItem.doubleValue.offset == 16

_PDH_FMT_DOUBLE, _PDH_MORE_DATA = 0x200, 0x800007D2


class PdhGpu:
    """read() -> {luid: (util%, dedicated_bytes, shared_bytes)}. util is None until the 2nd read (rate counter)."""

    def __init__(self):
        self.pdh = ctypes.windll.pdh
        self.q = wt.HANDLE()
        if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)):
            raise OSError("PdhOpenQuery failed")
        self.c = {}
        for k, path in (("eng", r"\GPU Engine(*)\Utilization Percentage"),
                        ("ded", r"\GPU Adapter Memory(*)\Dedicated Usage"),
                        ("shr", r"\GPU Adapter Memory(*)\Shared Usage")):
            h = wt.HANDLE()
            if self.pdh.PdhAddEnglishCounterW(self.q, path, None, ctypes.byref(h)):
                raise OSError(f"no counter {path}")
            self.c[k] = h
        self.pdh.PdhCollectQueryData(self.q)
        self.primed = False

    def _array(self, h) -> list[tuple[str, float]]:
        size, n = wt.DWORD(0), wt.DWORD(0)
        st = self.pdh.PdhGetFormattedCounterArrayW(h, _PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(n), None)
        if st & 0xFFFFFFFF != _PDH_MORE_DATA:
            return []
        buf = ctypes.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(h, _PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(n), buf):
            return []
        items = ctypes.cast(buf, ctypes.POINTER(_FmtItem))
        return [(items[i].szName, items[i].doubleValue) for i in range(n.value) if items[i].CStatus in (0, 1)]

    def read(self) -> dict:
        self.pdh.PdhCollectQueryData(self.q)
        eng = self._array(self.c["eng"]) if self.primed else []
        util = adapter_util(eng) if self.primed else {}
        self.primed = True
        mem = defaultdict(lambda: [0.0, 0.0])
        for i, k in ((0, "ded"), (1, "shr")):
            for name, v in self._array(self.c[k]):
                mem["_".join(name.lower().split("_")[:3])][i] += v
        return {luid: (util.get(luid, 0.0) if self.primed and eng else None, d, s) for luid, (d, s) in mem.items()}

    def close(self):
        self.pdh.PdhCloseQuery(self.q)


def adapter_util(engine_samples) -> dict:
    """[('pid_1_luid_0x0_0xA_phys_0_eng_0_engtype_3D', 12.5), ...] -> {'luid_0x0_0xA': busiest engine %}."""
    per_engine = defaultdict(float)
    for name, v in engine_samples:
        p = name.lower().split("_")  # PDH hex is uppercase, DXGI-built luids lowercase; pid, N, luid, 0xH, 0xL, phys, P, eng, E, engtype, T
        if len(p) >= 9:
            per_engine[("_".join(p[2:5]), p[6], p[8])] += v
    out = defaultdict(float)
    for (luid, _phys, _eng), v in per_engine.items():
        out[luid] = max(out[luid], min(v, 100.0))
    return dict(out)


def _selftest():
    s = [("pid_1_luid_0x00000000_0x0000AAAA_phys_0_eng_0_engtype_3D", 30.0),
         ("pid_2_luid_0x00000000_0x0000aaaa_phys_0_eng_0_engtype_3D", 25.0),  # same engine: sums to 55
         ("pid_2_luid_0x00000000_0x0000aaaa_phys_0_eng_3_engtype_Copy", 40.0),
         ("pid_3_luid_0x00000000_0x0000bbbb_phys_0_eng_1_engtype_VideoDecode", 80.0), ("junk", 5.0)]
    assert adapter_util(s) == {"luid_0x00000000_0x0000aaaa": 55.0, "luid_0x00000000_0x0000bbbb": 80.0}
    print("gpuwin selftest ok")


if __name__ == "__main__":
    import time
    _selftest()
    ads = adapters()
    for a in ads:
        print(a)
    g = PdhGpu()
    for _ in range(3):
        time.sleep(1)
        t0 = time.perf_counter()
        r = g.read()
        ms = (time.perf_counter() - t0) * 1000
        print(f"{ms:.0f} ms", {a["vendor"]: r.get(a["luid"]) for a in ads})
