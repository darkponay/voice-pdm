"""A non-blocking, exclusive file lock: one writer of line services at a time (the design notes, 3.11).

The line services use it as line-services.lock beside the database: `cisco-pdm directory-sync
apply` and `restore` hold it for their whole run, the job for each pass, and the web's Start only
probes it (is_taken). Taken means refused at once (LockTaken): nothing here ever waits, so a run
or a pass that finds it taken is refused or skipped, never queued, and the calls may be made from
the event loop.

Why it is built this way:
- On Linux, fcntl.flock(fd, LOCK_EX | LOCK_NB), never lockf or fcntl(F_SETLK). Those are POSIX
  record locks: they belong to the process, a second take in the same process succeeds, and
  closing ANY descriptor of the file drops them all. One probe (open, try, close) in the service
  would then silently release the job's lock, and a command-line run could write during a pass.
  A flock lock belongs to one open file description: another open() of the file, in this process
  or another, is refused while it is held, and closing that other descriptor leaves it held.
- On Windows (the tests), msvcrt.locking(fd, LK_NBLCK, 1) on the first byte. msvcrt locks belong
  to one handle, so they behave the same way; but the Windows suite cannot show the POSIX trap, so
  a Linux-only test checks that a probe from the same process leaves the first holder's lock held.
- Each holder (FileLock) opens the file once and keeps that descriptor until it lets go: release
  unlocks and closes it. The descriptor is not inherited by child processes (os.open's default).
- The file is never written to, and never removed: removing it while it is held would let the
  next holder lock a new file of the same name, and two writers would run together.
- A file left by another user may not be writable: it is opened read-only then (both locks accept
  that), as stalwart/client._locked does. A file that cannot be opened at all raises OSError, and
  so does a system with neither lock: callers fail closed (nothing is sent, Start is refused),
  since "cannot tell" is not "free".
- A probe of a free lock takes it for an instant: a holder trying at that instant is refused as if
  it were taken. That costs at most one skipped pass or one refused run, started again.

stalwart/client._locked is the same idea, but it waits until the lock is free: here a holder lasts
a whole run or pass, so the other side must be told at once.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:  # Linux
    _msvcrt = None

# The new file's mode, before the umask: the file holds nothing, and only Cisco PDM's own user
# (the service and its command line, cli.refuse_root) needs to open it.
FILE_MODE = 0o640


class LockTaken(Exception):
    """The lock is held by another holder: another process, or another descriptor of this one."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is taken by another holder")
        self.path = path


class FileLock:
    """One holder of the exclusive lock on `path`: acquire, then release (or use it as a context
    manager). It keeps one open descriptor from acquire to release, and never a second one."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        """True from a successful acquire until release."""
        return self._fd is not None

    def acquire(self) -> None:
        """Take the lock, or raise LockTaken at once. OSError when the file cannot be opened or
        locked. Taking it again before release is a bug (RuntimeError): one descriptor per holder."""
        if self._fd is not None:
            raise RuntimeError(f"{self.path} is already held by this holder")
        fd = _open(self.path)
        try:
            taken = _try_lock(fd)
        except BaseException:
            os.close(fd)
            raise
        if not taken:
            os.close(fd)
            raise LockTaken(self.path)
        self._fd = fd

    def release(self) -> None:
        """Let go: unlock, then close the descriptor. Nothing happens when it is not held."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            with contextlib.suppress(OSError):  # closing the descriptor lets go of the lock anyway
                _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def is_taken(path: str | os.PathLike[str]) -> bool:
    """The probe: True when another holder has the lock on `path`, False when it is free (it is
    taken for an instant, then let go). It opens its own descriptor and closes it, which never
    releases another holder's lock (see the module's docstring). OSError when it cannot tell."""
    fd = _open(Path(path))
    try:
        if not _try_lock(fd):
            return True
        with contextlib.suppress(OSError):  # the close below lets go of it anyway
            _unlock(fd)
        return False
    finally:
        os.close(fd)


def _open(path: Path) -> int:
    """A new descriptor of the lock file, created when missing; read-only when the file is not
    writable by this user (a lock needs no write)."""
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT, FILE_MODE)
    except PermissionError:
        return os.open(path, os.O_RDONLY)


def _try_lock(fd: int) -> bool:
    """Lock `fd` without waiting: True when taken, False when another holder has it."""
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:  # EWOULDBLOCK: held by another open file description
            return False
        return True
    if _msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)  # msvcrt locks from the current position
        try:
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):  # the byte is locked by another handle
                return False
            raise
        return True
    raise OSError(errno.ENOLCK, "no file lock on this system")


def _unlock(fd: int) -> None:
    """Unlock what _try_lock took on `fd`."""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
    elif _msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
