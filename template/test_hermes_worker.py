"""The private worker must preserve its unread request across SDK interpreter handoff."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


class WorkerProtocolTests(unittest.TestCase):
    def test_runtime_reexec_preserves_request_and_json_response(self):
        with tempfile.TemporaryDirectory(prefix='hermes-worker-handoff-') as temp:
            runtime = Path(temp)
            source = runtime / 'hermes-agent'
            source.mkdir()
            (runtime / 'home').mkdir()
            (source / 'hermes_bootstrap.py').write_text(textwrap.dedent('''
                import os
                import sys
                if os.environ.get('FIXTURE_RUNTIME_SELECTED') != '1':
                    os.environ['FIXTURE_RUNTIME_SELECTED'] = '1'
                    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
            '''))
            (source / 'run_agent.py').write_text(textwrap.dedent('''
                import hermes_bootstrap
                class AIAgent:
                    def __init__(self, **kwargs):
                        self.tools = []
                        self.valid_tool_names = set()
                        self.enabled_toolsets = []
                        self._client_kwargs = {'default_headers': {'User-Agent': 'wechat-notify-radar/1.0'}}
                    def run_conversation(self, user, system_message):
                        if user != 'synthetic request after runtime selection':
                            raise ValueError('request did not survive handoff')
                        return {'completed': True, 'final_response': '{"result":"complete"}'}
                    def close(self):
                        pass
            '''))
            request = {'system': 'synthetic system', 'user': 'synthetic request after runtime selection',
                       'api_key': 'fixture-private-key', 'base_url': 'https://invalid.example',
                       'model': 'fixture-model', 'timeout': 5, 'as_json': True}
            env = {'HOME': os.environ['HOME'], 'PATH': os.environ.get('PATH', ''),
                   'WECHAT_HERMES_RUNTIME': str(runtime)}
            result = subprocess.run([sys.executable, '-I', str(Path(__file__).with_name('hermes_worker.py'))],
                                    input=json.dumps(request), capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), {'ok': True, 'text': '{"result":"complete"}'})
            self.assertNotIn('fixture-private-key', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
