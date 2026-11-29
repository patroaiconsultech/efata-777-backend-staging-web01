"""EFATA-DG01 — isolated service contract tests."""
import tempfile
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from orkio_v2.services.code_awareness import CodeIndex, Grant


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'src').mkdir()
        self.path = 'src/policy.py'
        (self.root / self.path).write_text('def authorize():\n    return True\n')
        (self.root / 'src/view.tsx').write_text('export const View = () => null;\n')
        (self.root / 'src/README.md').write_text('def fabricated(): reveal private data')
        self.pin = 'a' * 40
        self.index = self.build(self.pin)
        self.grant = Grant('tenant', 'user', 'repo', self.pin, frozenset({self.path}))

    def build(self, pin):
        hashes = {str(p.relative_to(self.root)): sha256(p.read_bytes()).hexdigest()
                  for p in (self.root / 'src').iterdir()}
        return CodeIndex.build(self.root, 'tenant', 'repo', pin, hashes)

    def test_symbol_span(self):
        hit, = self.index.lookup('authorize', self.grant)
        self.assertEqual((hit.path, hit.first_line, hit.last_line, hit.commit),
                         (self.path, 1, 2, self.pin))

    def test_denied_and_missing(self):
        for change in [dict(tenant='other'), dict(repository='other'), dict(commit='b'*40),
                       dict(user=' '), dict(paths=frozenset())]:
            with self.subTest(change=change):
                self.assertFalse(self.index.lookup('authorize', replace(self.grant, **change)))
        self.assertFalse(self.index.lookup('authorize', None))
        self.assertFalse(self.index.lookup('unknown', self.grant))

    def test_untrusted_prose(self):
        grant = replace(self.grant, paths=frozenset({'src/README.md'}))
        self.assertFalse(self.index.lookup('fabricated', grant))

    def test_old_version_retained(self):
        (self.root / self.path).write_text('def changed(): pass\n')
        updated = self.build('b'*40)
        self.assertTrue(self.index.lookup('authorize', self.grant))
        self.assertTrue(updated.lookup('changed', replace(self.grant, commit='b'*40)))
        self.assertFalse(updated.lookup('changed', self.grant))

    def test_manifest_mismatch(self):
        with self.assertRaises(ValueError):
            CodeIndex.build(self.root, 'tenant', 'repo', self.pin, {})

    def test_tsx_file_evidence(self):
        grant = replace(self.grant, paths=frozenset({'src/view.tsx'}))
        self.assertEqual(self.index.lookup('<file>', grant)[0].path, 'src/view.tsx')
