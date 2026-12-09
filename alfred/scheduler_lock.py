"""Local scheduler ownership; independent of the paper execution write lock."""
import errno
import fcntl
import os
import stat
from pathlib import Path


class SchedulerBusy(RuntimeError):
    pass


class SchedulerLock:
    def __init__(self, database):
        self.database = Path(database).resolve()
        self.path = Path(str(self.database) + ".scheduler.lock")
        self.fd = None

    def __enter__(self):
        if self.fd is not None:
            raise RuntimeError("Scheduler lock already entered")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate, follow symlinks or unlink the shared lock inode.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                     os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise OSError("Unsafe scheduler lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES):
                    raise SchedulerBusy("Scheduler already running") from None
                raise
            current = self.path.lstat()
            if ((current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino)
                    or current.st_nlink != 1):
                raise OSError("Scheduler lock path changed")
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, *_):
        os.close(self.fd)
        self.fd = None
