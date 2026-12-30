"""Reading and writing files under a folder an agent can write to.

The agent can put a link anywhere in its folder, at any moment, and an
ordinary write on the host would follow it out of the sandbox. Looking for
links first is not enough, because one can appear between the look and the
write. So each folder below `root` is opened by handle, refusing links, and
the file is opened or created relative to that handle: whatever the agent
swaps in later, the handle still means the folder that was checked.

`root` itself must be a folder the agent cannot replace (what a mount shows
it is), and `rel` a path the caller made, with no `..` in it.
"""

import errno
import os
import pathlib
import secrets
import shutil
import stat

# What opening gives for a link, a file used as a folder, or a socket. The
# exact one differs between Linux and macOS.
_NOT_PLAIN = (errno.ELOOP, errno.ENOTDIR, errno.ENXIO, errno.EOPNOTSUPP)


class Refused(OSError):
    """Something other than a plain file or folder is in the way."""


def _open_folder(root, parts, create=False, folder_mode=0o777):
    """A handle on the folder `parts` below `root`, making it when `create`."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    path = pathlib.Path(root)
    try:
        for name in parts:
            path = path / name
            if create:
                try:
                    os.mkdir(name, folder_mode, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as e:
                if e.errno in _NOT_PLAIN:
                    raise Refused(f"{path} is not a plain folder") from e
                raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_beneath(root, rel):
    """The plain file at `root`/`rel`, open for reading in binary. Never waits
    on a pipe. Raises Refused for anything else that is there."""
    *parents, name = pathlib.PurePath(rel).parts
    folder = _open_folder(root, parents)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as e:
        if e.errno in _NOT_PLAIN:
            raise Refused(f"{pathlib.Path(root, rel)} is not a plain file") from e
        raise
    finally:
        os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused(f"{pathlib.Path(root, rel)} is not a plain file")
    return open(fd, "rb")


def read_beneath(root, rel, limit=1 << 20):
    """The content of the plain file at `root`/`rel`. Refuses one longer than
    `limit`: an agent can make a file of any length that takes no space."""
    with open_beneath(root, rel) as f:
        content = f.read(limit + 1)
    if len(content) > limit:
        raise Refused(f"{pathlib.Path(root, rel)} is longer than {limit} bytes")
    return content


def write_beneath(root, rel, source, mode, folder_mode=0o777):
    """Put the rest of the open file `source` at `root`/`rel`, with permissions
    `mode`, making missing folders. A link already there is replaced, never
    followed, and the content appears whole or not at all."""
    *parents, name = pathlib.PurePath(rel).parts
    folder = _open_folder(root, parents, create=True, folder_mode=folder_mode)
    try:
        # Named after the file, so an ignore rule such as `.env*` covers it too.
        tmp = f"{name}.{secrets.token_hex(4)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
        try:
            with open(fd, "wb") as f:
                shutil.copyfileobj(source, f)
                f.flush()
                os.fchmod(fd, mode)
            os.replace(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            os.unlink(tmp, dir_fd=folder)
            raise
    except IsADirectoryError as e:
        raise Refused(f"{pathlib.Path(root, rel)} is not a plain file") from e
    finally:
        os.close(folder)


def delete_folder(top):
    """Delete the folder `top` and all beneath it, as far as possible. Follows
    no link, and opens folders without permissions to their owner. `top`'s own
    parent must be one the agent cannot replace.

    One folder is open at a time and nothing recurses, so that no depth is too
    much. The way up is `..`, taken only if it is the folder we came from."""
    top = pathlib.Path(top)
    fd = os.open(top.parent, os.O_RDONLY | os.O_DIRECTORY)
    levels = [(_identity(fd), [top.name])]      # a folder, and those in it still to delete
    try:
        while True:
            names = levels[-1][1]
            if names:
                child = _enter(names[-1], fd)
                if child is None:
                    names.pop()
                    continue
                os.close(fd)
                fd = child
                levels.append((_identity(fd), _delete_files(fd)))
                continue
            levels.pop()
            if not levels:
                return
            up = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = up
            if _identity(fd) != levels[-1][0]:
                return                          # moved meanwhile
            try:
                os.rmdir(levels[-1][1].pop(), dir_fd=fd)
            except OSError:
                pass
    except OSError:
        return
    finally:
        os.close(fd)


def _identity(fd):
    about = os.fstat(fd)
    return about.st_dev, about.st_ino


def _delete_files(fd):
    """Delete what is no folder in the open folder `fd`; the names of the folders."""
    folders = []
    with os.scandir(fd) as found:
        entries = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in found]
    for name, is_folder in entries:
        if is_folder:
            folders.append(name)
            continue
        try:
            os.unlink(name, dir_fd=fd)
        except OSError:
            pass
    return folders


def _enter(name, parent):
    """A handle on the folder `name`, which its owner may then list and empty;
    None when it cannot be had."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if hasattr(os, "O_PATH"):
            # Linux cannot change a mode without following a link, but it can
            # open a folder that it may not read.
            fd = os.open(name, os.O_PATH | flags, dir_fd=parent)
            try:
                os.chmod(f"/proc/self/fd/{fd}", 0o700)
            finally:
                os.close(fd)
        else:
            os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
    except OSError:
        pass                    # another user's, who may have let us in
    try:
        return os.open(name, os.O_RDONLY | flags, dir_fd=parent)
    except OSError:
        return None
