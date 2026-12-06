"""Replay the first three same-exposure tele pairs as Bayer and through the field APK's JPEG worker."""
import argparse
from dataclasses import replace
import json
import math
from pathlib import Path
import re
import subprocess
import uuid

import cv2
import numpy as np
from PIL import Image

from capture_tele_raw import PACKAGE, RUNNER
from compare_tele_raw import describe_pixels, file_digest, orient_rgb, require
from offline_burst import fuse, json_write, load_burst
from tele_raw_isp import malvar, render, save_display


def center_crop(image, ratio):
    require(math.isfinite(ratio) and ratio >= 1, "Invalid crop factor")
    height, width = image.shape[:2]
    w, h = (max(1, math.floor(size / ratio + .5)) for size in (width, height))
    x, y = (width - w) // 2, (height - h) // 2
    return image[y:y + h, x:x + w]


def replay(adb, serial, directory, frames, zoom, crop):
    def call(*commands, **kwargs):
        return subprocess.run([adb, "-s", serial, *commands], check=True, timeout=140, **kwargs)

    require(call("shell", "getprop", "ro.product.model", capture_output=True).stdout.strip() == b"SM-S9210",
            "Select the Galaxy S24 by its current wireless serial")
    fixture = "paired-" + uuid.uuid4().hex
    remote = "files/fusion-perf/" + fixture
    call("shell", "run-as", PACKAGE, "mkdir", "-p", "files/fusion-perf")
    call("shell", "run-as", PACKAGE, "mkdir", remote)
    for frame, name in zip(frames, ("reference.jpg", "extra1.jpg", "extra2.jpg"), strict=True):
        path = remote + "/" + name
        session = uuid.UUID(frame.metadata["captureSessionId"])
        pair = uuid.UUID(frame.metadata["pairId"])
        retained = f"cache/quality-burst-{session}/quality-pair-{pair}/source.jpg"
        cached = subprocess.run([adb, "-s", serial, "shell", "run-as", PACKAGE, "test", "-r", retained],
                                timeout=15, check=False)
        if cached.returncode == 0:
            call("shell", "run-as", PACKAGE, "cp", retained, path)
        else:
            # Binary adb push avoids a PTY and preserves JPEG bytes on Windows.
            stage = "/data/local/tmp/" + fixture
            call("shell", "mkdir", "-m", "700", stage)
            try:
                call("push", str(frame.source / "source.jpg"), stage + "/" + name)
                call("shell", f"cat {stage}/{name} | run-as {PACKAGE} sh -c 'cat > {path}'")
            finally:
                call("shell", "rm", "-f", stage + "/" + name)
                call("shell", "rmdir", stage)
        hashed = call("shell", "run-as", PACKAGE, "sha256sum", path, capture_output=True)
        require(hashed.stdout.decode().split()[0] == frame.metadata["jpeg"]["sha256"], "Transport digest mismatch")
    run = call("shell", "am", "instrument", "-w", "-e", "fusionPublish", "yes", "-e", "fusionFixture", fixture,
               "-e", "fusionRun", "paired", "-e", "zoom", str(zoom), "-e", "crop", str(crop),
               "-e", "expectedFrames", "3", "-e", "class",
               "com.miokzz.horizoncam.PhotoFusionPerformanceTest#publishSamePrivateBurst", RUNNER, capture_output=True)
    (directory / "instrumentation.txt").write_bytes(run.stdout + run.stderr)
    require(re.search(rb"(?m)^OK \(1 test\)\s*$", run.stdout), "JPEG replay failed; inspect instrumentation.txt")
    for name in ("final.jpg", "report.json"):
        with (directory / name).open("xb") as out:
            call("exec-out", "run-as", PACKAGE, "cat", remote + "/publication-paired/" + name, stdout=out)


def validate_replay(report, frames, final, zoom, crop):
    require([row["sha256"] for row in report["inputs"]] == [frame.metadata["jpeg"]["sha256"] for frame in frames]
            and report["requestedFrames"] == report["frames"] == 3 and report["publishedRows"] == 1
            and file_digest(final) == report["jpegSha256"], "JPEG replay must match the three paired originals")
    require(math.isclose(crop, report["crop"], rel_tol=1e-6) and report["zoom"] == zoom, "Replay zoom or crop differs")


def run(args):
    burst = load_burst(args.manifest)
    require(burst.kind == "capture" and burst.reference == 0 and len(burst.frames) >= 3, "Expected a real tele triplet")
    require(math.isfinite(args.zoom) and 8 <= args.zoom <= 30 and math.isfinite(args.crop) and args.crop >= 1,
            "Invalid zoom or crop for the high zoom JPEG worker")
    require(math.isfinite(args.ev) and -8 <= args.ev <= 8, "Display exposure must be within +/-8 EV")
    frames = burst.frames[:3]
    args.out.mkdir(parents=True, exist_ok=False)
    jpeg_dir = args.replay
    if jpeg_dir is None:
        jpeg_dir = args.out
        replay(args.adb, args.serial, jpeg_dir, frames, args.zoom, args.crop)
    report = json.loads((jpeg_dir / "report.json").read_text(encoding="utf-8"))
    final = jpeg_dir / "final.jpg"
    validate_replay(report, frames, final, args.zoom, args.crop)
    result, sensor, ms = fuse(replace(burst, frames=frames))
    require(all(row["accepted"] for row in result.evidence), "RAW registration did not accept all three paired inputs")
    gains = sensor.optics.gain_field(result.mosaic.shape)
    linear = malvar(result.mosaic * gains) @ sensor.color_matrix.T
    display, _ = render(orient_rgb(linear, sensor.orientation), args.ev)
    native = center_crop(display, report["crop"])
    with Image.open(final) as image:
        jpeg = np.array(image.convert("RGB"))
    require((jpeg.shape[1], jpeg.shape[0]) == (report["width"], report["height"]), "JPEG geometry differs")
    require(abs((native.shape[1] / native.shape[0]) / (jpeg.shape[1] / jpeg.shape[0]) - 1) < .01,
            "The two routes have incompatible upright crops")
    # Use the native grid for comparison; do not attribute JPEG upscale dimensions to RAW evidence.
    matched = cv2.resize(jpeg, (native.shape[1], native.shape[0]), interpolation=cv2.INTER_AREA)
    save_display(args.out / "three-raw.png", native)
    # Declare sRGB via fixed EXIF. A freshly generated ICC profile includes
    # its creation time and would give identical JPEG pixels different hashes.
    exif = Image.Exif()
    exif[274] = 1
    exif[34665] = {40961: 1}
    Image.fromarray(native).save(args.out / "three-raw.jpg", quality=96, subsampling=0, exif=exif)
    save_display(args.out / "three-jpeg-native-grid.png", matched)
    comparison = describe_pixels(native, matched)
    json_write(args.out / "comparison.json", {"zoom": args.zoom, "crop": report["crop"], "rawEv": args.ev,
               "rawNativeShape": list(native.shape), "cameraWorkerJpegShape": list(jpeg.shape),
               "inputTimestampsNs": [f.metadata["sensorTimestampNs"] for f in frames],
               "inputRawSha256": [f.sha256 for f in frames], "inputJpegSha256": [f.metadata["jpeg"]["sha256"] for f in frames],
               "outputJpegSha256": report["jpegSha256"], "rawDisplayJpegSha256": file_digest(args.out / "three-raw.jpg"),
               "rawFusionHostMs": ms,
               "workerReplayMs": report["replayToPublicationObservedMs"], "registered": comparison})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--adb", default="adb")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--serial", help="Replay privately through the installed field instrumentation")
    source.add_argument("--replay", type=Path, help="Use an existing verified on-device replay offline")
    parser.add_argument("--crop", required=True, type=float, help="Measured residual from the photo framing record")
    parser.add_argument("--zoom", required=True, type=float)
    parser.add_argument("--ev", type=float, default=0)
    run(parser.parse_args())
