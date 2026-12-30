"""Local process serialization and permanent single-submission claims."""
from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
from threading import local


# A thread may reuse its outer descriptors. Other threads must compete via
# separate opens, just like independent processes. A fork is never a reentry.
SUBMISSION, MACHINE, STORE = 1, 2, 3
_local = local()
_operation_fds = set()


def _after_fork():
    for fd in _operation_fds:
        os.close(fd)
    _operation_fds.clear()
    _local.__dict__.clear()


os.register_at_fork(after_in_child=_after_fork)


@contextmanager
def inner_lock(level):
    """Reject order inversions before flock, including from callbacks."""
    previous = getattr(_local, 'level', 0)
    if level < previous or level == previous != STORE:
        raise ValueError('Invalid lock order: submission, machine, autonomy store')
    _local.level = level
    try:
        yield
    finally:
        _local.level = previous


@contextmanager
def _operation_file(root, identity, *, probe=False):
    from ag import autonomy_submission as records

    name = identity['study_key'] + '.lock'
    folder = Path.home() / '.config/ag/study-locks'
    if folder.is_relative_to(root):
        raise ValueError('Operation lock directory cannot be inside a study')
    with records._registry('study-locks', create=not probe) as store:
        fd = store.open(name, os.O_RDONLY if probe else os.O_RDWR | os.O_CREAT)
        _operation_fds.add(fd)
        pid = os.getpid()
        try:
            def verify():
                with records._registry('study-locks') as current:
                    named = os.stat(name, dir_fd=current.fd, follow_symlinks=False)
                    held = os.fstat(fd)
                    if (not os.path.samestat(os.fstat(store.fd), os.fstat(current.fd))
                            or not os.path.samestat(held, named) or held.st_nlink != 1
                            or records.study_identity(root) != identity):
                        raise ValueError('Study directory or operation lock was replaced')

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if probe else 0))
            except BlockingIOError:
                if not probe:
                    raise
                verify()
                yield None
            else:
                verify()
                try:
                    yield verify
                finally:
                    verify()
        finally:
            if pid == os.getpid():
                _operation_fds.remove(fd)
                os.close(fd)


def operation_active(root):
    """Read-only, point-in-time occupancy. Never create or repair a mutex."""
    from ag.autonomy_submission import study_identity
    identity = study_identity(root)
    try:
        with _operation_file(root, identity, probe=True) as verify:
            return verify is None
    except FileNotFoundError:
        return False


@contextmanager
def study_operations(roots, *, independent=False):
    """Take canonical paths in the same order as manual batch submission.

    The path is the input to study_key. Keep the live device/inode as a
    replacement check, never as an alternative key after an APFS remount.
    A nested caller must predeclare any lower path in the outer batch.
    """
    from ag.autonomy_submission import study_identity
    held = _local.__dict__.setdefault('held', {})
    paths = sorted({Path(root).absolute() for root in roots}, key=str)
    with ExitStack() as stack:
        for path in paths:
            if path in held:
                if independent:
                    raise ValueError('An in-flight manual writer or study operation excludes this transition')
                held[path]()
                continue
            if getattr(_local, 'level', 0) or (held and str(path) < str(next(reversed(held)))):
                raise ValueError('Invalid lock order: acquire sorted study operations first')
            identity = study_identity(path)
            held[path] = stack.enter_context(_operation_file(path, identity))
            stack.callback(held.pop, path)
        yield


@contextmanager
def study_operation(cfg, name, *, independent=False):
    from ag import study
    from ag.autonomy_submission import study_identity
    from ag.pbs_final_retirement import guard_writer

    root = study.locate(cfg, name)
    with study_operations([root], independent=independent):
        guard_writer(study_identity(root)['study_key'])
        yield root


@contextmanager
def submission_lock(cfg):
    path = Path(cfg['_config_dir']) / 'submit.lock'
    with inner_lock(SUBMISSION), path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def claim(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write('Claimed permanently; never resubmit this Attempt.\n')
        handle.flush()
        os.fsync(handle.fileno())

    # A power loss must not erase the claim directory entry after qsub started.
    directory_fd = os.open(Path(path).parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)

@contextmanager
def pending_witness_lock(account):
    """Leaf lock. Never call into study/config locks or transport while held."""
    from ag import _autonomy_store as disk
    from ag.autonomy_submission import _machine_directory
    # Open only this fixed mutex and the account file. In particular,
    # settlement must not enumerate any submission or ownership registries.
    with _machine_directory(create=True) as parent, ExitStack() as stack:
        try:
            os.mkdir('pending-witness', 0o700, dir_fd=parent.fd)
            os.fsync(parent.fd)
        except FileExistsError:
            pass
        location = Path.home() / '.config/ag/pending-witness'
        directory = disk.directory(location)
        stack.callback(os.close, directory)
        store = disk.Store(directory)
        name = account + '.lock'
        fd = store.open(name, os.O_RDWR | os.O_CREAT)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = disk.directory(location)
        stack.callback(os.close, current)
        held = os.fstat(fd)
        named = os.stat(name, dir_fd=current, follow_symlinks=False)
        if (held.st_nlink != 1 or not os.path.samestat(held, named)
                or not os.path.samestat(os.fstat(current), os.fstat(directory))):
            raise ValueError('Pending witness lock replaced')
        yield store
