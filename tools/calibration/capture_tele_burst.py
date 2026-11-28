"""Export one private S24 tele RAW/JPEG burst, verify it and run offline fusion."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

import tifffile
from PIL import Image

from capture_tele_raw import (FILES, PACKAGE, PAIR, RUNNER, adb_command,
                              check_file, check_manifest, device_ready, read)
from compare_tele_raw import assert_image_geometry, check_photo_metadata, require
from offline_burst import load_burst


TEST = "com.miokzz.horizoncam.TeleRawPairFieldTest#capturePairedTeleBurst"
EXIF_TIME = {"dateTimeOriginal": 36867, "subSecTimeOriginal": 37521, "offsetTimeOriginal": 36881}


def verified_burst(log, count):
    records = re.findall(
        rf"(?m)^HC_RAW_BURST privateBurst=({PAIR}) count=([3-5]) sequenceId=(\d+) equalTimestamps=true\s*$", log)
    require(len(records) == 1 and re.search(r"(?m)^OK \(1 test\)\s*$", log),
            "Instrumentation did not confirm exactly one retained burst\n" + log)
    session, captured_count, sequence = records[0]
    require(int(captured_count) == count, "Instrumentation retained a different burst count")
    return session, int(sequence)


def check_container(container, session, sequence, count):
    require((container.get("schemaVersion"), container.get("kind"), container.get("cfa"),
             container.get("reference")) == (1, "capture", "GBRG", 0), "Invalid burst manifest")
    provenance = container["provenance"]
    require((provenance["captureSessionId"], provenance["captureSequenceId"]) == (session, sequence),
            "Burst manifest does not identify the verified capture session and sequence")
    frames = container["frames"]
    require(isinstance(frames, list) and len(frames) == count, "Unexpected burst frame count")
    ids, timestamps, frame_numbers = set(), [], []
    for entry in frames:
        pair_id, timestamp, frame = entry["pairId"], entry["sensorTimestampNs"], entry["frameNumber"]
        require(re.fullmatch(PAIR, pair_id) is not None and entry["source"] == f"quality-pair-{pair_id}",
                "Invalid burst pair path")
        require(type(frame) is int and frame >= 0 and type(timestamp) is int and timestamp > 0,
                "Invalid burst frame number or sensor timestamp")
        ids.add(pair_id)
        timestamps.append(timestamp)
        frame_numbers.append(frame)
    require(len(ids) == count and all(b == a + 1 for a, b in zip(frame_numbers, frame_numbers[1:])),
            "Burst frame numbers must be consecutive and pair IDs unique")
    require(all(a < b for a, b in zip(timestamps, timestamps[1:])) and timestamps[-1] - timestamps[0] <= 2e9,
            "Burst sensor timestamps are out of order or span over two seconds")
    return frames


def check_pair(manifest, entry, provenance, index):
    check_manifest(manifest, entry["pairId"])
    for key in ("captureSessionId", "captureSequenceId", "iso", "exposureNs", "awbTransform"):
        require(manifest[key] == provenance[key], f"Frame {index} changed {key}")
    gains = manifest["awbGainsRggb"]
    require(len(gains) == 4 and all(math.isfinite(value) and value > 0 for value in gains)
            and gains == provenance["awbGainsRggb"], f"Frame {index} changed applied AWB gains")
    require((manifest["burstIndex"], manifest["frameNumber"], manifest["sensorTimestampNs"],
             manifest["physicalResultTimestampNs"]) ==
            (index, entry["frameNumber"], entry["sensorTimestampNs"], entry["sensorTimestampNs"]),
            f"Frame {index} does not match its declared sequence position and physical timestamp")
    started = manifest["captureStartedTimestampNs"]
    require(type(started) is int and started > 0, f"Frame {index} lacks a capture-start callback timestamp")


def exif_text(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii")
    return str(value).strip("\x00 ")


def check_exif_times(record, lookup):
    for key, tag in EXIF_TIME.items():
        require(exif_text(record["exifCaptureTime"][key]) == exif_text(lookup(key, tag)),
                f"{record['filename']} EXIF {key} differs from the capture manifest")


def check_file_exif(pair, manifest):
    with Image.open(pair / FILES["jpeg"]) as source:
        require(source.format == "JPEG", "Expected a JPEG source")
        tags = source.getexif()
        assert_image_geometry(manifest["jpeg"], *source.size, int(tags.get(274, 1)), "JPEG")
        exif = tags.get_ifd(34665)
        photo = check_photo_metadata(manifest, exif.get(37386), exif.get(33434), exif.get(34855), "JPEG")
        require(all(value is not None for value in photo.values()), "Missing JPEG focal length or exposure EXIF")
        check_exif_times(manifest["jpeg"], lambda key, tag: exif.get(tag))
    with tifffile.TiffFile(pair / FILES["dng"]) as source:
        root = source.pages[0]
        exif_tag = root.tags.get(34665)
        exif = {key.casefold(): value for key, value in exif_tag.value.items()} if exif_tag else {}

        def lookup(key, tag):
            field = root.tags.get(tag)
            return field.value if field else exif.get(key.casefold())

        photo = check_photo_metadata(manifest, lookup("FocalLength", 37386), lookup("ExposureTime", 33434),
                                     lookup("ISOSpeedRatings", 34855), "DNG")
        require(all(value is not None for value in photo.values()), "Missing DNG focal length or exposure metadata")
        check_exif_times(manifest["dng"], lambda key, tag: lookup(key, tag) or (
            lookup("DateTime", 306) if key == "dateTimeOriginal" else None))


def capture(adb, serial, output, count):
    device_ready(adb, serial)
    log = read(adb, serial, "shell", "am", "instrument", "-w", "-e", "rawBurst", "yes",
               "-e", "rawBurstCount", str(count), "-e", "class", TEST, RUNNER, timeout=65).decode(errors="replace")
    session, sequence = verified_burst(log, count)
    remote = f"cache/quality-burst-{session}"
    export = ("exec-out", "run-as", PACKAGE, "cat")
    container_bytes = read(adb, serial, *export, f"{remote}/manifest.json")
    container = json.loads(container_bytes)
    frames = check_container(container, session, sequence, count)

    output.mkdir(parents=True, exist_ok=True)
    final = output / f"burst-{session}"
    with TemporaryDirectory(prefix=".tele-burst-", dir=output) as staging:
        burst = Path(staging) / final.name
        burst.mkdir()
        (burst / "instrumentation.txt").write_text(log, encoding="utf-8")
        for index, entry in enumerate(frames):
            name = entry["source"]
            pair = burst / name
            pair.mkdir()
            manifest_bytes = read(adb, serial, *export, f"{remote}/{name}/manifest.json")
            manifest = json.loads(manifest_bytes)
            check_pair(manifest, entry, container["provenance"], index)
            for kind, filename in FILES.items():
                path = pair / filename
                with path.open("xb") as destination:
                    subprocess.run(adb_command(adb, serial, *export, f"{remote}/{name}/{filename}"),
                                   stdout=destination, check=True, timeout=45)
                check_file(path, manifest[kind])
            check_file_exif(pair, manifest)
            (pair / "manifest.json").write_bytes(manifest_bytes)
        manifest = burst / "manifest.json"
        manifest.write_bytes(container_bytes)
        load_burst(manifest)
        require(not final.exists(), f"Host burst already exists: {final}")
        burst.rename(final)
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"))
    parser.add_argument("--out", required=True, type=Path, help="Private parent directory for the export")
    parser.add_argument("--count", required=True, type=int, choices=(3, 4, 5),
                        help="Frame count selected from measured paired cadence")
    parser.add_argument("--display-ev", type=float, default=0.)
    args = parser.parse_args()
    if not math.isfinite(args.display_ev) or not -12 <= args.display_ev <= 12:
        parser.error("display EV must be finite in [-12, 12]")
    try:
        burst = capture(args.adb, args.serial, args.out.resolve(), args.count)
        print(f"Verified burst: {burst}", flush=True)
        subprocess.run([sys.executable, str(Path(__file__).with_name("offline_burst.py")), "fuse",
                        str(burst / "manifest.json"), "--out", str(burst / "fusion"),
                        "--display-ev", str(args.display_ev)], check=True)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Burst export or fusion failed: {error}", file=sys.stderr)
        return 1
    print(f"Fusion: {burst / 'fusion'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
