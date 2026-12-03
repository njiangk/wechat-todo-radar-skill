"""Acquire encrypted DB/WAL files without opening the live database in SQLite.

Every acquisition owns a private directory. Source SHM is deliberately never read:
SQLite rebuilds its WAL index only beside the private copy. A changing source is
retryable on the next poll; malformed committed WAL is never repaired. A nonzero
rollback-journal header prevents reads of uncommitted main-file changes.
"""
import ctypes as C
import errno
import mmap
import os
from pathlib import Path
import shutil
import struct
import tempfile


_CLONEFILE = None
_CLONEFILE_LOADED = False
_CLONE_UNSUPPORTED = {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP,
                      errno.EXDEV, errno.EINVAL}


def _clone_or_copy(source, destination):
    """Use APFS copy-on-write clones; copy bytes only when cloning is unsupported."""
    global _CLONEFILE, _CLONEFILE_LOADED
    if not _CLONEFILE_LOADED:
        lib = C.CDLL(None, use_errno=True)
        _CLONEFILE = getattr(lib, 'clonefile', None)
        if _CLONEFILE is not None:
            _CLONEFILE.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
            _CLONEFILE.restype = C.c_int
        _CLONEFILE_LOADED = True
    if _CLONEFILE is not None:
        if _CLONEFILE(os.fsencode(source), os.fsencode(destination), 0) == 0:
            destination.chmod(0o600)
            return
        error = C.get_errno()
        if error not in _CLONE_UNSUPPORTED:
            raise OSError(error, os.strerror(error))
    shutil.copyfile(source, destination)
    destination.chmod(0o600)


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _checksum(data, byte_order, seed=(0, 0)):
    first, second = seed
    for left, right in struct.iter_unpack(byte_order + 'II', data):
        first = (first + left + second) & 0xffffffff
        second = (second + right + first) & 0xffffffff
    return first, second


def _tail_has_commit(raw, offset, frame_size, salts):
    """Reject damaged transactions that still advertise a current-generation commit."""
    while offset + 8 <= len(raw):
        if offset + 16 <= len(raw) and raw[offset + 8:offset + 16] != salts:
            break
        if struct.unpack_from('>I', raw, offset + 4)[0]:
            return True
        offset += frame_size
    return False


def _committed_wal_size(path):
    """Validate SQLite's documented checksum chain and return its last commit.

    The header checksum starts at zero; frame checksums start at the header's
    checksum, never at an alternate seed. Recycled frames with different salts
    end the current WAL generation, as in SQLite recovery. Rollback can leave
    same-salt spill frames with an obsolete checksum chain after a later commit;
    a broken tail is excluded only if it contains no current-generation commit.
    """
    size = path.stat().st_size
    if size == 0:
        return 0
    if size < 32:
        raise RuntimeError('database_wal_invalid')
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as raw:
        magic, version, page_size = struct.unpack_from('>III', raw)
        if (magic not in (0x377f0682, 0x377f0683) or version != 3007000 or
                page_size < 512 or page_size > 65536 or page_size & (page_size - 1)):
            raise RuntimeError('database_wal_invalid')
        byte_order = '<' if magic == 0x377f0682 else '>'
        checksum = _checksum(raw[:24], byte_order)
        if checksum != struct.unpack_from('>II', raw, 24):
            raise RuntimeError('database_wal_invalid')
        salts = raw[16:24]
        offset, committed = 32, 0
        frame_size = 24 + page_size
        while offset < size:
            remaining = size - offset
            if remaining < 24:
                if _tail_has_commit(raw, offset, frame_size, salts):
                    raise RuntimeError('database_wal_invalid')
                break
            if raw[offset + 8:offset + 16] != salts:
                break
            page, database_pages = struct.unpack_from('>II', raw, offset)
            if not page or remaining < frame_size:
                if _tail_has_commit(raw, offset, frame_size, salts):
                    raise RuntimeError('database_wal_invalid')
                break
            checksum = _checksum(raw[offset:offset + 8], byte_order, checksum)
            # Only one page is materialized at a time, independent of WAL size.
            checksum = _checksum(raw[offset + 24:offset + frame_size], byte_order, checksum)
            if checksum != struct.unpack_from('>II', raw, offset + 16):
                if _tail_has_commit(raw, offset, frame_size, salts):
                    raise RuntimeError('database_wal_invalid')
                break
            offset += frame_size
            if database_pages:
                committed = offset
        return committed


class EncryptedSnapshot:
    """Own one stable main+WAL acquisition; close removes every private sidecar."""
    def __init__(self, source):
        source = Path(source)
        wal = Path(str(source) + '-wal')
        sources = (source, wal, Path(str(source) + '-journal'))
        try:
            self._directory = tempfile.TemporaryDirectory(prefix='radar-dbsnapshot-')
        except OSError:
            raise RuntimeError('database_snapshot_failed') from None
        self.path = Path(self._directory.name) / 'database.db'
        try:
            before = tuple(_stamp(path) for path in sources)
            if before[0] is None:
                raise RuntimeError('database_snapshot_failed')
            try:
                if before[2] is not None and before[2][2]:
                    with sources[2].open('rb') as stream:
                        if any(stream.read(8)):
                            raise RuntimeError('database_rollback_journal_present')
                _clone_or_copy(source, self.path)
                if before[1] is not None:
                    _clone_or_copy(wal, Path(str(self.path) + '-wal'))
            except OSError:
                if before != tuple(_stamp(path) for path in sources):
                    raise RuntimeError('database_snapshot_changed') from None
                raise
            if before != tuple(_stamp(path) for path in sources):
                raise RuntimeError('database_snapshot_changed')
            if before[1] is not None:
                private_wal = Path(str(self.path) + '-wal')
                committed_size = _committed_wal_size(private_wal)
                if committed_size != private_wal.stat().st_size:
                    with private_wal.open('r+b') as stream:
                        stream.truncate(committed_size)
        except BaseException as error:
            self.close()
            if isinstance(error, OSError):
                raise RuntimeError('database_snapshot_failed') from None
            raise

    def close(self):
        self._directory.cleanup()
