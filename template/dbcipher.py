"""Minimal SQLCipher binding over isolated encrypted WeChat snapshots.

DB(path, key) captures a fresh main/WAL pair for its lifetime. SQLite opens only
that private pair, so WAL recovery, SHM writes, and locks never touch the source.
"""
import ctypes as C
import ctypes.util
import json
import os
from pathlib import Path
import re

from dbsnapshot import EncryptedSnapshot


_LIBRARY = None


def library():
    global _LIBRARY
    if _LIBRARY is None:
        candidates = [os.environ.get('SQLCIPHER_LIBRARY'),
                      '/opt/homebrew/opt/sqlcipher/lib/libsqlcipher.dylib',
                      '/usr/local/opt/sqlcipher/lib/libsqlcipher.dylib',
                      ctypes.util.find_library('sqlcipher')]
        name = next((x for x in candidates if x and
                     (not x.startswith('/') or Path(x).is_file())), None)
        if not name:
            raise RuntimeError('sqlcipher_library_missing')
        lib = C.CDLL(name)
        lib.sqlite3_open_v2.argtypes = [C.c_char_p, C.POINTER(C.c_void_p), C.c_int, C.c_char_p]
        lib.sqlite3_open_v2.restype = C.c_int
        lib.sqlite3_close.argtypes = [C.c_void_p]
        lib.sqlite3_key.argtypes = [C.c_void_p, C.c_void_p, C.c_int]
        lib.sqlite3_key.restype = C.c_int
        lib.sqlite3_exec.argtypes = [C.c_void_p, C.c_char_p, C.c_void_p, C.c_void_p, C.c_void_p]
        lib.sqlite3_exec.restype = C.c_int
        lib.sqlite3_busy_timeout.argtypes = [C.c_void_p, C.c_int]
        _LIBRARY = lib
    return _LIBRARY


class DB:
    def __init__(self, path, key):
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', key):
            raise RuntimeError('sqlcipher_key_invalid')
        self.ptr = C.c_void_p()
        self._snapshot = None
        self.lib = library()
        try:
            self._snapshot = EncryptedSnapshot(path)
            # READWRITE allows SQLite to rebuild SHM in our private directory.
            rc = self.lib.sqlite3_open_v2(os.fsencode(self._snapshot.path),
                                          C.byref(self.ptr), 2, None)
            if rc:
                raise RuntimeError('sqlcipher_open_failed')
            raw = ("x'" + key + "'").encode('ascii')
            if self.lib.sqlite3_key(self.ptr, raw, len(raw)):
                raise RuntimeError('sqlcipher_key_setup_failed')
            self.lib.sqlite3_busy_timeout(self.ptr, 2000)
            self.query('PRAGMA cipher_compatibility=4; PRAGMA query_only=ON;')
            self.query('SELECT count(*) FROM sqlite_master;')
        except BaseException:
            self.close()
            raise

    def query(self, sql):
        rows = []
        callback_type = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_int,
                                   C.POINTER(C.c_char_p), C.POINTER(C.c_char_p))
        failures = []

        def collect(_, n, values, names):
            try:
                rows.append({names[i].decode(): values[i].decode('utf-8', 'replace')
                             if values[i] is not None else None for i in range(n)})
                return 0
            except BaseException as error:
                failures.append(error)
                return 1

        callback = callback_type(collect)
        rc = self.lib.sqlite3_exec(self.ptr, sql.encode(), callback, None, None)
        if failures:
            raise RuntimeError('sqlcipher_result_decode_failed') from None
        if rc:
            raise RuntimeError('sqlcipher_query_failed')
        return rows

    def close(self):
        try:
            if self.ptr:
                self.lib.sqlite3_close(self.ptr)
                self.ptr = C.c_void_p()
        finally:
            if self._snapshot is not None:
                self._snapshot.close()
                self._snapshot = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def database_salt(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(16)
    if len(raw) != 16 or raw == b'SQLite format 3\x00':
        raise RuntimeError('encrypted_database_header_invalid')
    return raw.hex()


class KeyManifest:
    def __init__(self, path):
        path = Path(path)
        if path.stat().st_mode & 0o077:
            raise RuntimeError('key_file_must_be_private')
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get('keys'), dict):
            data = data['keys']
        if not isinstance(data, dict):
            raise RuntimeError('key_manifest_invalid')
        self.entries = data

    def key(self, path, salt=None):
        target = Path(path).resolve()
        salt = salt or database_salt(target)
        matches = set()
        for name, value in self.entries.items():
            if not isinstance(name, str):
                continue
            normalized = name.replace('\\', '/')
            absolute = normalized.startswith('/') and Path(normalized).resolve() == target
            if normalized.lower() == salt or str(target).endswith('/' + normalized) or absolute:
                if isinstance(value, dict):
                    value = value.get('enc_key', value.get('key'))
                if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{64}', value):
                    matches.add(value.lower())
        if len(matches) != 1:
            raise RuntimeError('database_key_missing_or_ambiguous')
        return matches.pop()
