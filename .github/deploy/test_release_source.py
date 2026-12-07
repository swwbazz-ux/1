"""Executable checks for the canonical control / pinned source boundary."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / '.github/workflows/production-deploy.yml').read_text(encoding='utf-8')


class ReleaseSourceTests(unittest.TestCase):
    def run_guard(self, source, mode='verify', branch='codex/github-production-deploy-20260916'):
        start = WORKFLOW.index('          if [[ -n "$SOURCE_COMMIT" ]]; then')
        end = WORKFLOW.index('          fi', start) + len('          fi')
        guard = '\n'.join(line[10:] for line in WORKFLOW[start:end].splitlines())
        bash = shutil.which('bash')
        if os.name == 'nt':
            bash = r'C:\Program Files\Git\bin\bash.exe'
        result = subprocess.run([bash, '-c', 'set -euo pipefail\n' + guard],
                                env={**os.environ, 'SOURCE_COMMIT': source, 'MODE': mode, 'GITHUB_REF_NAME': branch},
                                capture_output=True)
        return result.returncode

    def test_accepts_full_sha_for_canonical_code_modes(self):
        for mode in ['verify', 'deploy', 'verify_migrations', 'deploy_migrations']:
            self.assertEqual(self.run_guard('a' * 40, mode), 0)

    def test_rejects_branch_short_sha_and_shell_input(self):
        for value in ['main', 'a' * 39, 'a' * 41, 'A' * 40, '$(echo unsafe)', 'a' * 40 + '\n']:
            self.assertNotEqual(self.run_guard(value), 0, value)

    def test_rejects_other_control_branch(self):
        self.assertNotEqual(self.run_guard('a' * 40, branch='feature'), 0)

    def test_rejects_source_for_data_apk_and_receiver_modes(self):
        for mode in ['apply_data', 'publish_apk', 'update_receiver', 'diagnose', 'rollback']:
            self.assertNotEqual(self.run_guard('a' * 40, mode), 0, mode)

    def test_empty_source_preserves_existing_modes(self):
        self.assertEqual(self.run_guard('', mode='diagnose'), 0)

    def test_source_is_data_and_control_builder_stays_trusted(self):
        self.assertIn('repository: ${{ github.repository }}', WORKFLOW)
        self.assertIn('persist-credentials: false', WORKFLOW)
        self.assertIn('test "$(git -C release-source rev-parse HEAD)" = "$SOURCE_COMMIT"', WORKFLOW)
        self.assertIn('python .github/deploy/build_release.py "${args[@]}"', WORKFLOW)
        self.assertNotIn('python release-source/', WORKFLOW)
        self.assertIn('--files "$release_root/.github/deploy/production-files.txt"', WORKFLOW)
        self.assertIn('--commit "$release_commit"', WORKFLOW)


if __name__ == '__main__':
    unittest.main()
