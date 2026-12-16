"""Reading a repository's files in separate reader processes (docs/ADMIN-GUIDE.md 18j: very large repositories).

A scan of a very large repository reads tens of thousands of files. Two things must hold whatever the files contain:

* every core is used: the files of a scan are shared out between reader processes (TIA_SCAN_PROCESSES, default: the cores less one, at
  most 8), so a repository of 100,000 files takes a fraction of the time one process would;
* one file can never stop a scan: a file that makes a reader raise, crash (a parser fault, out of memory) or run longer than
  TIA_READ_FILE_TIMEOUT_S (default 120 s) is reported as not understood, with the reason, and every other file is read. The reader process
  that crashed or hung is replaced.

    with ReaderPool.for_files(n) as pool:
        for i, part in pool.read(tasks):       # tasks: [(repo, service, path, data: bytes, strip)], in any order; i indexes tasks
            ...

A small scan (fewer than TIA_SCAN_POOL_MIN_FILES files, default 200) is read in this process, each file still contained (an exception is
reported for the file). A retried scan job reads in reader processes whatever its size (isolate=True), so a file that crashed the worker on
the first attempt is named on the second instead of crashing it again.

The reader processes are this package started as `python -m tia.readerproc`: they receive a file and answer its facts over their standard
input and output (pickled, length-prefixed frames between TIA's own processes). Nothing from the repository is ever executed.
"""
from __future__ import annotations

import gc
import os
import pickle
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

_LEN = struct.Struct("<Q")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def default_processes() -> int:
    return max(1, _env_int("TIA_SCAN_PROCESSES", max(1, min(8, (os.cpu_count() or 2) - 1))))


def file_timeout_s() -> float:
    try:
        return max(1.0, float(os.environ.get("TIA_READ_FILE_TIMEOUT_S", "") or 120))
    except ValueError:
        return 120.0


def pool_min_files() -> int:
    return max(1, _env_int("TIA_SCAN_POOL_MIN_FILES", 200))


# ---- one file, never raising ---------------------------------------------------------------------------------------------------------
def _failed(repo: str, service: str, path: str, reason: str):
    from . import EXTRACTOR_VERSION
    from .models import RepoExtract
    return RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION, files_failed=[{"file": path, "error": reason}])


def read_one(repo: str, service: str, path: str, data: bytes, strip: tuple = ()):
    """One file's facts (extract_python.extract_source). Never raises: a file the reader cannot handle is reported in files_failed."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _failed(repo, service, path, "not valid UTF-8")
    from .extract_python import extract_source
    try:
        return extract_source(repo, service, path, text, tuple(strip))
    except RecursionError:
        return _failed(repo, service, path, "nested too deeply to read (recursion limit)")
    except MemoryError:
        gc.collect()
        return _failed(repo, service, path, "too large to read (out of memory)")
    except Exception as e:                       # noqa: BLE001 - one file never stops a scan
        return _failed(repo, service, path, f"the reader stopped on this file: {type(e).__name__}: {str(e)[:160]}")


# ---- the frames between TIA and a reader process ---------------------------------------------------------------------------------------
def _send(stream, obj) -> None:
    b = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(_LEN.pack(len(b)))
    stream.write(b)
    stream.flush()


def _recv(stream):
    h = stream.read(_LEN.size)
    if len(h) < _LEN.size:
        raise EOFError
    n = _LEN.unpack(h)[0]
    b = stream.read(n)
    if len(b) < n:
        raise EOFError
    return pickle.loads(b)


def child_main() -> None:
    """A reader process: (i, repo, service, path, data, strip) in, (i, RepoExtract) out, until stdin closes or None arrives."""
    limit = _env_int("TIA_READER_MEMORY_MB", 0)
    if limit and os.name == "posix":            # out of memory becomes a MemoryError for one file, not a killed process
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (limit * 1024 * 1024, limit * 1024 * 1024))
    rin, rout = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr                      # a stray print must not corrupt the frames
    from . import extract_python                 # noqa: F401 - the readers are loaded before "ready", so a file is never blamed for them
    _send(rout, ("ready", os.getpid()))
    while True:
        try:
            msg = _recv(rin)
        except EOFError:
            return
        if msg is None:
            return
        i, repo, service, path, data, strip = msg
        if path == "\0tia-test-crash":           # the tests' way to make a reader die mid-file (TIA_READER_TEST_HOOKS=1 only)
            if os.environ.get("TIA_READER_TEST_HOOKS") == "1":
                os._exit(3)
        if path == "\0tia-test-hang" and os.environ.get("TIA_READER_TEST_HOOKS") == "1":
            time.sleep(3600)
        _send(rout, (i, read_one(repo, service, path, data, strip)))


# ---- the pool --------------------------------------------------------------------------------------------------------------------------
class _Reader:
    """One reader process and the thread that turns its answers into events on the pool's queue."""

    def __init__(self, n: int, events: "queue.Queue"):
        import tia
        root = str(Path(tia.__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": root + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.n = n
        self.proc = subprocess.Popen([sys.executable, "-m", "tia.readerproc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env, cwd=root, creationflags=flags)
        self.ready = False
        self.born = time.monotonic()
        self.started = 0.0
        self.dead = False
        threading.Thread(target=self._pump, args=(events,), daemon=True, name=f"tia-reader-{n}").start()

    def _pump(self, events: "queue.Queue") -> None:
        try:
            while True:
                events.put((self, _recv(self.proc.stdout)))
        except Exception:                        # noqa: BLE001 - EOF, a broken pipe or a bad frame: the process is gone
            events.put((self, None))

    def give(self, i: int, task: tuple) -> bool:
        self.started = time.monotonic()
        try:
            _send(self.proc.stdin, (i, *task))
            return True
        except (OSError, ValueError):
            return False

    def stop(self, kill: bool = False) -> None:
        self.dead = True
        if not kill:
            try:
                _send(self.proc.stdin, None)
                self.proc.stdin.close()
                self.proc.wait(timeout=5)
                return
            except Exception:                    # noqa: BLE001 - fall through to kill
                pass
        try:
            self.proc.kill()
            self.proc.wait(timeout=10)
        except Exception:                        # noqa: BLE001
            pass


START_TIMEOUT_S = 120.0                          # a reader process that is not ready by then did not start
MAX_START_FAILURES = 3                           # then the files are read in this process (the environment cannot start readers)


class ReaderPool:
    """See the module. processes <= 1 (and not isolate): read in this process."""

    def __init__(self, processes: Optional[int] = None, timeout_s: Optional[float] = None, isolate: bool = False):
        self.processes = default_processes() if processes is None else max(1, int(processes))
        self.timeout_s = file_timeout_s() if timeout_s is None else float(timeout_s)
        self.in_process = self.processes <= 1 and not isolate
        self.readers: list = []
        self.events: "queue.Queue" = queue.Queue()
        self.replaced = 0                         # reader processes that crashed or hung on a file and were replaced
        self.start_failures = 0                   # reader processes that never became ready
        self.fell_back = False                    # the readers could not be started: the files were read in this process
        self._n = 0

    @classmethod
    def for_files(cls, n_files: int, isolate: bool = False) -> "ReaderPool":
        """The pool a scan of n_files files uses: in this process when small (and not isolating), reader processes otherwise."""
        if not isolate and n_files < pool_min_files():
            return cls(processes=1)
        return cls(processes=min(default_processes(), max(1, n_files)), isolate=isolate)

    def __enter__(self) -> "ReaderPool":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        for r in self.readers:
            if not r.dead:
                r.stop()
        self.readers = []

    def _spawn(self) -> Optional[_Reader]:
        if self.start_failures >= MAX_START_FAILURES:
            return None
        self._n += 1
        try:
            r = _Reader(self._n, self.events)
        except OSError:
            self.start_failures += 1
            return None
        self.readers.append(r)
        return r

    def _live(self) -> list:
        return [r for r in self.readers if not r.dead]

    def read(self, tasks: list) -> Iterator[tuple]:
        """Yields (index into tasks, RepoExtract) for every task, in the order they finish."""
        if not tasks:
            return
        if self.in_process or self.fell_back:
            for i, t in enumerate(tasks):
                yield i, read_one(*t)
            return
        todo = list(range(len(tasks) - 1, -1, -1))           # popped from the end: tasks start in their order
        busy: dict = {}

        def want() -> int:
            return min(self.processes, len(todo) + len(busy))

        def top_up() -> None:
            while len(self._live()) < want() and self._spawn() is not None:
                pass

        def assign(r: _Reader) -> None:
            if not todo or not r.ready or r.dead or r in busy:
                return
            i = todo.pop()
            if r.give(i, tasks[i]):
                busy[r] = i
            else:                                              # its process is gone: the file goes back, another reader takes it
                todo.append(i)
                self.replaced += 1
                drop(r)

        def drop(r: _Reader) -> None:
            r.stop(kill=True)
            busy.pop(r, None)

        top_up()
        while todo or busy:
            if (not self._live() and self.start_failures >= MAX_START_FAILURES) or self.replaced > max(50, 2 * len(tasks)):
                # the environment cannot start (or keep) reader processes: read what is left here (each file still contained)
                self.fell_back = True
                left = sorted(set(todo) | set(busy.values()))
                for x in self._live():
                    drop(x)
                for i in left:
                    yield i, read_one(*tasks[i])
                return
            now = time.monotonic()
            waits = ([self.timeout_s - (now - r.started) for r in busy]
                     + [START_TIMEOUT_S - (now - r.born) for r in self._live() if not r.ready])
            try:
                r, msg = self.events.get(timeout=max(0.05, min(waits) if waits else 1.0))
            except queue.Empty:
                r, msg = None, None
            if r is not None and not r.dead:
                if msg is None:                                # the process ended
                    if not r.ready:
                        self.start_failures += 1               # it never started: no file is blamed
                    elif r in busy:
                        i = busy[r]
                        self.replaced += 1
                        yield i, _failed(*tasks[i][:3], "the reader process stopped on this file (it crashed or ran out of memory)")
                    drop(r)
                elif msg[0] == "ready":
                    r.ready = True
                    assign(r)
                else:
                    i, part = msg
                    if busy.get(r) == i:
                        busy.pop(r)
                        yield i, part
                    assign(r)
            now = time.monotonic()
            for slow in [x for x in busy if now - x.started > self.timeout_s]:
                i = busy[slow]
                self.replaced += 1
                drop(slow)
                yield i, _failed(*tasks[i][:3], f"reading it took longer than {self.timeout_s:.0f} s (the reader was stopped)")
            for late in [x for x in self._live() if not x.ready and now - x.born > START_TIMEOUT_S]:
                self.start_failures += 1
                drop(late)
            top_up()
            for x in self._live():
                assign(x)


if __name__ == "__main__":
    child_main()


