from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

from paired_triplet import center_crop, file_digest, validate_replay


class PairedTripletTest(unittest.TestCase):
    def test_crop_uses_android_round_half_up_and_floor_origin(self):
        image = np.arange(7 * 13).reshape(7, 13)
        self.assertTrue(np.array_equal(image[1:5, 3:10], center_crop(image, 2)))
        with self.assertRaises(ValueError):
            center_crop(image, float("nan"))

    def test_rejects_other_shots_changed_order_dropped_frames_or_another_jpeg(self):
        with TemporaryDirectory() as private:
            final = Path(private) / "final.jpg"
            final.write_bytes(b"fixed final")
            inputs = [{"sha256": value} for value in ("a", "b", "c")]
            frames = [SimpleNamespace(metadata={"jpeg": row}) for row in inputs]
            report = dict(inputs=inputs, requestedFrames=3, frames=3, publishedRows=1, zoom=30., crop=10.3462,
                          jpegSha256=file_digest(final))
            validate_replay(report, frames, final, 30, 10.3462)
            for changes in ({"inputs": inputs[::-1]}, {"frames": 2}, {"publishedRows": 2}, {"jpegSha256": "other"},
                            {"crop": 10.}, {"zoom": 29}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    validate_replay(report | changes, frames, final, 30, 10.3462)


if __name__ == "__main__":
    unittest.main()
