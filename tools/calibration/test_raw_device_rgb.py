"""The complete RGB audit must detect a single changed channel and corrupt readback."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from raw_device_io import LABELS, compare_rgb


class CompleteRgbTest(unittest.TestCase):
    def test_pixel_bound_and_transport_integrity(self):
        with tempfile.TemporaryDirectory() as private:
            root = Path(private)
            fixtures = root / "fixtures.json"
            fixtures.write_text(json.dumps([{"label": name, "packedShape": [2, 2, 4]} for name in LABELS]))
            args = SimpleNamespace(left=root / "reference", right=root / "candidate", fixtures=fixtures,
                                   output=root / "result.json")
            for folder in (args.left, args.right):
                folder.mkdir()
                rows = []
                for label in LABELS:
                    data = bytearray(range(48))
                    if folder == args.right and label == LABELS[0]:
                        data[-1] += 1
                    (folder / f"{label}.rgb").write_bytes(data)
                    rows.append({"label": label, "rgbSha256": hashlib.sha256(data).hexdigest()})
                (folder / "timing.json").write_text(json.dumps({"graphSha256": "shared", "pairs": rows}))
            compare_rgb(args)
            result = json.loads(args.output.read_text())
            self.assertEqual(result[LABELS[0]], {"changedChannels": 1, "channels": 48, "p95NearestRank": 0, "max": 1})
            self.assertEqual(result[LABELS[1]]["max"], 0)
            (args.right / f"{LABELS[1]}.rgb").write_bytes(bytes(48))
            args.output = root / "corrupt.json"
            with self.assertRaisesRegex(ValueError, "readback"):
                compare_rgb(args)
            self.assertFalse(args.output.exists())


if __name__ == "__main__":
    unittest.main()
