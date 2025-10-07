#!/usr/bin/env python3
"""
stressbox.py — simple CPU / memory / disk stressor for monitoring tools like Netdata.

Usage examples:
  # Max out all CPU cores and allocate ~512 MB for 5 minutes:
  ./stressbox.py --duration 300 --mem-mb 512

  # Use all cores, 2 GB RAM, and ~50 MB/s disk writes to /tmp for 2 minutes:
  ./stressbox.py -d 120 -m 2048 --disk-mb-s 50 --disk-dir /tmp

  # Only CPU for 60s:
  ./stressbox.py -d 60 --no-mem --no-disk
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
    """Read MemAvailable from /proc/meminfo (Linux) in MB."""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    kb = int(parts[1])
                    return kb // 1024
    except Exception:
        pass
    return 0  # fallback if not available

def human_mb(n):
    return f"{n:,} MB"

# ---------- workers ----------
def cpu_worker(stop_evt: mp.Event):
    # Tight floating-point loop with a bit of branchy work to defeat simple optimization
    x = random.random()
    while not stop_evt.is_set():
        # a little math
        x = math.sin(x) * math.cos(x) + math.sqrt(abs(x) + 1e-9)
        # some branching to keep things busy
        if x > 1.5:
            x /= 2.0
        elif x < 0.5:
            x += 0.1234567
        # keep loop hot
        _ = x * x

def mem_worker(stop_evt: mp.Event, megabytes: int, touch_period: float = 0.5):
    # Allocate requested memory, then touch all pages periodically to keep them “hot”
    size = megabytes * 1024 * 1024
    try:
        buf = bytearray(size)
    except MemoryError:
        print("[mem] MemoryError: could not allocate requested memory.", file=sys.stderr)
        return
    # Write once to ensure allocation is committed
    step = 4096  # page size
    for i in range(0, size, step):
        buf[i] = (i // step) % 251

    # Periodically walk the buffer to dirty pages
    while not stop_evt.is_set():
        # touch a chunked stride to create steady pressure
        for i in range(0, size, 64 * 1024):
            buf[i] = (buf[i] + 1) & 0xFF
            if stop_evt.is_set():
                break
        time.sleep(touch_period)

def disk_worker(stop_evt: mp.Event, mb_per_sec: int, target_dir: str):
    """
    Sustained sequential writes at ~mb_per_sec to a temp file, fsyncing periodically.
    Removes the file on exit.
    """
    block = 4 * 1024 * 1024  # 4 MiB
    blocks_per_sec = max(1, mb_per_sec // 4)
    interval = 1.0
    path = None
    try:
        os.makedirs(target_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="stressbox_", suffix=".bin", dir=target_dir)
        with os.fdopen(fd, "wb", buffering=0) as f:
            data = os.urandom(block)  # reuse same block to avoid CPU cost
            t_next = time.time()
            while not stop_evt.is_set():
                t_start = time.time()
                wrote = 0
                for _ in range(blocks_per_sec):
                    f.write(data)
                    wrote += block
                    if stop_evt.is_set():
                        break
                os.fsync(f.fileno())
                # pace to roughly mb_per_sec
                t_next += interval
                sleep_for = t_next - time.time()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                # small feedback print every ~5s
                if int(t_start) % 5 == 0:
                    pass
    except Exception as e:
        print(f"[disk] Error: {e}", file=sys.stderr)
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

# ---------- main ----------
def parse_args():
    parser = argparse.ArgumentParser(description="CPU/MEM/DISK stress generator for Netdata testing.")
    parser.add_argument("-d", "--duration", type=int, default=300, help="Duration to run (seconds). Default: 300")
    parser.add_argument("-c", "--cpu-workers", type=int, default=os.cpu_count() or 1,
                        help="Number of CPU workers (default: number of CPUs)")
    parser.add_argument("-m", "--mem-mb", type=int, default=512, help="Megabytes of RAM to allocate (default: 512)")
    parser.add_argument("--disk-mb-s", type=int, default=0, help="Sustained disk write rate in MB/s (default: 0 = off)")
    parser.add_argument("--disk-dir", type=str, default="/tmp", help="Directory for disk writes (default: /tmp)")
    parser.add_argument("--no-cpu", action="store_true", help="Disable CPU stress")
    parser.add_argument("--no-mem", action="store_true", help="Disable memory stress")
    parser.add_argument("--no-disk", action="store_true", help="Disable disk stress")
    parser.add_argument("--unsafe-no-guard", action="store_true",
                        help="Skip safety check that prevents allocating most of available RAM")
    return parser.parse_args()

def main():
    args = parse_args()

    # Safety guard for memory: don't allow >80% of MemAvailable unless user overrides.
    if not args.no_mem and not args.unsafe_no_guard:
        avail_mb = read_mem_available_mb()
        if avail_mb > 0:
            max_safe = int(avail_mb * 0.8)
            if args.mem_mb > max_safe:
                print(f"[guard] Requested {human_mb(args.mem_mb)} but only ~{human_mb(avail_mb)} is available.")
                print(f"[guard] Capping memory to {human_mb(max_safe)} (80%% of MemAvailable). "
                      f"Use --unsafe-no-guard to override.")
                args.mem_mb = max_safe
        else:
            print("[guard] Could not read MemAvailable; proceeding without cap.", file=sys.stderr)

    stop_evt = mp.Event()
    procs = []

    def shutdown(signum=None, frame=None):
        print("\n[main] Stopping…")
        stop_evt.set()

    # Handle Ctrl-C and TERM gracefully
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # Start workers
    if not args.no_cpu:
        for _ in range(args.cpu_workers):
            p = mp.Process(target=cpu_worker, args=(stop_evt,), daemon=True)
            procs.append(p)
            p.start()

    if not args.no_mem and args.mem_mb > 0:
        p = mp.Process(target=mem_worker, args=(stop_evt, args.mem_mb), daemon=True)
        procs.append(p)
        p.start()

    if not args.no_disk and args.disk_mb_s > 0:
        p = mp.Process(target=disk_worker, args=(stop_evt, args.disk_mb_s, args.disk_dir), daemon=True)
        procs.append(p)
        p.start()

    # Status line
    cpu_status = "CPU x{}".format(args.cpu_workers) if not args.no_cpu else "CPU OFF"
    mem_status = "{}".format(human_mb(args.mem_mb)) if not args.no_mem else "MEM OFF"
    disk_status = "{} MB/s -> {}".format(args.disk_mb_s, args.disk_dir) if (not args.no_disk and args.disk_mb_s > 0) else "DISK OFF"
    print(f"[main] Running for {args.duration}s | {cpu_status} | MEM {mem_status} | DISK {disk_status}")
    print("[main] Press Ctrl-C to stop early.")

    # Wait for duration or until stop event is set
    t_end = time.time() + args.duration
    try:
        while time.time() < t_end and not stop_evt.is_set():
            time.sleep(0.5)
    finally:
        shutdown()
        for p in procs:
            p.join(timeout=3)
        # Ensure any leftover children are terminated
        for p in procs:
            if p.is_alive():
                p.terminate()
        print("[main] Done.")

if __name__ == "__main__":
    main()
