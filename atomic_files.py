"""Stage a file beside its target and swap it in without changing who can read it."""

import os
import secrets
import stat


def write_staged_copy(target, text):
    """Write text to a new hidden file beside target and return its path.

    The staged file takes the mode, and where permitted the owner and group, of an existing
    target. A new target gets the normal umask default, as open() would give it.
    """
    # Follow a symlink so that replace_file() updates the real file, as open() would.
    target = os.path.realpath(target)
    directory, name = os.path.split(target)
    os.makedirs(directory, exist_ok=True)

    try:
        current = os.stat(target)
    except FileNotFoundError:
        current = None
    mode = 0o666 if current is None else stat.S_IMODE(current.st_mode)

    staged = os.path.join(directory, f".{name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if current is not None:
            _copy_ownership(staged, current)
            os.chmod(staged, mode)  # Last: umask may have narrowed it and chown may clear bits.
    except BaseException:
        os.remove(staged)
        raise
    return staged


def _copy_ownership(staged, current):
    created = os.stat(staged)
    if (created.st_uid, created.st_gid) == (current.st_uid, current.st_gid):
        return
    # Only root can change the owner, but a group member can still keep the group.
    for uid in (current.st_uid, -1):
        try:
            os.chown(staged, uid, current.st_gid)
            return
        except PermissionError:
            continue
    print(f"⚠️ Could not keep the owner and group of the file replaced by {staged}")


def replace_file(staged, target):
    """Atomically move a staged copy over its target."""
    os.replace(staged, os.path.realpath(target))
