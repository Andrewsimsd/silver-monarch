#!/usr/bin/env python3
"""
stressbox.py — CPU / memory / disk stressor with robust Ctrl-C shutdown.
"""

import argparse
import math
import multiprocessing as mp
import os
import random
import signal
import sys
import tempfile
import time

# ---------- helpers ----------
def read_mem_available_mb() -> int:
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0

def human_mb(n): return f"{n:,} MB"

# ---------- workers ----------
def cpu_worker(stop_evt: mp.Event):
    x = random.random()
    while not stop_evt.is_set():
        x = math.sin(x) * math.cos(x) + math.sqrt(abs(x) + 1e-9)
        if x > 1.5: x *= 0.5
        elif x < 0.5: x += 0.1234567

def mem_worker(stop_evt: mp.Event, megabytes: int, touch_period: float = 0.25):
    size = megabytes * 1024 * 1024
    try:
        buf = bytearray(size)
    except MemoryError:
        print("[mem] MemoryError: could not allocate requested memory.", file=sys.stderr)
        return
    step = 4096
    for i in range(0, size, step):
        buf[i] = (i // step) % 251
    while not stop_evt.is_set():
        # touch every 64 KiB to keep pages hot
        for i in range(0, size, 64 * 1024):
            buf[i] = (buf[i] + 1) & 0xFF
            if stop_evt.is_set():
                break
        # short sleep so we can notice shutdown promptly
        stop_evt.wait(touch_period)

def disk_worker(stop_evt: mp.Event, mb_per_sec: int, target_dir: str):
    block = 4 * 1024 * 1024  # 4 MiB
    blocks_per_sec = max(1, mb_per_sec // 4) if mb_per_sec > 0 else 0
    path = None
    try:
        os.makedirs(target_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="stressbox_", suffix=".bin", dir=target_dir)
        with os.fdopen(fd, "wb", buffering=0) as f:
            data = os.urandom(block)
            next_tick = time.monotonic()
            while not stop_evt.is_set():
                for _ in range(blocks_per_sec):
                    if stop_evt.is_set(): break
                    f.write(data)
                f.flush()
                os.fsync(f.fileno())
                next_tick += 1.0
                # Wait up to 1s, but wake early on shutdown
                remaining = max(0.0, next_tick - time.monotonic())
                stop_evt.wait(remaining)
    except Exception as e:
        print(f"[disk] Error: {e}", file=sys.stderr)
    finally:
        if path and os.path.exists(path):
            try: os.remove(path)
            except Exception: pass

# ---------- shutdown helpers ----------
def terminate_all(procs, stop_evt):
    # Ask nicely
    stop_evt.set()
    deadline = time.monotonic() + 2.0
    for p in procs:
        while p.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
    # Then terminate
    for p in procs:
        if p.is_alive():
            p.terminate()
    for p in procs:
        p.join(timeout=1.0)
    # Last resort: SIGKILL
    for p in procs:
        if p.is_alive():
            try:
                os.kill(p.pid, signal.SIGKILL)
            except Exception:
                pass
            p.join(timeout=0.5)

# ---------- main ----------
def parse_args():
    ap = argparse.ArgumentParser(description="CPU/MEM/DISK stress generator (Ctrl-C friendly).")
    ap.add_argument("-d", "--duration", type=int, default=300, help="Seconds to run (default 300)")
    ap.add_argument("-c", "--cpu-workers", type=int, default=os.cpu_count() or 1,
                    help="CPU workers (default: # of CPUs)")
    ap.add_argument("-m", "--mem-mb", type=int, default=512, help="Megabytes to allocate (default 512)")
    ap.add_argument("--disk-mb-s", type=int, default=0, help="Sustained disk write MB/s (default 0=off)")
    ap.add_argument("--disk-dir", type=str, default="/tmp", help="Directory for disk writes (default /tmp)")
    ap.add_argument("--no-cpu", action="store_true", help="Disable CPU stress")
    ap.add_argument("--no-mem", action="store_true", help="Disable memory stress")
    ap.add_argument("--no-disk", action="store_true", help="Disable disk stress")
    ap.add_argument("--unsafe-no-guard", action="store_true",
                    help="Skip safety cap on MemAvailable (80%% guard)")
    return ap.parse_args()

def main():
    try:
        mp.set_start_method("fork")
    except RuntimeError:
        pass  # already set or non-fork platform

    args = parse_args()

    # Memory safety cap
    if not args.no_mem and not args.unsafe_no_guard:
        avail = read_mem_available_mb()
        if avail > 0:
            cap = max(1, int(avail * 0.8))
            if args.mem_mb > cap:
                print(f"[guard] Capping memory to {human_mb(cap)} (80% of ~{human_mb(avail)} available).")
                args.mem_mb = cap

    stop_evt = mp.Event()
    procs = []

    # Install signal handlers in main process
    def handle_signal(signum, frame):
        print("\n[main] Caught signal, shutting down…")
        terminate_all(procs, stop_evt)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Launch workers
    if not args.no_cpu:
        for _ in range(args.cpu_workers):
            p = mp.Process(target=cpu_worker, args=(stop_evt,))
            p.start(); procs.append(p)

    if not args.no_mem and args.mem_mb > 0:
        p = mp.Process(target=mem_worker, args=(stop_evt, args.mem_mb))
        p.start(); procs.append(p)

    if not args.no_disk and args.disk_mb_s > 0:
        p = mp.Process(target=disk_worker, args=(stop_evt, args.disk_mb_s, args.disk_dir))
        p.start(); procs.append(p)

    cpu_status = f"CPU x{args.cpu_workers}" if not args.no_cpu else "CPU OFF"
    mem_status = f"{human_mb(args.mem_mb)}" if not args.no_mem else "MEM OFF"
    disk_status = f"{args.disk_mb_s} MB/s -> {args.disk_dir}" if (not args.no_disk and args.disk_mb_s > 0) else "DISK OFF"
    print(f"[main] Running for {args.duration}s | {cpu_status} | MEM {mem_status} | DISK {disk_status}")
    print("[main] Press Ctrl-C to stop.")

    # Main wait loop: short sleeps so SIGINT is responsive
    end = time.monotonic() + args.duration
    try:
        while time.monotonic() < end and not stop_evt.is_set():
            time.sleep(0.1)
    except KeyboardInterrupt:
        # Fallback in case signals are overridden
        pass
    finally:
        terminate_all(procs, stop_evt)
        print("[main] Done.")

if __name__ == "__main__":
    main()
