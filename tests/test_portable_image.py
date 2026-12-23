import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verification import portable_image as image


class PortableImageTests(unittest.TestCase):
    def test_only_reuse_verified_lower_for_same_pin(self):
        with TemporaryDirectory() as tmp:
            lower = Path(tmp) / 'official.sqfs'
            record = lower.with_name('image.json')
            lower.write_bytes(b'clean')
            image.write(record, dict(ref='original', squashfs_sha256=image.digest(lower)))
            self.assertTrue(image.verified_lower(lower, record, 'original'))
            self.assertFalse(image.verified_lower(lower, record, 'other'))
            lower.write_bytes(b'corrupt')
            self.assertFalse(image.verified_lower(lower, record, 'original'))

    def test_wrong_layer_digest_never_used(self):
        pin = 'sha256:' + hashlib.sha256(b'original').hexdigest()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / pin[7:]).write_bytes(b'tampered')
            with patch.object(image, 'urlopen', return_value=io.BytesIO(b'modified')):
                with self.assertRaises(image.EngineUnavailable):
                    image.retrieve('programbench/task', root, 'blobs', pin, ['source.invalid'], 8)
            with patch.object(image, 'urlopen', return_value=io.BytesIO(b'original')):
                verified = image.retrieve('programbench/task', root, 'blobs', pin, ['source.invalid'], 8)
                self.assertEqual(verified.read_bytes(), b'original')

    def test_only_expired_unlocked_cache_reclaimed(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('retained', 'active', 'expired'):
                path = root / '.uml-v1' / name
                (path / 'cache').mkdir(parents=True)
                (path / 'lease.json').write_text(json.dumps({'expires': 200 if name == 'retained' else 50}))
                (path / 'evidence').touch()
            with image.locked(root / '.uml-v1/active'), patch.object(image.time, 'time', return_value=100):
                image.expire(root)
            for path in (root / '.uml-v1').iterdir():
                self.assertTrue((path / 'evidence').is_file())
                self.assertEqual((path / 'cache').exists(), path.name != 'expired')
