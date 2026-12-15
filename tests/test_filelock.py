"""The non-blocking file lock (filelock.py): taken means refused at once, released means it can be
taken again, and a probe never lets go of another holder's lock. The first tests run on this
system's own lock (msvcrt on Windows, flock on Linux); fakes then check the calls each system gets
(flock with LOCK_EX | LOCK_NB and never lockf; msvcrt's LK_NBLCK on the first byte); the last test
runs on Linux only, where a POSIX record lock would be dropped by a probe from the same process."""

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ciscopdm import filelock
from ciscopdm.filelock import FileLock, LockTaken, is_taken


@pytest.fixture
def path(tmp_path):
    return tmp_path / "line-services.lock"


def closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return True
    return False


# --- this system's own lock ---------------------------------------------------------------------


def test_taken_then_refused(path):
    first, second = FileLock(path), FileLock(path)
    first.acquire()
    try:
        with pytest.raises(LockTaken) as refused:
            second.acquire()
        assert refused.value.path == path
        assert first.held and not second.held
        with pytest.raises(LockTaken):  # refused again: nothing was left half taken
            second.acquire()
    finally:
        first.release()


def test_released_then_taken_again(path):
    first, second = FileLock(path), FileLock(path)
    first.acquire()
    first.release()
    assert not first.held
    second.acquire()  # the other holder may take it now
    with pytest.raises(LockTaken):
        first.acquire()
    second.release()
    first.acquire()  # and the first one again, with a new descriptor
    assert first.held
    first.release()
    assert path.exists()  # the file is never removed


def test_context_manager_lets_go_also_on_an_error(path):
    with FileLock(path) as lock:
        assert lock.held
        with pytest.raises(LockTaken):
            FileLock(path).acquire()
    assert not lock.held
    with pytest.raises(ZeroDivisionError):
        with FileLock(path):
            1 / 0
    with FileLock(path):  # free again
        pass


def test_refused_context_manager_holds_nothing(path):
    with FileLock(path):
        lock = FileLock(path)
        with pytest.raises(LockTaken):
            with lock:
                pytest.fail("entered without the lock")
        assert not lock.held


def test_one_descriptor_per_holder(path):
    lock = FileLock(path)
    lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            lock.acquire()
        assert lock.held
        assert is_taken(path)
    finally:
        lock.release()
    lock.release()  # letting go twice does nothing
    assert not is_taken(path)


def test_the_probe(path):
    assert not is_taken(path)  # a missing file is created, and found free
    assert path.exists()
    assert not is_taken(path)  # the probe let go of it
    holder = FileLock(path)
    holder.acquire()
    try:
        assert is_taken(path)
        assert is_taken(path)  # the first probe's close did not release the holder's lock
        with pytest.raises(LockTaken):
            FileLock(path).acquire()
        assert holder.held
    finally:
        holder.release()
    assert not is_taken(path)
    with FileLock(path):  # the probes left nothing behind
        pass


def test_cannot_tell_is_not_free(tmp_path):
    missing = tmp_path / "no-such-directory" / "line-services.lock"
    with pytest.raises(OSError):
        is_taken(missing)
    lock = FileLock(missing)
    with pytest.raises(OSError):
        lock.acquire()
    assert not lock.held


def test_a_read_only_file_is_locked_too(path):
    path.touch()
    os.chmod(path, stat.S_IREAD)  # as one left by another user (root ignores it: still a valid test)
    try:
        with FileLock(path) as lock:
            assert lock.held
            assert is_taken(path)
            with pytest.raises(LockTaken):
                FileLock(path).acquire()
        assert not is_taken(path)
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


# --- the calls each system gets -----------------------------------------------------------------


class FakeFcntl:
    """flock as Linux has it, one open file description per descriptor. It has no lockf and no
    fcntl: calling either would fail the test. `fault`, when set, is raised by the next flock call."""

    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def __init__(self):
        self.calls: list[tuple[int, int]] = []
        self.holder: int | None = None
        self.fault: BaseException | None = None

    def flock(self, fd: int, operation: int) -> None:
        os.fstat(fd)  # a real, open descriptor
        self.calls.append((fd, operation))
        if self.fault is not None:
            fault, self.fault = self.fault, None
            raise fault
        if operation == self.LOCK_UN:
            if self.holder == fd:
                self.holder = None
        elif operation == self.LOCK_EX | self.LOCK_NB:
            if self.holder not in (None, fd):
                raise BlockingIOError(errno.EWOULDBLOCK, "Resource temporarily unavailable")
            self.holder = fd
        else:
            raise AssertionError(f"unexpected flock operation {operation}")


class FakeMsvcrt:
    """msvcrt.locking, per handle. `fault`, when set, is raised by the next locking call."""

    LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK = 0, 1, 2, 3, 4

    def __init__(self):
        self.calls: list[tuple[int, int, int]] = []  # (mode, bytes, position)
        self.fds: list[int] = []  # the descriptor of each call
        self.holder: int | None = None
        self.fault: OSError | None = None

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        self.fds.append(fd)
        if self.fault is not None:
            fault, self.fault = self.fault, None
            raise fault
        if mode == self.LK_UNLCK:
            if self.holder == fd:
                self.holder = None
        elif mode == self.LK_NBLCK:
            if self.holder not in (None, fd):
                raise PermissionError(errno.EACCES, "Permission denied")
            self.holder = fd
        else:
            raise AssertionError(f"unexpected locking mode {mode}: it would wait")


def test_flock_non_blocking_and_never_lockf(path, monkeypatch):
    fake = FakeFcntl()
    monkeypatch.setattr(filelock, "_fcntl", fake)
    monkeypatch.setattr(filelock, "_msvcrt", None)
    first, second = FileLock(path), FileLock(path)
    first.acquire()
    fd = first._fd
    assert fake.calls == [(fd, fake.LOCK_EX | fake.LOCK_NB)]
    with pytest.raises(LockTaken):
        second.acquire()
    refused_fd = fake.calls[-1][0]
    assert refused_fd != fd and closed(refused_fd)  # the refused descriptor is not kept
    assert is_taken(path)
    assert fake.holder == fd  # neither the refusal nor the probe let go of it
    first.release()
    assert fake.calls[-1] == (fd, fake.LOCK_UN) and closed(fd)
    assert not is_taken(path)  # free: taken for an instant, then let go
    assert fake.calls[-2][1] == fake.LOCK_EX | fake.LOCK_NB and fake.calls[-1][1] == fake.LOCK_UN
    assert fake.holder is None
    assert {op for _, op in fake.calls} == {fake.LOCK_EX | fake.LOCK_NB, fake.LOCK_UN}


def test_flock_other_errors_are_not_taken(path, monkeypatch):
    """Only EWOULDBLOCK means taken: any other error raises OSError (cannot tell is not free),
    and the descriptor opened for it is closed, as it is when the lock is interrupted."""
    fake = FakeFcntl()
    monkeypatch.setattr(filelock, "_fcntl", fake)
    monkeypatch.setattr(filelock, "_msvcrt", None)
    lock = FileLock(path)
    fake.fault = OSError(errno.ENOLCK, "No locks available")
    with pytest.raises(OSError) as raised:
        lock.acquire()
    assert not isinstance(raised.value, LockTaken) and raised.value.errno == errno.ENOLCK
    assert not lock.held and closed(fake.calls[-1][0])
    fake.fault = OSError(errno.ENOLCK, "No locks available")
    with pytest.raises(OSError):  # the probe cannot tell: not "free"
        is_taken(path)
    assert closed(fake.calls[-1][0])
    fake.fault = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        lock.acquire()
    assert not lock.held and closed(fake.calls[-1][0])
    assert fake.holder is None
    lock.acquire()  # nothing was left behind
    assert lock.held
    lock.release()


def test_msvcrt_non_blocking_on_the_first_byte(path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(filelock, "_fcntl", None)
    monkeypatch.setattr(filelock, "_msvcrt", fake)
    first = FileLock(path)
    first.acquire()
    assert fake.calls == [(fake.LK_NBLCK, 1, 0)]
    with pytest.raises(LockTaken):
        FileLock(path).acquire()
    assert is_taken(path)
    first.release()
    assert fake.calls[-1] == (fake.LK_UNLCK, 1, 0) and fake.holder is None
    assert all(nbytes == 1 and position == 0 for _, nbytes, position in fake.calls)
    assert {mode for mode, _, _ in fake.calls} == {fake.LK_NBLCK, fake.LK_UNLCK}


def test_msvcrt_other_errors_are_not_taken(path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(filelock, "_fcntl", None)
    monkeypatch.setattr(filelock, "_msvcrt", fake)
    fake.fault = OSError(errno.EBADF, "Bad file descriptor")
    lock = FileLock(path)
    with pytest.raises(OSError) as raised:
        lock.acquire()
    assert not isinstance(raised.value, LockTaken) and raised.value.errno == errno.EBADF
    assert not lock.held and closed(fake.fds[-1])
    fake.fault = OSError(errno.EBADF, "Bad file descriptor")
    with pytest.raises(OSError):  # the probe cannot tell: not "free"
        is_taken(path)
    assert closed(fake.fds[-1])
    fake.fault = OSError(errno.EDEADLK, "Resource deadlock avoided")
    with pytest.raises(LockTaken):  # the CRT's other word for a locked byte
        lock.acquire()
    assert not lock.held and closed(fake.fds[-1])


def test_an_unlock_error_still_lets_go(path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(filelock, "_fcntl", None)
    monkeypatch.setattr(filelock, "_msvcrt", fake)
    lock = FileLock(path)
    lock.acquire()
    fd = lock._fd
    fake.fault = OSError(errno.EBADF, "Bad file descriptor")
    lock.release()  # the close lets go of the lock
    assert not lock.held and closed(fd)


def test_no_lock_on_this_system(path, monkeypatch):
    monkeypatch.setattr(filelock, "_fcntl", None)
    monkeypatch.setattr(filelock, "_msvcrt", None)
    lock = FileLock(path)
    with pytest.raises(OSError) as raised:
        lock.acquire()
    assert raised.value.errno == errno.ENOLCK and not lock.held
    with pytest.raises(OSError):
        is_taken(path)


# --- Linux only: the POSIX trap -----------------------------------------------------------------

SRC = Path(filelock.__file__).resolve().parents[1]

# Another process tries the lock and prints what it found.
TRY = """
import sys
from ciscopdm.filelock import FileLock, LockTaken
try:
    FileLock(sys.argv[1]).acquire()
except LockTaken:
    print("taken")
else:
    print("free")
"""


def other_process_finds(path: Path) -> str:
    # No empty entry: one would put the current directory on the other process's path.
    paths = [str(SRC)] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    result = subprocess.run([sys.executable, "-c", TRY, str(path)], env=env, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="flock against POSIX record locks: run on Linux (or WSL) before a release")
def test_a_probe_from_the_same_process_leaves_the_lock_held(path):
    """With lockf or fcntl(F_SETLK), the probe would take the lock again (the same process) and
    its close would drop the holder's: another process would then find it free."""
    holder = FileLock(path)
    holder.acquire()
    try:
        assert is_taken(path)  # refused within the same process
        assert other_process_finds(path) == "taken"  # the probe's close let nothing go
        with pytest.raises(LockTaken):
            FileLock(path).acquire()
        assert other_process_finds(path) == "taken"
    finally:
        holder.release()
    assert other_process_finds(path) == "free"
