import contextlib
import json
import os
import time

from .errors import MciError


@contextlib.contextmanager
def file_lock(path, what, holder=None, on_wait=None, timeout=900, poll=2):
    """Exclusive lock on PATH. HOLDER (a dict) is written next to it so a waiting job can say what
    it waits for; ON_WAIT(holder or None) is called once when the lock is busy."""
    import fcntl  # Linux only; imported here so the rest of the package loads elsewhere

    os.makedirs(os.path.dirname(path), exist_ok=True)
    info = path + ".json"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    waited = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waited and on_wait:
                    on_wait(_read_holder(info))
                waited = True
                if time.monotonic() > deadline:
                    raise MciError(f"another action on {what} has held the lock for {timeout}s")
                time.sleep(poll)
        if holder is not None:
            fd2 = os.open(info, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd2, "w", encoding="utf-8") as f:
                json.dump({**holder, "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                os.unlink(info)
    finally:
        os.close(fd)


def _read_holder(info):
    try:
        with open(info, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def env_lock(state_dir, env, holder=None, on_wait=None, timeout=900, poll=2):
    """One deploy at a time per environment: the gateway config is shared."""
    return file_lock(os.path.join(state_dir, env, ".lock"), env, holder, on_wait, timeout, poll)


def repo_lock(repo_dir, repo, holder=None, on_wait=None, timeout=900, poll=2):
    """One action at a time per repo: a restart never runs in the middle of its own deploy."""
    return file_lock(os.path.join(repo_dir, ".lock"), repo, holder, on_wait, timeout, poll)
