"""Reads scanned PDF pages in a locked-down process. Started by src/pdf_ocr.py.

A PDF can be built to attack the program that opens it, so this process gives
up everything it doesn't need before it touches the file: no network, no
starting programs, no writing files, and no reading outside the OCR library and
its language data. If it can't prove that worked, it exits without parsing.

stdin   the PDF
argv    JSON: {"pages": [1, 3], "tessdata": dir, "canary": path, "port": n}
stdout  one JSON object per line: {"ready": true}, {"page": 1, "text": "..."},
        or {"error": "..."}

Never import Cerberus modules here. JSON only: the parent must not unpickle
anything a hostile file could have shaped (LiteParse's own worker pool does).
"""

import ctypes
import errno
import json
import os
import socket
import struct
import sys

LIMIT_MEMORY = 3 * 1024 ** 3
LIMIT_CPU_S = 300


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def limit_resources():
    import resource
    for name, value in (
        ("RLIMIT_CORE", 0), ("RLIMIT_FSIZE", 0), ("RLIMIT_CPU", LIMIT_CPU_S),
        ("RLIMIT_NOFILE", 256), ("RLIMIT_AS", LIMIT_MEMORY),
    ):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (ValueError, OSError):
            pass  # macOS has no working RLIMIT_AS; the parent's timeout remains


# ── Linux: Landlock for files, seccomp for everything else ──────────────────

def _syscall(libc, *args):
    result = libc.syscall(*args)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def _no_new_privs(libc):
    """Both walls need this when Cerberus isn't running as root."""
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "no_new_privs")


def landlock(readable):
    """Allow reading the given directories and nothing else on disk."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    create, add, restrict = 444, 445, 446
    abi = _syscall(libc, create, None, ctypes.c_size_t(0), 1)
    # Filesystem rights each ABI version knows about.
    handled = (1 << 13) - 1
    if abi >= 2:
        handled |= 1 << 13  # refer
    if abi >= 3:
        handled |= 1 << 14  # truncate
    if abi >= 5:
        handled |= 1 << 15  # ioctl on devices
    attr = struct.pack("Q", handled)
    ruleset = _syscall(libc, create, attr, ctypes.c_size_t(len(attr)), 0)
    read_file, read_dir = 1 << 2, 1 << 3
    for path in readable:
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            continue
        rights = read_file | read_dir if os.path.isdir(path) else read_file
        rule = struct.pack("=Qi", rights, fd)
        _syscall(libc, add, ruleset, 1, rule, 0)
        os.close(fd)
    _no_new_privs(libc)
    _syscall(libc, restrict, ruleset, 0)
    os.close(ruleset)


# Numbers per architecture: (audit id, blocked calls).
_SECCOMP = {
    "x86_64": (0xC000003E, {
        "socket": 41, "connect": 42, "fork": 57, "vfork": 58,
        "execve": 59, "ptrace": 101, "kill": 62, "tkill": 200, "tgkill": 234,
        "execveat": 322, "process_vm_readv": 310, "process_vm_writev": 311,
        "bpf": 321, "userfaultfd": 323, "io_uring_setup": 425, "pidfd_open": 434,
        "pidfd_getfd": 438, "unshare": 272, "setns": 308, "mount": 165,
        "keyctl": 250, "perf_event_open": 298, "init_module": 175,
    }),
    "aarch64": (0xC00000B7, {
        "socket": 198, "connect": 203, "execve": 221,
        "ptrace": 117, "kill": 129, "tkill": 130, "tgkill": 131, "execveat": 281,
        "process_vm_readv": 270, "process_vm_writev": 271, "bpf": 280,
        "userfaultfd": 282, "io_uring_setup": 425, "pidfd_open": 434,
        "pidfd_getfd": 438, "unshare": 97, "setns": 268, "mount": 40,
        "keyctl": 219, "perf_event_open": 241, "init_module": 105,
    }),
}


def seccomp():
    """Make network, process and kernel calls fail with EPERM."""
    machine = os.uname().machine
    if machine not in _SECCOMP:
        raise OSError(errno.ENOSYS, f"no syscall filter for {machine}")
    audit, calls = _SECCOMP[machine]
    numbers = sorted(calls.values())

    def op(code, jt, jf, k):
        return struct.pack("HBBI", code, jt, jf, k)

    load, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    allow, deny, kill = 0x7FFF0000, 0x00050000 | errno.EPERM, 0x80000000
    program = [
        op(load, 0, 0, 4), op(jeq, 1, 0, audit), op(ret, 0, 0, kill),
        op(load, 0, 0, 0),
        op(jge, 0, 1, 0x40000000), op(ret, 0, 0, kill),  # x32 aliases on x86_64
    ]
    for i, number in enumerate(numbers):
        program.append(op(jeq, len(numbers) - i, 0, number))
    program += [op(ret, 0, 0, allow), op(ret, 0, 0, deny)]
    code = b"".join(program)

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_char_p)]

    libc = ctypes.CDLL(None, use_errno=True)
    _no_new_privs(libc)
    # Thread sync matters: the OCR library may already have started threads.
    if libc.syscall(317 if machine == "x86_64" else 277, 1, 1,
                    ctypes.byref(Program(len(program), code))):
        raise OSError(ctypes.get_errno(), "seccomp")


# ── Proof ────────────────────────────────────────────────────────────────────

def _denied(action):
    try:
        action()
    except OSError as exc:
        return exc.errno in (errno.EPERM, errno.EACCES)
    return False


def confined(canary, port):
    """True when a file outside, the network and new programs are all refused.

    The canary exists and the port is listening, so any other error, or
    success, means the walls aren't up.
    """
    def read():
        with open(canary, "rb"):
            pass

    def connect():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(("127.0.0.1", port))

    def spawn():
        # If this ever works it replaces this process, so no "ready" is sent.
        os.execv("/bin/ls", ["/bin/ls", "/dev/null"])

    def write():
        fd = os.open(canary + ".new", os.O_CREAT | os.O_WRONLY)
        os.close(fd)

    return all(_denied(step) for step in (read, connect, spawn, write))


def main():
    job = json.loads(sys.argv[1])
    limit_resources()
    # Load all code first. After this only language data is read from disk.
    import liteparse
    from liteparse import _liteparse  # noqa: F401
    from liteparse import parser, types  # noqa: F401
    settings = dict(
        ocr_enabled=True, ocr_language="eng", tessdata_path=job["tessdata"],
        ocr_backend="tesseract", num_workers=1, quiet=True, image_mode="off",
        extract_images=False,
    )
    data = sys.stdin.buffer.read()

    if sys.platform.startswith("linux"):
        landlock([job["tessdata"], os.path.dirname(liteparse.__file__),
                  "/dev/null", "/dev/urandom", "/proc/self", "/proc/cpuinfo", "/proc/meminfo",
                  "/sys/devices/system/cpu", "/sys/fs/cgroup"])
        seccomp()
    # On macOS the parent starts this process inside sandbox-exec.
    if not confined(job["canary"], job["port"]):
        send({"error": "not confined"})
        return 3
    send({"ready": True})

    for number in job["pages"]:
        try:
            result = liteparse.LiteParse(target_pages=str(number), **settings).parse(data)
            send({"page": number, "text": result.text})
        except Exception as exc:
            send({"page": number, "text": "", "error": type(exc).__name__})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        send({"error": f"{type(exc).__name__}: {exc}"[:300]})
        sys.exit(1)
