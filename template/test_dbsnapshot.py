"""Synthetic encrypted snapshots only; no personal databases or network access."""
import ctypes as C
import errno
import hashlib
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

import dbcipher
import dbsnapshot
from dbcipher import DB


class Writer:
    """Keep a synthetic SQLCipher WAL live without using the production reader."""
    def __init__(self, path, key):
        self.lib = dbcipher.library()
        self.ptr = C.c_void_p()
        if self.lib.sqlite3_open_v2(os.fsencode(path), C.byref(self.ptr), 6, None):
            self.close()
            raise AssertionError('fixture_open_failed')
        try:
            raw = ("x'" + key + "'").encode('ascii')
            if self.lib.sqlite3_key(self.ptr, raw, len(raw)):
                raise AssertionError('fixture_key_failed')
            self.sql('PRAGMA cipher_compatibility=4; PRAGMA journal_mode=WAL; '
                     'PRAGMA wal_autocheckpoint=0; PRAGMA cache_size=1; '
                     'PRAGMA cache_spill=ON; '
                     'CREATE TABLE messages(id INTEGER PRIMARY KEY, body TEXT); '
                     "INSERT INTO messages VALUES(1,'base'); "
                     'PRAGMA wal_checkpoint(TRUNCATE); '
                     "INSERT INTO messages VALUES(2,'committed');")
        except BaseException:
            self.close()
            raise

    def sql(self, statement):
        if self.lib.sqlite3_exec(self.ptr, statement.encode(), None, None, None):
            raise AssertionError('fixture_write_failed')

    def close(self):
        if self.ptr:
            self.lib.sqlite3_close(self.ptr)
            self.ptr = C.c_void_p()


def source_state(path):
    result = {}
    for suffix in ('', '-wal', '-shm', '-journal'):
        file = Path(str(path) + suffix)
        try:
            info = file.stat()
        except FileNotFoundError:
            result[suffix] = None
            continue
        result[suffix] = (hashlib.sha256(file.read_bytes()).hexdigest(),
                          info.st_dev, info.st_ino, info.st_size, info.st_mode,
                          info.st_mtime_ns, info.st_ctime_ns)
    return result


def checksum(raw, byte_order, seed):
    # Independent fixture checksum implementation, including wrapping arithmetic.
    left, right = seed
    words = struct.unpack(byte_order + str(len(raw) // 4) + 'I', raw)
    for index in range(0, len(words), 2):
        left = (left + words[index] + right) % (1 << 32)
        right = (right + words[index + 1] + left) % (1 << 32)
    return left, right


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        # A missing SQLCipher installation must not silently skip these checks.
        dbcipher.library()
        self.temp = tempfile.TemporaryDirectory(prefix='radar-snapshot-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'fixture.db'
        self.wal = Path(str(self.path) + '-wal')
        self.key = os.urandom(32).hex()
        self.writer = Writer(self.path, self.key)
        self.addCleanup(self.writer.close)
        self.snapshots = self.root / 'snapshots'
        self.snapshots.mkdir()
        real_temporary_directory = tempfile.TemporaryDirectory
        self.temp_patch = mock.patch.object(
            dbsnapshot.tempfile, 'TemporaryDirectory',
            side_effect=lambda **kwargs: real_temporary_directory(dir=self.snapshots, **kwargs))
        self.temp_patch.start()
        self.addCleanup(self.temp_patch.stop)

    def ids(self, db):
        return [int(row['id']) for row in db.query('SELECT id FROM messages ORDER BY id')]

    def assert_clean(self):
        self.assertEqual(list(self.snapshots.iterdir()), [])

    def test_committed_visible_uncommitted_absent_and_source_untouched(self):
        committed_size = self.wal.stat().st_size
        self.writer.sql('BEGIN;' + ''.join(
            f"INSERT INTO messages VALUES({number},'{('x' * 8000)}');"
            for number in range(3, 24)))
        self.assertGreater(self.wal.stat().st_size, committed_size,
                           'fixture must spill actual uncommitted WAL frames')
        before = source_state(self.path)
        with DB(self.path, self.key) as db:
            private = db._snapshot.path
            self.assertEqual(self.ids(db), [1, 2])
            self.assertTrue(Path(str(private) + '-shm').exists())
            self.assertEqual(source_state(self.path), before)
        self.assertFalse(private.parent.exists())
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_active_rollback_journal_is_rejected_without_touching_source(self):
        self.writer.sql('PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=DELETE;')
        committed_main = self.path.read_bytes()
        self.writer.sql('BEGIN;' + ''.join(
            f"INSERT INTO messages VALUES({number},'{('x' * 8000)}');"
            for number in range(3, 24)))
        journal = Path(str(self.path) + '-journal')
        self.assertGreater(journal.stat().st_size, 512)
        self.assertNotEqual(journal.read_bytes()[:8], b'\x00' * 8)
        self.assertNotEqual(self.path.read_bytes(), committed_main,
                            'fixture must spill uncommitted changes into the main file')
        before = source_state(self.path)
        with self.assertRaisesRegex(RuntimeError, '^database_rollback_journal_present$'):
            DB(self.path, self.key)
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_cold_persist_journal_is_allowed_without_touching_source(self):
        self.writer.sql('PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=PERSIST; '
                        "INSERT INTO messages VALUES(3,'persisted');")
        journal = Path(str(self.path) + '-journal')
        self.assertGreater(journal.stat().st_size, 512)
        self.assertEqual(journal.read_bytes()[:8], b'\x00' * 8)
        before = source_state(self.path)
        with DB(self.path, self.key) as db:
            self.assertEqual(self.ids(db), [1, 2, 3])
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_journal_appearing_during_acquisition_is_rejected(self):
        real_copy = dbsnapshot._clone_or_copy
        def create_journal(source, destination):
            real_copy(source, destination)
            if source == self.path:
                Path(str(self.path) + '-journal').write_bytes(b'\x00' * 512)
        with mock.patch.object(dbsnapshot, '_clone_or_copy', side_effect=create_journal):
            with self.assertRaisesRegex(RuntimeError, '^database_snapshot_changed$'):
                DB(self.path, self.key)
        self.assert_clean()

    def test_reopen_sees_new_commit_and_existing_snapshot_stays_stable(self):
        with DB(self.path, self.key) as first:
            self.assertEqual(self.ids(first), [1, 2])
            self.writer.sql("INSERT INTO messages VALUES(3,'newer');")
            self.assertEqual(self.ids(first), [1, 2])
            with DB(self.path, self.key) as second:
                self.assertEqual(self.ids(second), [1, 2, 3])
        self.assert_clean()

    def test_rollback_then_shorter_commit_ignores_same_salt_stale_spills(self):
        self.writer.sql('BEGIN;' + ''.join(
            f"INSERT INTO messages VALUES({number},'{('x' * 8000)}');"
            for number in range(3, 24)))
        spilled_size = self.wal.stat().st_size
        self.writer.sql("ROLLBACK; INSERT INTO messages VALUES(3,'after rollback');")
        raw = self.wal.read_bytes()
        self.assertEqual(len(raw), spilled_size, 'SQLite must retain old spill frames')
        magic, _, page_size = struct.unpack_from('>III', raw)
        frame_size = page_size + 24
        commit_end = max(offset + frame_size
                         for offset in range(32, len(raw), frame_size)
                         if struct.unpack_from('>I', raw, offset + 4)[0])
        self.assertLess(commit_end, len(raw))
        self.assertEqual(raw[commit_end + 8:commit_end + 16], raw[16:24])
        byte_order = '<' if magic == 0x377f0682 else '>'
        seed = checksum(raw[:24], byte_order, (0, 0))
        for offset in range(32, len(raw), frame_size):
            seed = checksum(raw[offset:offset + 8], byte_order, seed)
            seed = checksum(raw[offset + 24:offset + frame_size], byte_order, seed)
            if seed != struct.unpack_from('>II', raw, offset + 16):
                self.assertGreaterEqual(offset, commit_end)
                break
        else:
            self.fail('fixture must retain a stale checksum chain after the new commit')
        before = source_state(self.path)
        with DB(self.path, self.key) as db:
            self.assertEqual(self.ids(db), [1, 2, 3])
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_corrupt_noncommit_frame_before_commit_is_rejected(self):
        start = self.wal.stat().st_size
        self.writer.sql('BEGIN;' + ''.join(
            f"INSERT INTO messages VALUES({number},'{('x' * 8000)}');"
            for number in range(3, 8)) + 'COMMIT;')
        raw = bytearray(self.wal.read_bytes())
        self.assertEqual(struct.unpack_from('>I', raw, start + 4)[0], 0)
        raw[start + 24 + 100] ^= 1
        self.wal.write_bytes(raw)
        before = source_state(self.path)
        with self.assertRaisesRegex(RuntimeError, '^database_wal_invalid$'):
            DB(self.path, self.key)
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_partial_commit_tail_is_rejected(self):
        raw = self.wal.read_bytes()
        with self.wal.open('ab') as stream:
            stream.write(struct.pack('>II', 1, 2) + raw[16:24] + b'partial')
        with self.assertRaisesRegex(RuntimeError, '^database_wal_invalid$'):
            DB(self.path, self.key)
        self.assert_clean()

    def test_damaged_uncommitted_tail_without_wal_commit_uses_main(self):
        self.writer.sql('PRAGMA wal_checkpoint(TRUNCATE); BEGIN;' + ''.join(
            f"INSERT INTO messages VALUES({number},'{('x' * 8000)}');"
            for number in range(3, 8)))
        raw = bytearray(self.wal.read_bytes())
        self.assertGreater(len(raw), 32, 'fixture must spill uncommitted pages')
        page_size = struct.unpack_from('>I', raw, 8)[0]
        self.assertTrue(all(struct.unpack_from('>I', raw, offset + 4)[0] == 0
                            for offset in range(32, len(raw), page_size + 24)))
        raw[-1] ^= 1
        self.wal.write_bytes(raw)
        before = source_state(self.path)
        with DB(self.path, self.key) as db:
            self.assertEqual(self.ids(db), [1, 2])
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_corrupt_committed_frame_fails_instead_of_returning_base(self):
        with self.wal.open('r+b') as stream:
            stream.seek(32 + 24 + 100)
            value = stream.read(1)
            stream.seek(-1, os.SEEK_CUR)
            stream.write(bytes([value[0] ^ 1]))
        before = source_state(self.path)
        with self.assertRaisesRegex(RuntimeError, '^database_wal_invalid$'):
            DB(self.path, self.key)
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_invalid_header_checksum_fails(self):
        with self.wal.open('r+b') as stream:
            stream.seek(24)
            stream.write(b'\x00' * 8)
        with self.assertRaisesRegex(RuntimeError, '^database_wal_invalid$'):
            DB(self.path, self.key)
        self.assert_clean()

    def test_zero_seed_frame_checksums_are_never_accepted(self):
        raw = bytearray(self.wal.read_bytes())
        magic, _, page_size = struct.unpack_from('>III', raw)
        byte_order = '<' if magic == 0x377f0682 else '>'
        seed = (0, 0)
        for offset in range(32, len(raw), page_size + 24):
            seed = checksum(raw[offset:offset + 8], byte_order, seed)
            seed = checksum(raw[offset + 24:offset + 24 + page_size], byte_order, seed)
            struct.pack_into('>II', raw, offset + 16, *seed)
        self.wal.write_bytes(raw)
        with self.assertRaisesRegex(RuntimeError, '^database_wal_invalid$'):
            DB(self.path, self.key)
        self.assert_clean()

    def test_stale_salt_tail_uses_only_checkpointed_main(self):
        # A native RESTART checkpoints the main but leaves old frames in place.
        self.writer.sql('PRAGMA wal_checkpoint(RESTART);')
        raw = bytearray(self.wal.read_bytes())
        # Model the new valid generation header before its first frame is written.
        salt = struct.unpack_from('>I', raw, 16)[0]
        struct.pack_into('>I', raw, 16, (salt + 1) & 0xffffffff)
        byte_order = '<' if struct.unpack_from('>I', raw)[0] == 0x377f0682 else '>'
        struct.pack_into('>II', raw, 24, *checksum(raw[:24], byte_order, (0, 0)))
        self.wal.write_bytes(raw)
        before = source_state(self.path)
        with DB(self.path, self.key) as db:
            self.assertEqual(self.ids(db), [1, 2])
        self.assertEqual(source_state(self.path), before)
        self.assert_clean()

    def test_partial_uncommitted_tail_does_not_expose_rows(self):
        with self.wal.open('ab') as stream:
            stream.write(struct.pack('>II', 1, 0) + b'partial')
        with DB(self.path, self.key) as db:
            self.assertEqual(self.ids(db), [1, 2])
        self.assert_clean()

    def test_main_or_wal_mutation_during_acquisition_cleans_directory(self):
        real_copy = dbsnapshot._clone_or_copy
        for target in (self.path, self.wal):
            with self.subTest(target=target.name):
                def mutate(source, destination):
                    real_copy(source, destination)
                    if source == self.path:
                        info = target.stat()
                        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000000))
                with mock.patch.object(dbsnapshot, '_clone_or_copy', side_effect=mutate):
                    with self.assertRaisesRegex(RuntimeError, '^database_snapshot_changed$'):
                        DB(self.path, self.key)
                self.assert_clean()

    def test_wal_appearing_during_acquisition_is_rejected(self):
        self.writer.close()
        self.assertFalse(self.wal.exists())
        real_copy = dbsnapshot._clone_or_copy
        def create_wal(source, destination):
            real_copy(source, destination)
            self.wal.write_bytes(b'')
        with mock.patch.object(dbsnapshot, '_clone_or_copy', side_effect=create_wal):
            with self.assertRaisesRegex(RuntimeError, '^database_snapshot_changed$'):
                DB(self.path, self.key)
        self.assert_clean()

    def test_constructor_key_and_open_failures_remove_snapshots(self):
        with self.assertRaisesRegex(RuntimeError, '^sqlcipher_query_failed$'):
            DB(self.path, '0' * 64)
        self.assert_clean()
        real_library = dbcipher.library()
        failing_library = mock.Mock(wraps=real_library)
        failing_library.sqlite3_open_v2.return_value = 14
        with mock.patch.object(dbcipher, 'library', return_value=failing_library):
            with self.assertRaisesRegex(RuntimeError, '^sqlcipher_open_failed$'):
                DB(self.path, self.key)
        self.assert_clean()

    def test_acquisition_failure_is_safe_and_cleans_directory(self):
        with mock.patch.object(dbsnapshot, '_clone_or_copy', side_effect=PermissionError()):
            with self.assertRaisesRegex(RuntimeError, '^database_snapshot_failed$'):
                DB(self.path, self.key)
        self.assert_clean()

    def test_byte_copy_fallback_only_for_unsupported_clone(self):
        for code in (errno.ENOTSUP, errno.EXDEV, errno.EACCES):
            with self.subTest(code=code):
                def failed_clone(*args):
                    C.set_errno(code)
                    return -1
                before = source_state(self.path)
                with mock.patch.object(dbsnapshot, '_CLONEFILE_LOADED', True), \
                        mock.patch.object(dbsnapshot, '_CLONEFILE', side_effect=failed_clone):
                    if code == errno.EACCES:
                        with self.assertRaisesRegex(RuntimeError, '^database_snapshot_failed$'):
                            DB(self.path, self.key)
                    else:
                        with DB(self.path, self.key) as db:
                            self.assertEqual(self.ids(db), [1, 2])
                self.assertEqual(source_state(self.path), before)
                self.assert_clean()


if __name__ == '__main__':
    unittest.main()
