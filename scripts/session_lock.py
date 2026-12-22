"""Serialize session exports across threads/processes without stale lock files."""
import errno
import os
import threading
from contextlib import contextmanager
from functools import wraps


class SessionBusyError(OSError):
    def __init__(self, root):
        super().__init__(errno.EBUSY, "Session is busy; wait for its current export to finish", str(root))


class _State:
    def __init__(self):
        self.lock = threading.RLock()
        self.depth = 0


_states = {}
_registry_lock = threading.Lock()


@contextmanager
def session_lock(folder):
    """Fail fast on conflicting exports; allow nested work in the same thread.

    The small .session.lock file stays in place. Removing it would let another
    process lock a different inode while an existing exporter is still active.
    The OS releases the actual lock on file close or process exit.
    """
    from session_layout import session_root
    root = session_root(folder).resolve()
    key = os.path.normcase(str(root))
    with _registry_lock:
        state = _states.setdefault(key, _State())
    if not state.lock.acquire(blocking=False):
        raise SessionBusyError(root)
    file = None
    try:
        if not state.depth:
            file = (root / ".session.lock").open("a+b", buffering=0)
            if not os.fstat(file.fileno()).st_size:
                file.write(b"\0")
            file.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise SessionBusyError(root) from exc
                raise
        state.depth += 1
        try:
            yield
        finally:
            state.depth -= 1
    finally:
        if file is not None:
            file.close()
        state.lock.release()


def locked_session(function):
    """For export functions whose first argument is their session directory."""
    @wraps(function)
    def run(folder, *args, **kwargs):
        with session_lock(folder):
            return function(folder, *args, **kwargs)
    return run
