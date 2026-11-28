from copy import deepcopy
import unittest

from capture_tele_burst import check_container, check_exif_times, check_pair, verified_burst


class CaptureTeleBurstTest(unittest.TestCase):
    session = "00000000-0000-4000-8000-000000000001"

    def setUp(self):
        self.frames = [
            {"source": f"quality-pair-00000000-0000-4000-8000-{i + 2:012d}",
             "pairId": f"00000000-0000-4000-8000-{i + 2:012d}",
             "sensorTimestampNs": 100_000_000 * (i + 1), "frameNumber": 42 + i}
            for i in range(3)
        ]
        self.provenance = {"captureSessionId": self.session, "captureSequenceId": 2, "iso": 700,
                           "exposureNs": 30_000_000, "awbGainsRggb": [2., 1., 1., 1.5],
                           "awbTransform": [[[1, 1], [0, 1], [0, 1]],
                                            [[0, 1], [1, 1], [0, 1]], [[0, 1], [0, 1], [1, 1]]]}
        self.container = {"schemaVersion": 1, "kind": "capture", "cfa": "GBRG", "reference": 0,
                          "frames": self.frames, "provenance": self.provenance}

    def test_completion_requires_one_instrumentation_marker_and_matching_count(self):
        log = f"HC_RAW_BURST privateBurst={self.session} count=3 sequenceId=2 equalTimestamps=true\n"
        passed = "OK (1 test)\n"
        self.assertEqual(verified_burst(log + passed, 3), (self.session, 2))
        self.assertEqual(verified_burst(log.replace("count=3", "count=5") + passed, 5), (self.session, 2))
        with self.assertRaises(ValueError):
            verified_burst(log.replace("count=3", "count=6") + passed, 6)
        for candidate, count in ((log + passed, 4), (log + log + passed, 3), (log + "OK (0 tests)", 3)):
            with self.assertRaises(ValueError):
                verified_burst(candidate, count)

    def test_container_rejects_reordered_frames_and_indirect_sources(self):
        self.assertEqual(check_container(self.container, self.session, 2, 3), self.frames)
        for key, value in (("frameNumber", 44), ("sensorTimestampNs", 10), ("source", "../pair")):
            with self.subTest(key=key):
                bad = deepcopy(self.container)
                bad["frames"][1][key] = value
                with self.assertRaises(ValueError):
                    check_container(bad, self.session, 2, 3)

    def test_pair_rejects_other_session_timestamp_or_white_balance(self):
        entry = self.frames[0]
        timestamp = entry["sensorTimestampNs"]
        manifest = dict(self.provenance, sensorTimestampNs=timestamp, physicalResultTimestampNs=timestamp,
                        captureStartedTimestampNs=timestamp + 1, frameNumber=entry["frameNumber"], burstIndex=0,
                        schemaVersion=1, pairId=entry["pairId"], deviceModel="SM-S9210",
                        logicalCameraId="0", physicalCameraId="6",
                        dng={"filename": "source.dng", "bytes": 128, "timestampNs": timestamp, "sha256": "a" * 64},
                        jpeg={"filename": "source.jpg", "bytes": 64, "timestampNs": timestamp, "sha256": "b" * 64})
        check_pair(manifest, entry, self.provenance, 0)
        for key, value in (("captureSessionId", "wrong"), ("captureSequenceId", 3),
                           ("sensorTimestampNs", timestamp + 1), ("physicalResultTimestampNs", timestamp + 1),
                           ("awbGainsRggb", [2., 1.5, 1., 1.5])):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    check_pair(dict(manifest, **{key: value}), entry, self.provenance, 0)

    def test_exif_wall_time_checks_retained_capture_values(self):
        exif = {36867: b"2026:11:26 10:12:03\0", 37521: "412087", 36881: "-03:00"}
        record = {"filename": "source.jpg", "exifCaptureTime": {
            "dateTimeOriginal": "2026:11:26 10:12:03", "subSecTimeOriginal": "412087",
            "offsetTimeOriginal": "-03:00"}}
        check_exif_times(record, lambda key, tag: exif[tag])
        exif[37521] = "412088"
        with self.assertRaises(ValueError):
            check_exif_times(record, lambda key, tag: exif[tag])


if __name__ == "__main__":
    unittest.main()
