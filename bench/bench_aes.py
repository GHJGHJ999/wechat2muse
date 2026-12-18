#!/usr/bin/env python3
"""Micro-benchmark of the media crypto helpers: reference vs buffer-reusing.

Pure CPU and memory, no disk and no network, so the result carries over
between machines far better than an end-to-end number. Peak memory is
measured per variant in its own child process (the OS peak is monotonic,
so variants cannot share a process), as peak RSS minus the baseline of an
interpreter that already holds the input.

    python3 bench_aes.py [--mb 32] [-n 7]

The REFERENCE functions below are the original implementation, kept
verbatim; ilink.py's helpers must produce byte-identical results (the
test-suite checks that on a size matrix) and be faster.
"""
import argparse
import hashlib
import os
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402
from cryptography.hazmat.primitives.padding import PKCS7  # noqa: E402


def reference_encrypt(data, key):
    padder = PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def reference_decrypt(ciphertext, key):
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def best_ms(fn, n):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1000)
    return statistics.median(ts), min(ts)


def peak_rss_mb():
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except ImportError:  # Windows: peak working set
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC),
                                               wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.PeakWorkingSetSize / (1024.0 * 1024.0)


def variants(ilink, data, key, ct):
    return {
        "encrypt reference": lambda: reference_encrypt(data, key),
        "encrypt ilink (bytes)": lambda: ilink._aes_ecb_encrypt(data, key),
        "encrypt ilink (buffer)": lambda: ilink._aes_ecb_encrypt_buf(data, key),
        "decrypt reference": lambda: reference_decrypt(ct, key),
        "decrypt ilink (bytes)": lambda: ilink._aes_ecb_decrypt(ct, key),
        "decrypt ilink (buffer)": lambda: ilink._aes_ecb_decrypt_buf(ct, key),
    }


def child(name, workdir):
    """Load ONLY the input this variant needs (one copy of it), take the
    peak as the baseline, run the operation once, report the growth."""
    import ilink
    key = open(os.path.join(workdir, "key.bin"), "rb").read()
    which = "data.bin" if name.startswith("encrypt") else "ct.bin"
    payload = open(os.path.join(workdir, which), "rb").read()
    fns = variants(ilink, payload, key, payload)
    base = peak_rss_mb()
    fns[name]()
    print(f"{peak_rss_mb() - base:.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mb", type=int, default=32)
    ap.add_argument("-n", type=int, default=7)
    ap.add_argument("--child", help=argparse.SUPPRESS)
    ap.add_argument("--workdir", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        return child(a.child, a.workdir)

    import tempfile
    import ilink  # the implementation under test
    data = os.urandom(a.mb * 1024 * 1024)
    key = os.urandom(16)
    ct = reference_encrypt(data, key)
    assert bytes(ilink._aes_ecb_encrypt(data, key)) == ct
    assert bytes(ilink._aes_ecb_decrypt(ct, key)) == data
    workdir = tempfile.mkdtemp(prefix="bench-aes-")
    for fname, blob in (("data.bin", data), ("ct.bin", ct), ("key.bin", key)):
        with open(os.path.join(workdir, fname), "wb") as f:
            f.write(blob)
    print(f"payload {a.mb} MiB, cryptography "
          f"{__import__('cryptography').__version__}, n={a.n}")
    print(f"  {'variant':24s} {'median ms':>10s} {'min ms':>8s} {'speedup':>8s} "
          f"{'peak extra MiB':>15s}")
    base = {}
    for name, fn in variants(ilink, data, key, ct).items():
        med, mn = best_ms(fn, a.n)
        kind = name.split()[0]
        base.setdefault(kind, med)
        rss = subprocess.run([sys.executable, __file__, "--child", name,
                              "--workdir", workdir],
                             capture_output=True, text=True, env=os.environ).stdout.strip()
        print(f"  {name:24s} {med:10.1f} {mn:8.1f} {base[kind] / med:7.2f}x {rss:>15s}")
    import shutil
    shutil.rmtree(workdir, ignore_errors=True)

    def serial():
        hashlib.md5(data).hexdigest()
        ilink._aes_ecb_encrypt_buf(data, key)

    def parallel():
        ilink._encrypt_and_md5(data, key)

    s_med, _ = best_ms(serial, a.n)
    p_med, _ = best_ms(parallel, a.n)
    print(f"  {'md5 then encrypt':24s} {s_med:10.1f}")
    print(f"  {'md5 || encrypt':24s} {p_med:10.1f} {'':8s} {s_med / p_med:7.2f}x")


if __name__ == "__main__":
    main()
