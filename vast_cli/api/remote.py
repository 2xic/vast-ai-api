import fnmatch
import functools
import hashlib
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import time

logger = logging.getLogger("vast_cli")

IGNORE_FILE = os.environ.get("VAST_IGNORE_FILE", ".vastignore")


@functools.cache
def push_excludes(root="."):
    pats = os.environ.get("VAST_PUSH_EXCLUDE", "").split(",")
    try:
        with open(os.path.join(root, IGNORE_FILE)) as fh:
            pats += [line.partition("#")[0] for line in fh]
    except OSError:
        pass
    return tuple(p.strip().rstrip("/") for p in pats if p.strip().rstrip("/"))


def excluded(name, root="."):
    parts = name.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    for pat in push_excludes(root):
        targets = prefixes if "/" in pat else parts
        if any(fnmatch.fnmatch(t, pat) for t in targets):
            return True
    return False


SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=accept-new",
    "-o",
    "LogLevel=ERROR",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
]


def git_files(local_dir):
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                local_dir,
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            check=True,
        ).stdout
    except Exception:
        return None
    return [f for f in out.decode().split("\0") if f]


def addr(inst, direct=False):
    d = inst.get("ssh_direct") if direct else None
    if d:
        return d["host"], d["port"]
    return inst.get("ssh_host"), inst.get("ssh_port")


def _addr_candidates(inst):
    out = []
    for direct in (True, False):
        cand = addr(inst, direct)
        if cand[0] and cand[1] and cand not in out:
            out.append(cand)
    return out


def _mux_dir():
    path = os.path.join(tempfile.gettempdir(), f"vast-ssh-{os.getuid()}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _known_hosts(inst):
    path = os.path.expanduser("~/.cache/vast/known_hosts")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return os.path.join(path, str(inst["id"]))


def _mux_opts(inst, host, port):
    key = hashlib.sha256(f"{inst['id']}@{host}:{port}".encode()).hexdigest()[:8]
    sock = os.path.join(_mux_dir(), f"{inst['id']}-{key}")
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={sock}",
        "-o",
        "ControlPersist=120",
    ]


def _argv(inst, host, port, ssh_args=(), mux=True):
    if not host or not port:
        raise RuntimeError(f"instance {inst['id']} has no ssh address yet")
    return [
        "ssh",
        *SSH_OPTS,
        "-o",
        f"UserKnownHostsFile={_known_hosts(inst)}",
        *(_mux_opts(inst, host, port) if mux else ["-o", "ControlPath=none"]),
        "-p",
        str(port),
        f"root@{host}",
        *ssh_args,
    ]


def base(inst, mux=True):
    host, port = inst.get("ssh_addr") or addr(inst)
    return _argv(inst, host, port, mux=mux)


def ssh_argv(inst, ssh_args=(), direct=False):
    return _argv(inst, *addr(inst, direct), ssh_args)


def shell(inst, cmd, tty=False):
    if not inst.get("ssh_addr"):
        run_any(inst, "true", timeout=30)
    cmd_ssh, *rest = base(inst)
    opts = ["-t"] if tty else []
    return subprocess.call([cmd_ssh, *opts, *rest, cmd])


def _run_at(argv, cmd, timeout, text=True):
    try:
        p = subprocess.run(
            [*argv, cmd],
            capture_output=True,
            text=text,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "" if text else b"", "timed out"
    return p.returncode, p.stdout, p.stderr


def run(inst, cmd, timeout=None, text=True):
    return _run_at(base(inst), cmd, timeout, text)


def run_any(inst, cmd, timeout=None):
    if inst.get("ssh_addr"):
        return run(inst, cmd, timeout)
    candidates = _addr_candidates(inst)
    if not candidates:
        return run(inst, cmd, timeout)
    for host, port in candidates:
        inst["ssh_addr"] = (host, port)
        out = run(inst, cmd, timeout)
        if out[0] == 0:
            return out
    inst.pop("ssh_addr", None)
    return out


def _probe(inst, host, port, timeout=30):
    try:
        p = subprocess.run(
            [*_argv(inst, host, port), "true"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    err = p.stderr.strip()
    return p.returncode, err.splitlines()[-1] if err else "no stderr"


def wait(inst, timeout=600, poll=5, log=None):
    candidates = _addr_candidates(inst)
    if not candidates:
        raise RuntimeError(f"instance {inst['id']} has no ssh address yet")
    end = time.time() + timeout
    while True:
        tried = []
        for host, port in candidates:
            rc, err = _probe(inst, host, port)
            if rc == 0:
                inst["ssh_addr"] = (host, port)
                return
            tried.append(f"{host}:{port} rc={rc} ({err})")
        report = "; ".join(tried)
        if time.time() > end:
            raise RuntimeError(f"ssh not ready within {timeout}s: {report}")
        if log:
            log(f"ssh not up: {report}")
        time.sleep(poll)


def _draw(done, total):
    pct = min(100, 100 * done // total) if total else 100
    bar = "#" * (pct // 5)
    sys.stderr.write(
        f"\r[push] {bar:<20} {pct:3d}%  {done / 1e6:.1f}/{total / 1e6:.1f} MB"
    )
    sys.stderr.flush()


def _track(stderr, sizes, draw):
    total = sum(sizes.values())
    done = 0
    for raw in stderr:
        name = raw.decode("utf-8", "replace").strip()
        done += sizes.get(name[2:] if name.startswith("./") else name, 0)
        draw(done, total)
    sys.stderr.write("\n")


def _stream_once(inst, tar_src, dest, sizes=None):
    unpack = f"mkdir -p {shlex.quote(dest)} && tar xzf - -C {shlex.quote(dest)}"
    tar = subprocess.Popen(
        ["tar", "czf", "-", *(["-v"] if sizes else []), *tar_src],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if sizes else None,
    )
    try:
        ssh = subprocess.Popen([*base(inst, mux=False), unpack], stdin=tar.stdout)
    finally:
        tar.stdout.close()
    if sizes:
        _track(tar.stderr, sizes, _draw)
    rc = ssh.wait()
    tar.wait()
    return tar.returncode, rc


def _sizes(local, files):
    if files is None:
        files = [
            os.path.relpath(os.path.join(root, f), local)
            for root, _, names in os.walk(local)
            for f in names
        ]
    out = {}
    for f in files:
        try:
            out[f] = os.path.getsize(os.path.join(local, f))
        except OSError:
            out[f] = 0
    return out


def _backoff(attempt, attempts, detail, backoff):
    delay = backoff * 2 ** (attempt - 1)
    logger.warning(
        "[push] attempt %s/%s failed (%s); retrying in %ss",
        attempt,
        attempts,
        detail,
        delay,
    )
    time.sleep(delay)


def _stream(inst, tar_src, dest, sizes=None, *, attempts=5, backoff=5):
    for attempt in range(1, attempts + 1):
        tar_rc, rc = _stream_once(inst, tar_src, dest, sizes)
        if not (tar_rc or rc):
            return
        if rc == 0:
            raise RuntimeError(f"upload failed locally (tar={tar_rc})")
        detail = f"tar={tar_rc} ssh={rc}"
        if attempt == attempts:
            raise RuntimeError(f"upload failed after {attempts} attempts ({detail})")
        _backoff(attempt, attempts, detail, backoff)


def put_bundle(inst, tarball, dest, *, attempts=5, backoff=5):
    tarball = os.path.expanduser(tarball)
    if not os.path.isfile(tarball):
        raise RuntimeError(f"put_bundle: {tarball} not found")
    q = shlex.quote(dest)
    unpack = f"mkdir -p {q} && tar xzf - -C {q}"
    for attempt in range(1, attempts + 1):
        with open(tarball, "rb") as fh:
            rc = subprocess.call([*base(inst, mux=False), unpack], stdin=fh)
        if rc == 0:
            return
        if attempt == attempts:
            raise RuntimeError(
                f"bundle upload failed after {attempts} attempts (rc={rc})"
            )
        _backoff(attempt, attempts, f"rc={rc}", backoff)


def put(inst, local, dest, files=None):
    local = os.path.expanduser(local)
    if not os.path.exists(local):
        raise RuntimeError(f"put: {local} not found")
    if files is not None:
        files = [f for f in files if not excluded(f)]
        if not files:
            return
        src = ["-C", local, "--", *files]
        root = local
    elif os.path.isdir(local):
        src = ["-C", local, "."]
        root = local
    else:
        root = os.path.dirname(local) or "."
        files = [os.path.basename(local)]
        src = ["-C", root, files[0]]
    _stream(inst, src, dest, _sizes(root, files) if sys.stderr.isatty() else None)
