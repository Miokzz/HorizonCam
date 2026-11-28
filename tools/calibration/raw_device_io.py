"""Prepare private RAW inputs and score Android RAW benchmark outputs on the host."""

import argparse
import json
from pathlib import Path
import struct

import cv2
import numpy as np

from compare_tele_raw import decode_jpeg, file_digest, orient_rgb, require, validate_manifest
from tele_raw_isp import compare_display, malvar, phases, read_sensor, render, save_display


MODEL_SHA = "5071b54120e71c0dae7669efff1cbc4862cb8fba377bcd33a90f558e7ade820b"
LABELS = ("detail-a", "detail-b", "flat-a", "flat-b")


def packed(mosaic):
    return np.stack([mosaic[site] for _, _, _, site in phases()], axis=-1)


def unpacked(planes):
    mosaic = np.empty((planes.shape[0] * 2, planes.shape[1] * 2), np.float32)
    for i, (_, _, _, site) in enumerate(phases()):
        mosaic[site] = planes[..., i]
    return mosaic


def prepare(args):
    require(args.model.stat().st_size == 27_620 and file_digest(args.model) == MODEL_SHA,
            "The canonical RAW network differs from checkpoint 0712e96")
    training = json.loads(args.training.read_text(encoding="utf-8"))
    scale = np.asarray(training["flatVarianceScaleRgb"], np.float32).reshape(3, 1)
    require(np.all(np.isfinite(scale) & (scale >= .1) & (scale <= 10)), "Invalid noise calibration")
    args.out.mkdir(parents=True, exist_ok=False)
    rows = []
    for label in LABELS:
        pair = getattr(args, label.replace("-", "_")).resolve()
        manifest = validate_manifest(pair)
        sensor = read_sensor(pair, manifest)
        plane = packed(sensor.mosaic)
        height, width, _ = plane.shape
        profile = (sensor.noise_profile * scale)[[color for _, _, color, _ in phases()]]
        maps = sorted(sensor.optics.gain_tables(), key=lambda gain: gain.phase)
        require([gain.phase for gain in maps] == [(0, 0), (0, 1), (1, 0), (1, 1)], "Incomplete tele GainMaps")
        path = args.out / f"{label}.rawbench"
        with path.open("xb") as out:
            out.write(struct.pack("<4sIII", b"HRW1", height, width, sensor.orientation))
            out.write(profile.astype("<f4").tobytes())
            out.write(sensor.color_matrix.astype("<f4").tobytes())
            for gain in maps:
                out.write(struct.pack("<2i4d", *gain.samples.shape, *gain.spacing, *gain.origin))
                out.write(gain.samples.astype("<f4").tobytes())
            plane.astype("<f4", copy=False).tofile(out)
        rows.append({"label": label, "pairId": manifest["pairId"], "fixtureSha256": file_digest(path),
                     "originalPair": str(pair), "packedShape": list(plane.shape)})
    (args.out / "fixtures.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


def parity(observed, reference):
    difference = np.abs(observed.astype(np.float32) - reference)
    return {"mae": float(difference.mean()), "p95": float(np.percentile(difference, 95)),
            "max": float(difference.max())}


def recorded_pairs(directory):
    record = json.loads((directory / "timing.json").read_text(encoding="utf-8"))
    return {item["label"]: item for item in record["pairs"]}


def compare_implementations(args, reference_implementation="java", candidate_implementation="native"):
    fixtures = json.loads(args.fixtures.read_text(encoding="utf-8"))
    output = {}
    for mode in args.modes:
        reference_run = args.runs / reference_implementation / mode
        candidate_run = args.runs / candidate_implementation / mode
        earlier, optimized = recorded_pairs(reference_run), recorded_pairs(candidate_run)
        require(earlier.keys() == optimized.keys(), "A/B runs need identical fixtures")
        mode_data = {}
        for row in fixtures:
            label = row["label"]
            if label not in earlier:
                continue
            shape = tuple(row["packedShape"])
            reference = reference_run / f"{label}.f32"
            candidate = candidate_run / f"{label}.f32"
            size = int(np.prod(shape)) * 4
            require(reference.stat().st_size == candidate.stat().st_size == size, "RAW output size differs")
            identical = file_digest(reference) == file_digest(candidate)
            difference = {"mae": 0., "p95": 0., "max": 0.}
            if not identical:
                a = np.memmap(reference, dtype="<f4", mode="r", shape=shape)
                b = np.memmap(candidate, dtype="<f4", mode="r", shape=shape)
                difference = parity(b, a)
            rgb_equal = earlier[label]["rgbSha256"] == optimized[label]["rgbSha256"]
            mode_data[label] = {"rawBitwiseEqual": identical, "androidRgbBitwiseEqual": rgb_equal,
                                "rawDifference": difference}
            reference_rgb, candidate_rgb = [run / f"{label}.rgb" for run in (reference_run, candidate_run)]
            if reference_rgb.is_file() and candidate_rgb.is_file():
                rgb_size = int(np.prod(shape)) * 3
                require(reference_rgb.stat().st_size == candidate_rgb.stat().st_size == rgb_size,
                        "Android RGB output size differs")
                reference_pixels, candidate_pixels = [np.memmap(rgb, dtype=np.uint8, mode="r")
                                                       for rgb in (reference_rgb, candidate_rgb)]
                mode_data[label]["androidRgbDifference"] = parity(candidate_pixels, reference_pixels)
        require(mode_data.keys() == earlier.keys(), "Unrecognized A/B fixture")
        output[mode] = mode_data
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(output, indent=2, allow_nan=False) + "\n")


def compare_rgb(args):
    """Compare every delivered RGB byte, including the border, in bounded memory."""
    fixtures = json.loads(args.fixtures.read_text(encoding="utf-8"))
    runs = [json.loads((folder / "timing.json").read_text(encoding="utf-8")) for folder in (args.left, args.right)]
    require(runs[0]["graphSha256"] == runs[1]["graphSha256"], "Model digests differ")
    hashes = [{pair["label"]: pair["rgbSha256"] for pair in run["pairs"]} for run in runs]
    labels = {fixture["label"] for fixture in fixtures}
    require(len(fixtures) == len(LABELS) and labels == set(LABELS) == hashes[0].keys() == hashes[1].keys()
            and all(len(run["pairs"]) == len(LABELS) for run in runs),
            "The comparison requires all four unique fixture outputs")
    report = {}
    for fixture in fixtures:
        label = fixture["label"]
        size = int(np.prod(fixture["packedShape"])) * 3
        images = []
        for index, folder in enumerate((args.left, args.right)):
            path = folder / f"{label}.rgb"
            require(path.stat().st_size == size and file_digest(path) == hashes[index][label],
                    f"RGB readback does not match device evidence for {label}")
            images.append(np.memmap(path, mode="r", dtype=np.uint8))
        histogram = np.zeros(256, np.int64)
        for start in range(0, size, 1 << 20):
            span = slice(start, start + (1 << 20))
            diff = np.abs(images[0][span].astype(np.int16) - images[1][span])
            histogram += np.bincount(diff, minlength=256)
        report[label] = {"channels": size, "changedChannels": int(size - histogram[0]),
                         "p95NearestRank": int(histogram.cumsum().searchsorted(np.ceil(.95 * size))),
                         "max": int(np.flatnonzero(histogram)[-1])}
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(report, target, indent=2)
        target.write("\n")


def pytorch_reference(fixture, shape, model):
    # HRW1 stores calibrated noise coefficients in packed CFA order immediately
    # after its header and packed FP32 photosites at the end of the file.
    from tele_raw_restore import PHASE_CHANNELS, predict_tiled, restore, torch_invoke
    with fixture.open("rb") as stream:
        magic, height, width, _ = struct.unpack("<4sIII", stream.read(16))
        require(magic == b"HRW1" and tuple(shape) == (height, width, 4), "Fixture geometry differs")
        phase_profile = np.frombuffer(stream.read(32), dtype="<f4").reshape(4, 2)
    profile = np.empty((3, 2), dtype=np.float32)
    profile[PHASE_CHANNELS] = phase_profile
    require(np.array_equal(profile[PHASE_CHANNELS], phase_profile), "Unequal green noise profiles")
    offset = fixture.stat().st_size - int(np.prod(shape)) * 4
    planes = np.memmap(fixture, dtype="<f4", mode="r", offset=offset, shape=tuple(shape))
    prediction, sigma = predict_tiled(planes, profile, lambda patch: torch_invoke(model, patch))
    return restore(planes, prediction, sigma, guarded=False)


def score(args):
    require(args.modes[0] == "cpu" and len(set(args.modes)) == len(args.modes),
            "List each mode once, starting with CPU")
    require(not args.output.exists(), "Choose a new report path")
    runs = {mode: json.loads((args.runs / mode / "timing.json").read_text(encoding="utf-8")) for mode in args.modes}
    graph_sha = runs["cpu"]["graphSha256"]
    require(all(run["graphSha256"] == graph_sha for run in runs.values()), "Backend runs used different weights")
    model = None
    if args.weights:
        import torch
        from tele_raw_restore import load_network
        export = json.loads(args.export_report.read_text(encoding="utf-8"))
        require(graph_sha == export["graphSha256"] and file_digest(args.weights) == export["weightsSha256"],
                "PyTorch weights and device graph must match the recorded export")
        torch.set_num_threads(2)
        model = load_network(args.weights)
    renders = args.output.with_name(args.output.stem + "-images")
    renders.mkdir()
    manifest_rows = json.loads(args.fixtures.read_text(encoding="utf-8"))
    rows = []
    for row in manifest_rows:
        label, pair = row["label"], Path(row["originalPair"])
        manifest = validate_manifest(pair)
        require(row["pairId"] == manifest["pairId"], "Original DNG pair changed")
        sensor = read_sensor(pair, manifest)
        jpeg, _ = decode_jpeg(pair / "source.jpg", manifest)
        baseline_dir = args.baseline / label
        baseline = cv2.cvtColor(cv2.imread(str(baseline_dir / "mhc-wiener-gainmap.png")), cv2.COLOR_BGR2RGB)
        flat = label.startswith("flat")
        gains = sensor.optics.gain_field(sensor.mosaic.shape)
        cpu_data = np.memmap(args.runs / "cpu" / f"{label}.f32", dtype="<f4", mode="r", shape=tuple(row["packedShape"]))
        image_display_cpu = None
        unfiltered, _ = render(orient_rgb(malvar(sensor.mosaic * gains) @ sensor.color_matrix.T, sensor.orientation), 1.5)
        entry = {"setting": label, "graphSha256": graph_sha, "classical": compare_display(baseline, jpeg, flat),
                 "singleMhcGainMap": compare_display(unfiltered, jpeg, flat), "outputs": {}}
        if model is not None:
            fixture = args.fixtures.parent / f"{label}.rawbench"
            require(file_digest(fixture) == row["fixtureSha256"], "Fixture hash differs from the device input")
            entry["cpuRawVsPyTorch"] = parity(cpu_data, pytorch_reference(fixture, row["packedShape"], model))
        destination = renders / label
        destination.mkdir()
        for mode in args.modes:
            source = args.runs / mode / f"{label}.f32"
            values = np.memmap(source, dtype="<f4", mode="r", shape=tuple(row["packedShape"]))
            require(np.isfinite(values).all() and source.stat().st_size == values.nbytes, "Invalid Android output")
            linear = malvar(unpacked(values) * gains) @ sensor.color_matrix.T
            display, clipping = render(orient_rgb(linear, sensor.orientation), 1.5)
            if mode == "cpu":
                image_display_cpu = display
            require(image_display_cpu is not None, "CPU must be the first mode")
            evidence = {"rawParityVsCpu": parity(values, cpu_data),
                        "displayParityVsCpu": parity(display, image_display_cpu), "clipFraction": clipping,
                        **compare_display(display, jpeg, flat)}
            evidence["numericPrecisionGate"] = (evidence["rawParityVsCpu"]["p95"] <= 1 / 958.67 and
                                                evidence["displayParityVsCpu"]["p95"] <= 1)
            if mode == "cpu" and graph_sha == MODEL_SHA:
                pytorch = cv2.imread(str(baseline_dir / "neural-residual.png"))
                if pytorch is not None:
                    evidence["displayParityVsLabPyTorch"] = parity(display, cv2.cvtColor(pytorch, cv2.COLOR_BGR2RGB))
            device_rgb = args.runs / mode / f"{label}.rgb"
            if device_rgb.is_file():
                rgb = np.fromfile(device_rgb, dtype=np.uint8).reshape((*sensor.mosaic.shape, 3))
                require(sensor.orientation == 1, "Device RGB parity requires unrotated reference")
                evidence["deviceIspParityVsHost"] = parity(rgb, display)
            save_display(destination / f"{mode}.png", display)
            entry["outputs"][mode] = evidence
        rows.append(entry)
    args.output.write_text(json.dumps(rows, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)
    prep = sub.add_parser("prepare")
    for name in (*LABELS, "model", "training", "out"):
        prep.add_argument(f"--{name}", type=Path, required=True)
    prep.set_defaults(action=prepare)
    report = sub.add_parser("score")
    for name in ("fixtures", "baseline", "runs", "output"):
        report.add_argument(f"--{name}", type=Path, required=True)
    report.add_argument("--modes", nargs="+", required=True)
    report.add_argument("--weights", type=Path, help="Evaluate the matching PyTorch model on each full fixture")
    report.add_argument("--export-report", type=Path, help="Export metadata containing both model digests")
    report.set_defaults(action=score)
    compare = sub.add_parser("compare")
    for name in ("fixtures", "runs", "output"):
        compare.add_argument(f"--{name}", type=Path, required=True)
    compare.add_argument("--modes", nargs="+", required=True)
    compare.add_argument("--reference", default="java", choices=("java", "native"))
    compare.add_argument("--candidate", default="native", choices=("native", "resident", "resident-direct"))
    compare.set_defaults(action=lambda args: compare_implementations(args, args.reference, args.candidate))
    rgb = sub.add_parser("compare-rgb", help="Verify archived RGB snapshots against device digests and compare all pixels")
    for name in ("fixtures", "left", "right", "output"):
        rgb.add_argument(f"--{name}", type=Path, required=True)
    rgb.set_defaults(action=compare_rgb)
    args = parser.parse_args()
    if args.action is score and bool(args.weights) != bool(args.export_report):
        parser.error("Use --weights and --export-report together")
    args.action(args)
