"""The package audit binds the OpenAL overlay and notices to its build receipt."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import madeira_openal as openal


class OpenALReceiptTests(unittest.TestCase):
    def test_receipt_rejects_missing_added_or_changed_packaged_files(self):
        with tempfile.TemporaryDirectory() as scratch:
            upstream = Path(scratch)
            app = upstream / 'Iridium.app'
            for name in openal.FILES:
                output = app / name
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(name.encode())
            contract = Mock()
            contract.read_regular.side_effect = lambda bundle, name: (bundle / name).read_bytes()
            with patch.object(openal.madeira_components, 'contract', return_value=contract), \
                 patch.object(openal, 'input_key', return_value='fixture'):
                receipt = openal.receipt_path(upstream)
                receipt.parent.mkdir()
                record = dict(schema=1, revision=openal.REVISION, key='fixture',
                              files=openal.component_files(upstream, app))
                receipt.write_text(json.dumps(record))
                self.assertEqual(openal.verify(upstream, app, 'fixture-sdk'), record)
                contract.check_binary.assert_any_call(
                    'i386-windows/OpenAL32.dll', b'openal/i386-windows/OpenAL32.dll')
                extra = app / 'openal/extra.dll'
                extra.touch()
                with self.assertRaisesRegex(ValueError, 'unexpected Madeira OpenAL binaries'):
                    openal.verify(upstream, app, 'fixture-sdk')
                extra.unlink()
                (app / openal.FILES[-1]).write_text('changed license')
                with self.assertRaisesRegex(ValueError, 'bundled files differ'):
                    openal.verify(upstream, app, 'fixture-sdk')
                (app / openal.FILES[0]).unlink()
                with self.assertRaisesRegex(ValueError, 'Missing or unexpected'):
                    openal.verify(upstream, app, 'fixture-sdk')
