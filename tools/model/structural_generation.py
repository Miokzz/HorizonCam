"""Private host-only structural evaluation for the recorded CompVis 4x diffusion runs."""
import argparse
from dataclasses import dataclass
import hashlib
from itertools import combinations
import json
from pathlib import Path
import re
from time import perf_counter

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import distance_transform_edt, gaussian_filter, sobel
from skimage.feature import canny


REPO = Path(__file__).resolve().parents[2]
SCALE = 4
LEVELS = (25, 50, 75)
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
WEIGHTS = (1.0, 6.0, 2.0)
OCCLUDER = (116, 32, 144, 224)
VEINS = ((40, 0.44, 2), (103, 0.28, 3), (145, 0.23, 5))
RUN_NAME = re.compile(r"ldm-(\d+)-(\d+)\Z")


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def create_destination(directory):
    directory = directory.resolve()
    if directory.is_relative_to(REPO):
        raise ValueError("Keep generated images in a private directory outside the repository")
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def make_chart(directory):
    """A fixed analytical scene with a foreground bar occluding three strands."""
    directory = create_destination(directory)
    width = 256
    yy, xx = np.mgrid[:width, :width]
    pixels = np.broadcast_to([213, 220, 214], (width, width, 3)).copy()
    for intercept, slope, thickness in VEINS:
        line = np.abs(yy - (intercept + slope * (xx - 20))) < thickness / 2
        pixels[line & (xx >= 20) & (xx < 236)] = [61, 70, 64]
    x0, y0, x1, y1 = OCCLUDER
    pixels[y0:y1, x0:x1] = [233, 188, 139]
    chart = directory / "occlusion.png"
    Image.fromarray(pixels.astype(np.uint8)).save(chart)
    manifest = [{"id": "analytic-occlusion", "path": chart.name, "sha256": digest(chart),
                 "kind": "controlled-downsample", "side": width, "xy": [0.0, 0.0]}]
    (directory / "cases.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def read_rgb(path):
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB"), dtype=np.float32) / 255


def image8(rgb):
    return Image.fromarray(np.rint(np.clip(rgb, 0, 1) * 255).astype(np.uint8))


def resize_kernel(high, low):
    # Each row of the identity becomes a single-pixel impulse in Pillow's F mode.
    impulses = Image.fromarray(np.eye(high, dtype=np.float32))
    return np.asarray(impulses.resize((low, high), Image.Resampling.BICUBIC)).T


@dataclass
class BicubicProjection:
    vertical: np.ndarray
    horizontal: np.ndarray
    vertical_pseudoinverse: np.ndarray
    horizontal_pseudoinverse: np.ndarray

    @classmethod
    def for_shape(cls, low_shape):
        vertical, horizontal = [resize_kernel(length * SCALE, length) for length in low_shape]
        inverses = []
        for kernel in (vertical, horizontal):
            precise = kernel.astype(np.float64)
            inverses.append(np.linalg.solve(precise @ precise.T, precise).T.astype(np.float32))
        return cls(vertical, horizontal, *inverses)

    def reduce(self, rgb):
        channels = rgb.transpose(2, 0, 1)
        return (self.vertical @ channels @ self.horizontal.T).transpose(1, 2, 0)

    def project(self, estimate, measurement):
        residual = (measurement - self.reduce(estimate)).transpose(2, 0, 1)
        correction = self.vertical_pseudoinverse @ residual @ self.horizontal_pseudoinverse.T
        return estimate + correction.transpose(1, 2, 0)


def gradients(gray, scale=1.1):
    smooth = gaussian_filter(gray, scale)
    return np.stack([sobel(smooth, axis=axis) / 8 for axis in (0, 1)], axis=-1)


def gradient_distance(first, second, weights, normalization):
    difference = np.linalg.norm(first - second, axis=-1)
    return float(np.mean(difference * weights) / normalization)


def rank_candidates(small, base, candidates, operator):
    """Use only the degraded input and same-step cross-seed comparisons."""
    anchor = gradients(base @ LUMA)
    magnitude = np.linalg.norm(anchor, axis=-1)
    weights = np.clip(magnitude / 0.035, 0.1, 1.0)
    normalization = max(0.003, np.mean(magnitude * weights))
    features = {key: gradients(candidate @ LUMA) for key, candidate in candidates.items()}
    ranks = {}
    for key, rgb in candidates.items():
        peers = [other for other in candidates if other[0] == key[0] and other[1] != key[1]]
        if not peers:
            raise ValueError("Each step count needs at least two distinct seeds")
        evidence_error = gradient_distance(anchor, features[key], weights, normalization)
        distances = [gradient_distance(features[key], features[peer], weights, normalization)
                     for peer in peers]
        cycle = float(np.mean(np.abs(operator.reduce(rgb) - small)) * 255)
        rank = float(np.dot(WEIGHTS, (cycle, evidence_error, np.mean(distances))))
        ranks[key] = dict(cycleMae8Float=cycle, degradedGradientError=evidence_error,
                          sameStepGradientSpread=float(np.mean(distances)), rank=rank)
    return sorted(ranks, key=lambda key: (ranks[key]["rank"], key)), ranks


def masked_residual(base, selected, peers):
    """Add only same-sign, cross-seed luma detail supported by measured texture."""
    base_luma = base @ LUMA
    high_pass = []
    for candidate in (selected, *peers):
        residual = candidate @ LUMA - base_luma
        high_pass.append(residual - gaussian_filter(residual, 2.0))
    band = np.stack(high_pass)
    minimum = np.min(band, axis=0)
    maximum = np.max(band, axis=0)
    common = np.maximum(minimum, 0) + np.minimum(maximum, 0)
    gradients_squared = np.sum(gradients(base_luma) ** 2, axis=-1)
    local_texture = np.sqrt(gaussian_filter(gradients_squared, 3.0))
    texture = np.clip((local_texture - 0.002) / 0.016, 0, 1)
    strong_edges = np.clip((np.sqrt(gradients_squared) - 0.028) / 0.052, 0, 1)
    protected = np.clip(gaussian_filter(strong_edges, 1.1) * 2, 0, 1)
    mask = texture * (1 - 0.85 * protected)
    return (mask * common)[..., None], mask


def label(key):
    return f"ldm-{key[0]}-{key[1]}"


def variants(small, base, candidates, operator):
    rank_order, metadata = rank_candidates(small, base, candidates, operator)
    selected = rank_order[0]
    candidate = candidates[selected]
    peers = tuple(rgb for key, rgb in candidates.items() if key[0] == selected[0] and key != selected)
    residual, mask = masked_residual(base, candidate, peers)
    outputs = {"bicubic": base}
    for key, rgb in candidates.items():
        outputs[label(key)] = rgb
        for intensity in LEVELS:
            outputs[f"{label(key)}-blend-{intensity}"] = base + intensity / 100 * (rgb - base)
    outputs["bicubic-projected"] = operator.project(base, small)
    outputs["ranked-projected-100"] = operator.project(candidate, small)
    for intensity in (*LEVELS, 100):
        masked = base + intensity / 100 * residual
        outputs[f"masked-{intensity}"] = masked
        outputs[f"masked-projected-{intensity}"] = operator.project(masked, small)
        if intensity < 100:
            mixed = base + intensity / 100 * (candidate - base)
            outputs[f"ranked-projected-{intensity}"] = operator.project(mixed, small)
    return outputs, selected, metadata, mask


def edges(image, sigma=1.0):
    return canny(image @ LUMA, sigma=sigma, low_threshold=0.045, high_threshold=0.11)


def matching_edges(candidate, reference, tolerance=2):
    if not candidate.any() or not reference.any():
        same = float(not candidate.any() and not reference.any())
        return dict(precision=same, recall=same, f1=same)
    precision = float((distance_transform_edt(~reference)[candidate] <= tolerance).mean())
    recall = float((distance_transform_edt(~candidate)[reference] <= tolerance).mean())
    harmonic = 2 * precision * recall / max(precision + recall, 1e-12)
    return dict(precision=precision, recall=recall, f1=harmonic)


EVALUATION_REGIONS = {
    "dragonfly": {"wing-veins": (12, 15, 239, 221), "weak-veins": (13, 126, 211, 221)},
    "astronaut": {"eyes-mouth": (65, 49, 154, 127)},
    "analytic-occlusion": {"occluded-strands": (20, 37, 236, 206)},
}


def measure_occlusion(image, edge_map):
    """Measure the chart geometry using the known raster boundaries and strand equations."""
    x0, y0, x1, y1 = OCCLUDER
    gray = image @ LUMA
    # Inter-pixel differences have index x for the boundary between x and x+1.
    derivative = np.diff(gray, axis=1)
    offsets, detected = [], []
    for x, sign in ((x0 - 1, -1), (x1 - 1, 1)):
        search = derivative[y0 + 8:y1 - 8, x - 5:x + 6] * sign
        offsets.extend(np.argmax(search, axis=1) - 5)
        detected.extend(np.max(search, axis=1) >= 0.02)
    offsets = np.asarray(offsets)[detected]
    column = np.arange(x0 + 6, x1 - 6)
    visible_column = np.r_[np.arange(x0 - 22, x0 - 6), np.arange(x1 + 6, x1 + 22)]
    hidden, visible = [], []
    for intercept, slope, _ in VEINS:
        for x, samples in ((column, hidden), (visible_column, visible)):
            y = np.rint(intercept + slope * (x - 20)).astype(int)
            contrast = (gray[y - 5, x] + gray[y + 5, x]) / 2 - gray[y, x]
            samples.append(contrast)
    return dict(
        barBoundaryCoverage=float(np.mean(detected)),
        barBoundaryMedianAbsPx=float(np.median(np.abs(offsets))) if len(offsets) else None,
        barBoundaryP95AbsPx=float(np.quantile(np.abs(offsets), .95)) if len(offsets) else None,
        falseEdgeFractionInsideBar=float(edge_map[y0 + 6:y1 - 6, x0 + 6:x1 - 6].mean()),
        hiddenStrandAbsContrast8=[float(np.mean(np.abs(part)) * 255) for part in hidden],
        visibleStrandContrast8=[float(np.mean(part) * 255) for part in visible],
    )


def metric_rows(case, inputs, outputs, reference, perceptual, ocr):
    from offdevice_diffusion import scores

    rows = {}
    reference_edges = edges(np.asarray(reference, dtype=np.float32) / 255) if reference else None
    for name, output in outputs.items():
        rgb = np.asarray(output, dtype=np.float32) / 255
        roundtrip = np.asarray(output.resize(
            inputs.shape[1::-1], Image.Resampling.BICUBIC), dtype=np.float32) / 255
        row = {"measurementMae8": float(np.mean(np.abs(roundtrip - inputs)) * 255)}
        output_edges = edges(rgb)
        if reference is not None:
            row["againstReference"] = scores(output, reference, perceptual)
            row["referenceEdges2px"] = matching_edges(output_edges, reference_edges)
            regions = EVALUATION_REGIONS.get(case, {})
            if regions:
                local = {}
                for tag, (x0, y0, x1, y1) in regions.items():
                    view = np.s_[y0:y1, x0:x1]
                    local[tag] = matching_edges(output_edges[view], reference_edges[view])
                row["referenceRegions2px"] = local
        if case == "analytic-occlusion":
            row["knownOcclusion"] = measure_occlusion(rgb, output_edges)
        if case == "known-transcript":
            row["ocr"] = ocr(output)
        rows[name] = row
    return rows


def seed_pairs(candidates, outputs, perceptual):
    from offdevice_diffusion import scores

    pairs = []
    for first, second in combinations(candidates, 2):
        if first[0] != second[0]:
            continue
        variants = {}
        for suffix in ("", "-blend-50"):
            names = [label(key) + suffix for key in (first, second)]
            first_image, second_image = [outputs[name] for name in names]
            first_edges, second_edges = [edges(np.asarray(image, dtype=np.float32) / 255)
                                         for image in (first_image, second_image)]
            variants[suffix.strip("-") or "full"] = dict(
                scores(first_image, second_image, perceptual),
                edgeAgreement2px=matching_edges(first_edges, second_edges),
            )
        pairs.append(dict(steps=first[0], seeds=[first[1], second[1]], **variants))
    return pairs


def comparison_sheet(path, panels):
    width, height = panels[0][1].size
    columns = 4
    rows = (len(panels) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * width, rows * (height + 22)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (name, panel) in enumerate(panels):
        x, y = (i % columns) * width, (i // columns) * (height + 22)
        draw.text((x + 3, y + 4), name, fill="black")
        sheet.paste(panel, (x, y + 22))
    sheet.save(path)


def recorded_cases(outer_paths):
    from offdevice_diffusion import FILES, REVISION

    seen = set()
    for outer in outer_paths:
        report = json.loads((outer / "report.json").read_text(encoding="utf-8"))
        if (report["revision"] != REVISION or report["weights"] != FILES
                or report["model"] != "CompVis/ldm-super-resolution-4x-openimages"):
            raise ValueError(f"Unexpected model provenance in {outer}")
        for index, case in enumerate(report["cases"]):
            case_id = case["id"]
            if case_id in seen or not re.fullmatch("[a-z0-9-]+", case_id):
                raise ValueError(f"Duplicate or invalid case {case_id}")
            if case["kind"] not in ("controlled-downsample", "field-input"):
                raise ValueError(f"Unknown evaluation kind for {case_id}")
            seen.add(case_id)
            yield outer / f"case-{index:02d}", case


def load_candidates(directory, case):
    candidates, provenance = {}, {}
    for recorded in case["runs"]:
        name = label((recorded["steps"], recorded["seed"]))
        path = directory / f"{name}.png"
        match = RUN_NAME.fullmatch(path.stem)
        if match is None or digest(path) != recorded["sha256"]:
            raise ValueError(f"Invalid recorded diffusion candidate {path}")
        key = tuple(map(int, match.groups()))
        if key in candidates:
            raise ValueError(f"Duplicate recorded candidate {path}")
        candidates[key] = read_rgb(path)
        provenance[name] = {k: recorded[k] for k in ("sha256", "seconds", "steps", "seed")}
    if not candidates:
        raise ValueError(f"No candidates in {directory}")
    return candidates, provenance


def run_experiment(args):
    import lpips
    import torch
    from offdevice_diffusion import REVISION
    from offdevice_text_gate import LINES, MODEL_HASH, edit_distance, normalize
    from tesserocr import PSM, PyTessBaseAPI, tesseract_version

    if args.threads < 1 or digest(args.tessdata / "eng.traineddata") != MODEL_HASH:
        raise ValueError("Invalid thread budget or unexpected English OCR weights")
    output_directory = create_destination(args.out)
    torch.set_num_threads(args.threads)
    perceptual = lpips.LPIPS(net="alex", verbose=False).eval()
    transcript = normalize(" ".join(LINES))
    report = {
        "protocol": "structure-v1", "torch": str(torch.__version__),
        "diffusionModel": "CompVis/ldm-super-resolution-4x-openimages", "diffusionRevision": REVISION,
        "ocr": tesseract_version().splitlines()[0], "ocrEnglishSha256": MODEL_HASH,
        "threads": args.threads, "scale": SCALE, "rankWeights": WEIGHTS,
        "edgeToleranceHrPixels": 2, "cases": [],
    }
    with PyTessBaseAPI(path=str(args.tessdata.resolve()), lang="eng", psm=PSM.SINGLE_BLOCK) as engine:
        def ocr(image):
            engine.ClearAdaptiveClassifier()
            engine.SetImage(image.convert("L").resize((768, 768), Image.Resampling.LANCZOS))
            recognized = normalize(engine.GetUTF8Text())
            edits = edit_distance(transcript, recognized)
            return dict(transcript=recognized, edits=edits, cer=edits / len(transcript))

        for directory, case in recorded_cases(args.runs):
            case_id = case["id"]
            start = perf_counter()
            small = read_rgb(directory / "input.png")
            base = np.asarray(image8(small).resize(
                (small.shape[1] * SCALE, small.shape[0] * SCALE), Image.Resampling.BICUBIC),
                dtype=np.float32) / 255
            if not np.array_equal(base, read_rgb(directory / "bicubic.png")):
                raise ValueError(f"Recorded baseline differs from the degraded input for {case_id}")
            candidates, provenance = load_candidates(directory, case)
            if any(rgb.shape != base.shape for rgb in candidates.values()):
                raise ValueError(f"Candidate does not match the output dimensions for {case_id}")
            start_fusion = perf_counter()
            operator = BicubicProjection.for_shape(small.shape[:2])
            outputs, selected, ranking, mask = variants(small, base, candidates, operator)
            fusion_milliseconds = (perf_counter() - start_fusion) * 1000
            destination = output_directory / case_id
            destination.mkdir()
            encoded = {}
            projection_errors = {}
            for name, rgb in outputs.items():
                encoded[name] = image8(rgb)
                encoded[name].save(destination / f"{name}.png")
                if "projected" in name:
                    projection_errors[name] = {
                        "floatMeasurementMaxError8": float(
                            np.max(np.abs(operator.reduce(rgb) - small)) * 255),
                        "gamutClippedFraction": float(((rgb < 0) | (rgb > 1)).mean()),
                    }
            Image.fromarray(np.rint(mask * 255).astype(np.uint8)).save(destination / "trust-mask.png")

            # Selection and all variants are committed to disk before opening evaluation truth.
            reference_rgb = None
            if case["kind"] == "controlled-downsample":
                reference_rgb = read_rgb(directory / "truth.png")
                if reference_rgb.shape != base.shape:
                    raise ValueError(f"Reference does not match the output dimensions for {case_id}")
            reference = image8(reference_rgb) if reference_rgb is not None else None
            scores = metric_rows(case_id, small, encoded, reference, perceptual, ocr)
            for name, errors in projection_errors.items():
                scores[name].update(errors)
            pairs = seed_pairs(candidates, encoded, perceptual)
            names = ("bicubic", f"{label(selected)}-blend-50", label(selected), "ranked-projected-100",
                     "bicubic-projected", "masked-100", "masked-projected-100")
            panels = [(name, encoded[name]) for name in names]
            if reference:
                panels.append(("truth (evaluation only)", reference))
            comparison_sheet(destination / "comparison.png", panels)
            row = {
                "id": case_id, "kind": case["kind"], "sourceSha256": case["sourceSha256"],
                "inputSha256": digest(directory / "input.png"),
                "truthSha256": digest(directory / "truth.png") if reference else None,
                "recordedCandidates": provenance, "inputSize": case["inputSize"], "sourceRoi": case["roi"],
                "selected": label(selected), "rankScores": {label(key): metric for key, metric in ranking.items()},
                "fusionAllVariantsMs": fusion_milliseconds, "seedPairs": pairs, "outputs": scores,
                "hostCaseWallSeconds": perf_counter() - start,
            }
            if case_id == "known-transcript":
                row["referenceOcr"] = ocr(reference)
            if case_id == "analytic-occlusion":
                row["referenceOcclusion"] = measure_occlusion(reference_rgb, edges(reference_rgb))
            report["cases"].append(row)
            (output_directory / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                                                  encoding="utf-8")
            print(f"{case_id} {label(selected)} {row['hostCaseWallSeconds']:.2f}s", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    chart = sub.add_parser("chart")
    chart.add_argument("--out", type=Path, required=True)
    bench = sub.add_parser("bench")
    bench.add_argument("--runs", nargs="+", type=Path, required=True)
    bench.add_argument("--out", type=Path, required=True)
    bench.add_argument("--tessdata", type=Path, required=True)
    bench.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    if args.action == "chart":
        make_chart(args.out)
    else:
        run_experiment(args)


if __name__ == "__main__":
    main()
