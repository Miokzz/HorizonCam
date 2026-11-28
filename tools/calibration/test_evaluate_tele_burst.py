"""Regression checks for controlled chronological RAW burst comparisons."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from evaluate_tele_burst import (Region, check_registration, crop_jpeg, develop, evaluate,
                                 flat_noise, heldout_index, load_regions, oriented_region,
                                 paired_noise_interval)
from offline_burst import create_simulation, json_read, json_write, load_burst


class TeleBurstQualityTest(unittest.TestCase):
    def test_repeated_registration_must_match(self):
        known = {}
        first = {"index": 1, "accepted": True, "dxdy": [.3, -.2], "confidence": .8, "sha256": "fixture"}
        check_registration([first], known)
        check_registration([dict(first, dxdy=[.30000001, -.2])], known)
        for change in ({"dxdy": [.4, -.2]}, {"accepted": False}, {"sha256": "other"}, {"confidence": .4}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Registration changed"):
                check_registration([dict(first, **change)], known)

    def test_holdout_does_not_leak_into_comparisons(self):
        self.assertEqual([heldout_index(n) for n in (2, 3, 4, 5, 8, 16)], [1, 2, 3, 4, 4, 4])

    def test_native_jpeg_crop_agrees_with_rotated_raw_roi(self):
        shape = (64, 96)
        sensor = np.broadcast_to(np.arange(64 * 96, dtype=np.uint16).reshape(64, 96, 1),
                                 (*shape, 3)).copy()
        region = Region("printed", "edge", (34, 7, 38, 47))
        from compare_tele_raw import orient_rgb

        for orientation in range(1, 9):
            with self.subTest(orientation=orientation):
                jpeg = orient_rgb(sensor, orientation).copy()
                xywh = oriented_region(orientation, shape, region.xywh)
                crop = crop_jpeg(jpeg, np.eye(2, 3), xywh)
                np.testing.assert_array_equal(crop, orient_rgb(sensor[region.pixels], orientation))

    def test_flat_bayer_uses_sensor_phase_even_for_odd_roi_origin(self):
        raw = np.zeros((64, 64), np.float32)
        rng = np.random.default_rng(1)
        raw[::2, ::2] = rng.normal(0, 1, (32, 32))
        display = np.zeros((64, 64, 3), np.uint8)
        phases, display_noise = flat_noise(raw, display, Region("flat", "flat", (3, 5, 59, 55)))
        self.assertGreater(phases[0], .5)
        self.assertEqual(phases[1:], [0., 0., 0.])
        self.assertEqual(display_noise, 0.)
        interval = paired_noise_interval(np.arange(1, 9), np.arange(1, 9) / 2)
        self.assertEqual(interval, {"medianRatio": .5, "spatialBootstrap95": [.5, .5], "pairedTileCount": 8})

    def test_roi_names_are_unique_on_case_insensitive_filesystems(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "rois.json"
            rows = [{"name": name, "kind": "edge", "xywh": [2, 4, 40, 64]} for name in ("text", "Text")]
            json_write(path, rows)
            with self.assertRaisesRegex(ValueError, "Duplicate ROI"):
                load_regions(path, (100, 100))

    def test_controlled_run_uses_identical_prefixes_and_retains_motion_anchor(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            manifest, _, _, moving = create_simulation(folder, 517)
            synthetic = load_burst(manifest)
            frames = [synthetic.read(i)[:2] for i in range(5)]
            anchors, profile = frames[0]
            height, width = anchors.shape
            optics = SimpleNamespace(gain_field=lambda shape: np.ones(shape, np.float32))
            sensor = SimpleNamespace(optics=optics, orientation=1, color_matrix=np.eye(3, dtype=np.float32),
                                     color_calibration={})
            metadata = {"deviceModel": "fixture", "firmware": "fixture", "logicalCameraId": "0",
                        "physicalCameraId": "6", "focalLengthMm": 7, "iso": 100, "exposureNs": 10_000_000,
                        "sensorCropRegion": [0, 0, width, height], "nominalOpticalZoom": 3,
                        "jpeg": {"sha256": "fixture"}}
            capture = replace(synthetic, kind="capture", frames=[
                replace(frame, metadata=dict(metadata, pairId=f"fixture-{i}", frameNumber=i + 1,
                                             sensorTimestampNs=(i + 1) * 33_000_000))
                for i, frame in enumerate(synthetic.frames[:5])
            ])
            jpeg = develop(anchors, optics.gain_field(anchors.shape), sensor.color_matrix, 0., False)[0]
            ys, xs = moving[1]
            rois = folder / "rois.json"
            json_write(rois, [{"name": "known-leaving", "kind": "motion",
                               "xywh": [xs.start, ys.start, xs.stop - xs.start, ys.stop - ys.start]}])

            def read(_, index):
                return (*frames[index], sensor)

            with (patch("evaluate_tele_burst.load_burst", return_value=capture),
                  patch("evaluate_tele_burst.decode_jpeg", return_value=(jpeg, {})),
                  patch.object(type(capture), "read", read)):
                report = evaluate(manifest, folder / "results", roi_path=rois)

            variants = report["variants"]
            self.assertEqual([(row["count"], row["motionGate"]) for row in variants],
                             [(1, True), (2, True), (2, False), (3, True), (3, False), (4, True), (4, False)])
            for row in variants:
                self.assertEqual([r["sha256"] for r in row["frameEvidence"]],
                                 [f.sha256 for f in capture.frames[:row["count"]]])
                self.assertEqual(row["coverage"]["saturatedAnchorSitesChanged"], 0)
                self.assertGreater(row["coverage"]["saturatedAnchorSites"], 0)
                self.assertIsNotNone(row["heldOutRaw"])
            self.assertEqual(report["heldOut"]["sha256"], capture.frames[4].sha256)
            self.assertEqual(report["heldOut"]["index"], 4)
            motion = report["manualMotionRegions"]["known-leaving"][-1]
            self.assertLess(motion["gatedBayerRmsChangeVsAnchor"], .15 * motion["ungatedBayerRmsChangeVsAnchor"])
            self.assertEqual(motion["gatedEffectiveFramesMedian"], 1.)
            self.assertLess(variants[-2]["flatTiles"]["displayLumaVsAnchor"]["medianRatio"], .7)
            self.assertTrue((folder / "results/known-leaving.png").is_file())
            self.assertEqual(json_read(folder / "results/quality-report.json")["heldOut"]["index"], 4)


if __name__ == "__main__":
    unittest.main()
