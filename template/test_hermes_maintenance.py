"""Stable-release admission and private runtime rollback behavior."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import hermes_maintenance as maintenance


class MaintenanceTests(unittest.TestCase):
    def test_unpublished_or_nonstable_release_cannot_be_selected(self):
        release = {'tag_name': 'v0.23.0', 'html_url': 'https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.0',
                   'draft': False, 'prerelease': False}
        for changes in ({'draft': True}, {'prerelease': True}, {'tag_name': 'v0.24.0-rc1'}, {'tag_name': 'main'}):
            with self.subTest(changes=changes):
                payload = dict(release, **changes)
                with patch.object(maintenance.subprocess, 'check_output', return_value=json.dumps(payload)):
                    with self.assertRaisesRegex(RuntimeError, 'stable release'):
                        maintenance.latest_release()
        with patch.object(maintenance.subprocess, 'check_output', return_value=json.dumps(release)):
            self.assertEqual(maintenance.latest_release(), ('v0.23.0', release['html_url']))

    def test_failed_pre_activation_upgrade_restores_code_environment_and_pairing(self):
        with tempfile.TemporaryDirectory(prefix='hermes-upgrade-rollback-') as temp:
            runtime = Path(temp)
            originals = {'hermes-agent': b'old source', 'venv': b'old dependency lock',
                         'home': b'old analysis configuration', 'weixin-home': b'original private pairing'}
            for name, contents in originals.items():
                (runtime / name).mkdir()
                (runtime / name / 'fixture').write_bytes(contents)
            with patch.object(maintenance, 'RUNTIME', runtime):
                saved = maintenance.backup()
                for name in originals:
                    (runtime / name / 'fixture').write_bytes(b'failed upgrade content')
                maintenance.restore(saved)
            for name, contents in originals.items():
                self.assertEqual((runtime / name / 'fixture').read_bytes(), contents)
                self.assertEqual((saved / 'failed-attempt' / name / 'fixture').read_bytes(), b'failed upgrade content')
                self.assertEqual((saved / name / 'fixture').read_bytes(), contents)

    def test_latest_release_retries_transient_errors(self):
        release = {'tag_name': 'v0.23.4', 'html_url': 'https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.4',
                   'draft': False, 'prerelease': False}
        err = subprocess.CalledProcessError(1, ['gh'])
        with patch.object(maintenance.subprocess, 'check_output', side_effect=[err, json.dumps(release)]), \
                patch.object(maintenance.time, 'sleep'):
            self.assertEqual(maintenance.latest_release(), ('v0.23.4', release['html_url']))

    def test_prune_old_artifacts_keeps_newest_backup_and_clears_staging(self):
        with tempfile.TemporaryDirectory(prefix='hermes-prune-') as temp:
            runtime = Path(temp)
            for name in ('20261106-1', '20261112-2', '20261125-3'):
                (runtime / 'upgrade-backups' / name).mkdir(parents=True)
            (runtime / 'staging' / 'v0.23.1').mkdir(parents=True)
            with patch.object(maintenance, 'RUNTIME', runtime):
                maintenance.prune_old_artifacts(keep_backups=1)
            kept = [p.name for p in (runtime / 'upgrade-backups').iterdir()]
            self.assertEqual(kept, ['20261125-3'])
            self.assertEqual(list((runtime / 'staging').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
