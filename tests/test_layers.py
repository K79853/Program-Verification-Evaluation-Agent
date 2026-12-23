import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from verification import layers


class LayerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.archives = []

    def layer(self, files):
        name = self.folder / (str(len(self.archives)) + '.tar.gz')
        self.archives.append(name)
        with tarfile.open(name, mode='w:gz') as out:
            for path, data in files:
                info = tarfile.TarInfo(path)
                info.uid = 1000
                if data is None:
                    info.type = tarfile.DIRTYPE
                elif isinstance(data, tuple):
                    info.type, info.linkname = data
                else:
                    info.size = len(data)
                out.addfile(info, io.BytesIO(data) if isinstance(data, bytes) else None)

    def merge(self):
        out = io.BytesIO()
        layers.stream(self.archives, out)
        out.seek(0)
        return tarfile.open(fileobj=out)

    def test_overrides_and_whiteouts(self):
        self.layer([('a', b'old'), ('d', None), ('d/old', b'old'), ('keep', b'k'),
                    ('more/a', b'a'), ('remove', b'x')])
        self.layer([('./a', b'new'), ('d/new', b'n'), ('d/.wh..wh..opq', b''),
                    ('.wh.more', b''), ('.wh.remove', b'')])
        with self.merge() as archive:
            self.assertCountEqual(archive.getnames(), ['d', 'keep', 'a', 'd/new'])
            self.assertEqual(archive.extractfile('a').read(), b'new')
            self.assertEqual(archive.getmember('a').uid, 1000)

    def test_preserve_image_links_without_following_host_paths(self):
        self.layer([('tool', b'contents'), ('copy', (tarfile.LNKTYPE, 'tool')),
                    ('dir', (tarfile.SYMTYPE, '/etc'))])
        with self.merge() as archive:
            self.assertTrue(archive.getmember('dir').issym())
            self.assertEqual(archive.extractfile('copy').read(), b'contents')

    def test_unsafe_paths(self):
        for name in ('../escape', '/absolute', 'a/../../x'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                layers.relative(name)

    def test_unresolved_link_fails_closed(self):
        self.layer([('copy', (tarfile.LNKTYPE, 'missing'))])
        with self.assertRaises(ValueError):
            self.merge()

    def test_private_staging_consumed_after_last_reference(self):
        self.layer([('tool', b'contents')])
        layers_used_twice = self.archives * 2
        other = self.folder / 'unrelated'
        other.touch()
        out = io.BytesIO()
        layers.stream(layers_used_twice, out, consume=True)
        self.assertFalse(self.archives[0].exists())
        self.assertTrue(other.exists())
        out.seek(0)
        with tarfile.open(fileobj=out) as archive:
            self.assertEqual(archive.extractfile('tool').read(), b'contents')

    def test_consumption_does_not_change_another_hardlink(self):
        from unittest.mock import patch
        self.layer([('file', b'visible')])
        alias = self.folder / 'managed-elsewhere'
        alias.hardlink_to(self.archives[0])
        before = alias.read_bytes()
        with patch.object(layers.FinalRead, 'BLOCK', 1), patch.object(layers.subprocess, 'run') as punch:
            layers.stream(self.archives, io.BytesIO(), consume=True)
        punch.assert_not_called()
        self.assertEqual(alias.read_bytes(), before)

    def test_unavailable_space_reclamation_does_not_interrupt_tar(self):
        from unittest.mock import patch
        self.layer([('file', b'visible')])
        result = io.BytesIO()
        with (patch.object(layers.FinalRead, 'BLOCK', 1),
              patch.object(layers.subprocess, 'run', side_effect=FileNotFoundError) as punch):
            layers.stream(self.archives, result, consume=True)
        punch.assert_called_once()
        result.seek(0)
        with tarfile.open(fileobj=result) as archive:
            self.assertEqual(archive.extractfile('file').read(), b'visible')
