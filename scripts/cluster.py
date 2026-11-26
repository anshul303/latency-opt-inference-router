"""Run the worker fleet from one machine.

  uv run python scripts/cluster.py status            # reachable? worker up? models, slots, memory
  uv run python scripts/cluster.py sync [node...]    # push this repo's HEAD to remote nodes
  uv run python scripts/cluster.py up [node...]      # start workers, wait until ready
  uv run python scripts/cluster.py down [node...]    # stop workers (llama-servers die with them)
  uv run python scripts/cluster.py profile NODE MODEL...   # sweet-spot profile on NODE, copied back
  uv run python scripts/cluster.py workers           # --worker flags for the router / benchmarks

Machines are listed in config/cluster.json (see config/cluster.example.json).
Everything runs over plain ssh; nothing is installed or changed outside each
node's `dir` (and its env file's locations).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import grpc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from infer_router.gen import inference_pb2 as pb  # noqa: E402
from infer_router.gen import inference_pb2_grpc as pb_grpc  # noqa: E402


def nodes(names: list[str]) -> list[dict]:
    path = ROOT / "config/cluster.json"
    if not path.exists():
        sys.exit("no config/cluster.json; copy config/cluster.example.json and edit it")
    all_ = json.loads(path.read_text())["nodes"]
    if not names:
        return all_
    by = {n["name"]: n for n in all_}
    missing = [x for x in names if x not in by]
    if missing:
        sys.exit(f"unknown node(s) {missing}; have {list(by)}")
    return [by[x] for x in names]


def sh(n: dict, script: str, timeout: float = 60, stdin: bytes | None = None,
       check: bool = False, capture: bool = True) -> subprocess.CompletedProcess:
    """Run a bash snippet on the node (locally if ssh is null), in its dir, with its env."""
    prefix = f"cd {n['dir']} && " + (f"source {n['env']} && " if n.get("env") else "")
    full = prefix + script
    cmd = (["bash", "-lc", full] if not n.get("ssh") else
           ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", n["ssh"], full])
    # capture=False for launching background processes: a captured pipe would be
    # inherited by the worker and keep this call waiting until the worker exits.
    out = subprocess.PIPE if capture else subprocess.DEVNULL
    return subprocess.run(cmd, input=stdin, stdout=out, stderr=out, timeout=timeout, check=check)


def addr(n: dict) -> str:
    return f"{n['host']}:{n['port']}"


def worker_status(n: dict, timeout: float = 3) -> pb.NodeStatus | None:
    try:
        with grpc.insecure_channel(addr(n)) as ch:
            return pb_grpc.WorkerStub(ch).GetStatus(pb.StatusRequest(), timeout=timeout)
    except grpc.RpcError:
        return None


def cmd_status(ns: list[dict]) -> None:
    for n in ns:
        st = worker_status(n)
        if st:
            gib = 2**30
            models = ", ".join(f"{m.model}@{m.parallel} {m.state} a{m.active}/q{m.queued}"
                               for m in st.models)
            print(f"{n['name']:9} UP   {addr(n):22} {st.accelerator[:34]:34} "
                  f"mem {st.vram_used_bytes / gib:.1f}/{st.vram_total_bytes / gib:.1f} GiB | {models}")
            continue
        try:
            r = sh(n, "pgrep -f '[b]in/infer-worker' >/dev/null && echo running || echo stopped; "
                      "(pmset -g batt 2>/dev/null | tail -1) || true", timeout=15)
            state = r.stdout.decode().strip().replace("\n", " | ") or r.stderr.decode().strip()[:80]
        except subprocess.TimeoutExpired:
            state = "ssh timed out (asleep / offline?)"
        print(f"{n['name']:9} DOWN {addr(n):22} {state}")


def cmd_sync(ns: list[dict]) -> None:
    archive = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT,
                             capture_output=True, check=True).stdout
    for n in ns:
        if not n.get("ssh"):
            continue
        r = sh(n, "tar -x", stdin=archive, timeout=300)
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True).stdout.strip()
        print(f"{n['name']}: {'synced ' + head if r.returncode == 0 else r.stderr.decode()[:200]}")


def cmd_up(ns: list[dict]) -> None:
    for n in ns:
        if worker_status(n):
            print(f"{n['name']}: already up")
            continue
        args = ["uv", "run", "infer-worker", "--node-id", n["name"],
                "--host", n["host"], "--port", str(n["port"])]
        if n.get("profile"):
            args += ["--profile", n["profile"]]
        for m in n["models"]:
            args += ["--model", m]
        run = " ".join(shlex.quote(x) for x in args)
        if n.get("keep_awake"):
            run = "caffeinate -i " + run  # macOS: no idle sleep while the worker runs
        # nohup + </dev/null: the worker must outlive this ssh session.
        sh(n, f"nohup {run} > worker.log 2>&1 < /dev/null &", timeout=30, check=True,
           capture=False)
        t0 = time.time()
        while time.time() - t0 < 300:
            if worker_status(n):
                print(f"{n['name']}: up on {addr(n)} in {time.time() - t0:.0f}s")
                break
            log = sh(n, "tail -3 worker.log", timeout=15).stdout.decode()
            if "Traceback" in log or "Error" in log:
                print(f"{n['name']}: FAILED\n{log}")
                break
            time.sleep(2)
        else:
            print(f"{n['name']}: not up after 300s; see {n['dir']}/worker.log")


def cmd_down(ns: list[dict]) -> None:
    for n in ns:
        # "[b]in/..." so pkill doesn't match the shell running it (see CLAUDE.md).
        r = sh(n, "pkill -TERM -f '[b]in/infer-worker' && echo stopped || echo 'not running'",
               timeout=20)
        print(f"{n['name']}: {r.stdout.decode().strip() or r.stderr.decode().strip()[:120]}")


def cmd_profile(n: dict, models: list[str]) -> None:
    cmd_down([n])  # profiling needs the accelerator to itself
    time.sleep(3)
    r = sh(n, f"uv run python bench/profile_node.py --node-id {shlex.quote(n['name'])} "
              f"--models {' '.join(map(shlex.quote, models))} 2>&1 | grep -v '^20'", timeout=3600)
    print(r.stdout.decode())
    if n.get("ssh"):
        dest = ROOT / f"config/profiles/{n['name']}.json"
        subprocess.run(["scp", "-q", f"{n['ssh']}:{n['dir']}/config/profiles/{n['name']}.json",
                        str(dest)], check=True)
        print(f"copied -> {dest.relative_to(ROOT)} (commit it, then `sync`)")


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, rest = sys.argv[1], sys.argv[2:]
    if cmd == "status":
        cmd_status(nodes(rest))
    elif cmd == "sync":
        cmd_sync(nodes(rest))
    elif cmd == "up":
        cmd_up(nodes(rest))
    elif cmd == "down":
        cmd_down(nodes(rest))
    elif cmd == "profile":
        cmd_profile(nodes(rest[:1])[0], rest[1:])
    elif cmd == "workers":
        print(" ".join(f"--worker {addr(n)}" for n in nodes(rest)))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
