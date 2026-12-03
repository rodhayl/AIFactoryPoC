"""Release identity only: no application startup, network or product data."""
import ast
from pathlib import Path
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseMetadataTests(unittest.TestCase):
    def setUp(self):
        self.project = tomllib.loads((ROOT / 'pyproject.toml').read_text())
        self.lock = tomllib.loads((ROOT / 'uv.lock').read_text())

    def test_project_release(self):
        self.assertEqual(self.project['project']['name'], 'aiorchestrator')
        self.assertEqual(self.project['project']['version'], '0.9.0')

    def test_virtual_package_lock_matches_release(self):
        packages = [p for p in self.lock['package'] if p['name'] == 'aiorchestrator']
        self.assertEqual(len(packages), 1)
        self.assertEqual(packages[0]['version'], self.project['project']['version'])
        self.assertEqual(packages[0]['source'], {'virtual': '.'})

    def test_import_identity_is_literal_and_matches_metadata(self):
        module = ast.parse((ROOT / 'orchestrator' / '__init__.py').read_text())
        values = [ast.literal_eval(node.value) for node in module.body
                  if isinstance(node, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == '__version__' for t in node.targets)]
        self.assertEqual(values, [self.project['project']['version']])

    def test_existing_python_and_runtime_packaging_contract(self):
        self.assertEqual(self.project['project']['requires-python'], '>=3.12,<3.13')
        self.assertEqual(self.lock['requires-python'], '==3.12.*')
        self.assertFalse(self.project['tool']['uv']['package'])


if __name__ == '__main__':
    unittest.main()
