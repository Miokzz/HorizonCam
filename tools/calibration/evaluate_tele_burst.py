"""Compare chronological RAW tele-burst prefixes with fixed development on the host."""

import argparse
from dataclasses import dataclass, replace
import math
from pathlib import Path
import platform
import re
import time

import cv2
import numpy as np
from PIL import Image, ImageDraw

from compare_tele_raw import align_pair, decode_jpeg, orient_rgb, require, work_grid
from offline_burst import (SATURATION, bilinear_phase, expected_variance, fuse, json_read,
                           json_write, load_burst, register, registration_image, validate_mosaic)
from tele_raw_isp import malvar, phases, render, save_display


KINDS = ("flat", "edge", "texture", "color", "highlight", "motion")
LUMA = cv2.COLOR_RGB2GRAY


@dataclass(frozen=True)
class Region:
    name: str
    kind: str
    xywh: tuple[int, int, int, int]

    @property
    def pixels(self):
        x, y, w, h = self.xywh
        return np.s_[y:y + h, x:x + w]


def rms(values):
    return float(np.sqrt(np.mean(np.square(values), dtype=np.float64)))


def mad(values):
    median = np.median(values)
    return float(1.4826 * np.median(np.abs(values - median)))


def quantiles(values):
    return np.percentile(values, (10, 50, 90)).tolist() if values.size else None


def lowpass(image, sigma):
    return cv2.GaussianBlur(image, (0, 0), sigma)


def xy_gradients(gray):
    return (cv2.Sobel(gray, cv2.CV_32F, 1, 0, scale=.125),
            cv2.Sobel(gray, cv2.CV_32F, 0, 1, scale=.125))


def magnitude(gray):
    return cv2.magnitude(*xy_gradients(gray))


def load_regions(path, shape):
    if path is None:
        return []
    rows = json_read(path)
    require(isinstance(rows, list) and rows, "Expected a nonempty list of ROI records")
    regions = []
    height, width = shape
    for row in rows:
        require(isinstance(row, dict), "Each ROI must be an object")
        name, kind, coords = row.get("name"), row.get("kind"), row.get("xywh")
        require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)
                and not name.startswith("auto-"), "Invalid or reserved ROI name")
        require(kind in KINDS, f"Invalid ROI kind for {name}")
        require(isinstance(coords, list) and len(coords) == 4 and all(type(v) is int for v in coords),
                f"Expected integer [x, y, width, height] for {name}")
        x, y, w, h = coords
        require(x >= 0 and y >= 0 and w >= 32 and h >= 32 and x + w <= width and y + h <= height,
                f"ROI {name} lies outside the sensor or is smaller than 32 pixels")
        regions.append(Region(name, kind, tuple(coords)))
    require(len({region.name.casefold() for region in regions}) == len(regions), "Duplicate ROI names")
    return regions


def anchor_tiles(display):
    """Use a low-pass anchor guide on fixed, nonoverlapping sensor-coordinate tiles."""
    gray = cv2.cvtColor(display, LUMA).astype(np.float32) / 255
    guide = lowpass(gray, 4)
    gradients = magnitude(guide)
    high = lowpass(gray, .85) - lowpass(gray, 3.)
    tile_size = min(96, min(gray.shape) // 2)
    stats = []
    for y in range(0, gray.shape[0] - tile_size + 1, tile_size):
        for x in range(0, gray.shape[1] - tile_size + 1, tile_size):
            tile = Region(f"auto-tile-{x}-{y}", "flat", (x, y, tile_size, tile_size))
            site = tile.pixels
            luma = np.median(guide[site])
            edge = np.percentile(gradients[site], 99)
            flatness = np.percentile(gradients[site], 90)
            stats.append((tile, luma, edge, flatness, mad(high[site])))
    return stats


def global_flat_tiles(stats):
    # Exclude the darkest and brightest patches if an adequately exposed set exists.
    usable = [row for row in stats if .08 <= row[1] <= .88]
    if len(usable) < min(8, len(stats)):
        usable = stats
    return [row[0] for row in sorted(usable, key=lambda row: row[3])[:24]]


def choose_regions(display, stats, manual):
    regions = manual.copy()
    selectors = {
        "flat": global_flat_tiles(stats)[0],
        "edge": max(stats, key=lambda row: row[2])[0],
        "texture": max(stats, key=lambda row: row[4])[0],
        "color": max(stats, key=lambda row: float(np.mean(np.ptp(
            display[row[0].pixels], axis=2), dtype=np.float64)))[0],
        "highlight": max(stats, key=lambda row: np.percentile(display[row[0].pixels].max(axis=2), 99))[0],
    }
    for kind, tile in selectors.items():
        if not any(region.kind == kind for region in manual):
            regions.append(Region(f"auto-{kind}", kind, tile.xywh))
    return regions


def develop(mosaic, gains, color_matrix, ev, shoulder):
    linear = malvar(mosaic * gains) @ color_matrix.T
    return render(linear, ev, shoulder=shoulder)


def phase_crop_site(mosaic, region, y, x):
    x_start, y_start, w, h = region.xywh
    return mosaic[y_start + (y - y_start) % 2:y_start + h:2,
                  x_start + (x - x_start) % 2:x_start + w:2]


def flat_noise(mosaic, display, region):
    raw = []
    for y, x, _, _ in phases():
        plane = phase_crop_site(mosaic, region, y, x)
        raw.append(mad((plane - lowpass(plane, 1.2))[3:-3, 3:-3]))
    gray = cv2.cvtColor(display[region.pixels], LUMA).astype(np.float32)
    return raw, mad((gray - lowpass(gray, 1.5))[4:-4, 4:-4])


def paired_noise_interval(baseline, candidate):
    """Descriptive block bootstrap of spatial tiles, with paired resampling."""
    baseline = np.asarray(baseline)
    candidate = np.asarray(candidate)
    usable = baseline > 0
    baseline, candidate = baseline[usable], candidate[usable]
    if not baseline.size:
        return None
    ratio = float(np.median(candidate / baseline))
    interval = None
    if baseline.size >= 8:
        sample = np.random.default_rng(28).integers(0, baseline.size, size=(2000, baseline.size))
        ratios = np.median(candidate[sample] / baseline[sample], axis=1)
        interval = np.percentile(ratios, (2.5, 97.5)).tolist()
    return {"medianRatio": ratio, "spatialBootstrap95": interval, "pairedTileCount": int(baseline.size)}


def heldout_index(frame_count):
    # A fifth frame keeps the held-out set fixed across all four prefixes.
    return min(frame_count - 1, 4)


def build_holdout(burst, anchor, index):
    source, profile, _ = burst.read(index)
    validate_mosaic(source, anchor.shape)
    proxy, units = registration_image(anchor)
    record = register(proxy, registration_image(source)[0], units)
    if not record["accepted"]:
        return record, None
    dx, dy = np.asarray(record["dxdy"]) / 2
    aligned = np.empty_like(anchor)
    valid = np.zeros(anchor.shape, np.bool_)
    variance = np.empty_like(anchor)
    for _, _, color, site in phases():
        samples, support, noise_factor, _ = bilinear_phase(source[site], dx, dy)
        aligned[site] = samples
        valid[site] = support & (anchor[site] < SATURATION)
        signal = np.maximum(cv2.boxFilter(samples, -1, (5, 5)), 0)
        variance[site] = noise_factor * expected_variance(signal, profile[color])
    return record, (aligned, valid, variance)


def raw_holdout_metrics(mosaic, sigma, holdout, region=np.s_[:, :]):
    aligned, valid, variance = (plane[region] for plane in holdout)
    if not valid.any():
        return None
    residual = (mosaic[region] - aligned)[valid]
    total_var = sigma[region][valid] ** 2 + variance[valid]
    return {"photosites": int(valid.sum()), "bayerRmse": rms(residual),
            "bayerBias": float(np.mean(residual, dtype=np.float64)),
            "noiseOnlyExpectedDifferenceRms": float(np.sqrt(np.mean(total_var, dtype=np.float64))),
            "normalizedResidualRms": rms(residual / np.sqrt(total_var))}


def edge_metrics(candidate, guide):
    current = xy_gradients(lowpass(candidate, 1.2))
    target = xy_gradients(lowpass(guide, 1.2))
    target_energy = target[0] ** 2 + target[1] ** 2
    threshold = max(.5 ** 2, float(np.percentile(target_energy, 85)))
    edge = target_energy >= threshold
    if np.count_nonzero(edge) < 16:
        return None
    target_norm = float(np.sum(target_energy[edge], dtype=np.float64))
    projection = (current[0] * target[0] + current[1] * target[1])[edge]
    gradient_error = ((current[0] - target[0]) ** 2 + (current[1] - target[1]) ** 2)[edge]
    return {"edgeSamples": int(edge.sum()),
            "gradientProjection": float(np.sum(projection, dtype=np.float64) / target_norm),
            "relativeGradientError": float(np.sqrt(np.sum(gradient_error, dtype=np.float64) / target_norm))}


def texture_metrics(candidate, guide):
    def band(gray):
        return (lowpass(gray, .85) - lowpass(gray, 2.6))[8:-8, 8:-8]

    current, target = band(candidate), band(guide)
    target_energy = float(np.sum(target ** 2, dtype=np.float64))
    return {"bandMad255": mad(current),
            "bandProjection": (float(np.sum(current * target, dtype=np.float64) / target_energy)
                               if target_energy > 0 else None)}


def color_metrics(candidate, guide, valid=None):
    current, target = (cv2.cvtColor(lowpass(image.astype(np.float32) / 255, 3.), cv2.COLOR_RGB2LAB)
                       for image in (candidate, guide))
    differences = current - target
    if valid is not None:
        differences = differences[valid]
    if not differences.size:
        return None
    distance = np.linalg.norm(differences, axis=-1)
    return {"deltaE76Median": float(np.median(distance)), "deltaE76P95": float(np.percentile(distance, 95)),
            "signedMedianDeltaLab": np.median(differences.reshape(-1, 3), 0).tolist()}


def coverage(result, reference, site=np.s_[:, :]):
    counts, sigma, anchor = result.frames_used[site], result.sigma[site], reference[site]
    saturated = anchor >= SATURATION
    near = (anchor >= .90) & ~saturated
    delta = result.mosaic[site] - anchor
    return {"effectiveFramesP10P50P90": quantiles(counts), "effectiveFramesAtLeast1_05Fraction": float((counts >= 1.05).mean()),
            "conditionalSigmaP10P50P90": quantiles(sigma[np.isfinite(sigma)]),
            "invalidSigmaFraction": float((~np.isfinite(sigma)).mean()),
            "anchorBayerRmsChange": rms(delta),
            "saturatedAnchorSites": int(saturated.sum()),
            "saturatedAnchorSitesChanged": int(np.count_nonzero(delta[saturated])),
            "nearSaturationSites": int(near.sum()),
            "nearSaturationRmsChange": rms(delta[near]) if near.any() else None}


def roi_report(result, anchor, anchor_display, display, region, holdout, holdout_display):
    site = region.pixels
    rgb, guide = display[site], anchor_display[site]
    gray, anchor_gray = (cv2.cvtColor(image, LUMA).astype(np.float32) for image in (rgb, guide))
    report = coverage(result, anchor, site)
    report["displayRgbAt255Fraction"] = float(np.any(rgb == 255, axis=2).mean())
    if region.kind == "flat":
        raw, luma = flat_noise(result.mosaic, display, region)
        report.update(highPassBayerMadByPhase=raw, highPassDisplayLumaMad255=luma)
    elif region.kind == "edge":
        report["edgeVsAnchor"] = edge_metrics(gray, anchor_gray)
    elif region.kind == "texture":
        report["textureVsAnchor"] = texture_metrics(gray, anchor_gray)
    elif region.kind == "color":
        report["colorVsAnchor"] = color_metrics(rgb, guide)
    elif region.kind == "motion":
        difference = np.abs(rgb.astype(np.float32) - guide)
        report["displayMeanAbsChangeVsAnchor255"] = float(difference.mean())
        report["displayP95AbsChangeVsAnchor255"] = float(np.percentile(difference, 95))
    if holdout is not None:
        report["heldOutRaw"] = raw_holdout_metrics(result.mosaic, result.sigma, holdout, site)
        # A conservative check excludes crops with unsupported sites in demosaic/filters.
        if region.kind in ("edge", "texture") and holdout[1][site].all():
            heldout_gray = cv2.cvtColor(holdout_display[site], LUMA).astype(np.float32)
            metric = edge_metrics if region.kind == "edge" else texture_metrics
            report[f"{region.kind}VsHeldOutRawDisplay"] = metric(gray, heldout_gray)
    return report


def check_registration(records, known):
    for record in records:
        index = record["index"]
        previous = known.setdefault(index, record)
        require(record["sha256"] == previous["sha256"] and record["accepted"] == previous["accepted"]
                and np.allclose(record.get("dxdy", []), previous.get("dxdy", []), rtol=0, atol=1e-6)
                and math.isclose(record.get("confidence", 0), previous.get("confidence", 0), abs_tol=1e-6),
                f"Registration changed across variants at frame {index}")


def resize_transform(native, reduced):
    sy, sx = np.asarray(reduced.shape[:2]) / np.asarray(native.shape[:2])
    return np.array([[sx, 0, (sx - 1) / 2], [0, sy, (sy - 1) / 2], [0, 0, 1]])


def jpeg_alignment(anchor, jpeg):
    raw_grid, jpeg_grid = work_grid(anchor), work_grid(jpeg)
    matrix, evidence = align_pair(raw_grid, jpeg_grid)
    evidence.update(rawAnalysisSize=raw_grid.shape[1::-1], jpegAnalysisSize=jpeg_grid.shape[1::-1])
    if matrix is None:
        return None, None, evidence
    raw_to_jpeg = np.vstack((matrix, [0, 0, 1]))
    raw_scale = resize_transform(anchor, raw_grid)
    jpeg_scale = resize_transform(jpeg, jpeg_grid)
    native = np.linalg.inv(jpeg_scale) @ raw_to_jpeg @ raw_scale
    jacobian = native[:2, :2]
    evidence.update(nativeRawToJpegMatrix=native[:2].tolist(),
                    nativeScale=float(np.sqrt(abs(np.linalg.det(jacobian)))))
    size = raw_grid.shape[1::-1]
    to_jpeg = cv2.warpAffine(jpeg_grid, matrix, size, flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR)
    overlap = cv2.warpAffine(np.ones(jpeg_grid.shape[:2], np.uint8), matrix, size,
                             flags=cv2.WARP_INVERSE_MAP | cv2.INTER_NEAREST)
    overlap = cv2.erode(overlap, np.ones((19, 19), np.uint8),
                        borderType=cv2.BORDER_CONSTANT, borderValue=0) > 0
    evidence["erodedOverlapFraction"] = float(overlap.mean())
    return native[:2], (to_jpeg, overlap), evidence


def oriented_region(rotation, shape, xywh):
    x, y, w, h = xywh
    mask = np.zeros((*shape, 1), np.uint8)
    mask[y:y + h, x:x + w] = 1
    return cv2.boundingRect(np.ascontiguousarray(orient_rgb(mask, rotation)[:, :, 0]))


def center_crop(region, max_width=360, max_height=240):
    x, y, w, h = region.xywh
    return Region(region.name, region.kind, (x + max(0, (w - max_width) // 2),
                                               y + max(0, (h - max_height) // 2),
                                               min(w, max_width), min(h, max_height)))


def crop_jpeg(jpeg, matrix, xywh):
    x, y, w, h = xywh
    local = matrix.copy()
    local[:, 2] += local[:, :2] @ [x, y]
    return cv2.warpAffine(jpeg, local, (w, h), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR)


def sheet(path, panels, columns):
    w = max(panel.shape[1] for _, panel in panels)
    h = max(panel.shape[0] for _, panel in panels) + 23
    canvas = Image.new("RGB", (columns * w, math.ceil(len(panels) / columns) * h), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    for index, (label, panel) in enumerate(panels):
        x, y = (index % columns) * w, (index // columns) * h
        draw.text((x + 4, y + 4), label, fill="white")
        canvas.paste(Image.fromarray(panel), (x, y + 20))
    save_display(path, np.asarray(canvas))


def add_panels(panels, overview, label, display, crops, rotation):
    for crop in crops:
        panels[crop.name].append((label, orient_rgb(display[crop.pixels], rotation).copy()))
    oriented = orient_rgb(display, rotation)
    overview.append((label, work_grid(oriented, long_edge=480)))


def jpeg_comparison(display, aligned, mask, rotation):
    grid = work_grid(orient_rgb(display, rotation))
    count = int(np.count_nonzero(mask))
    return {"pixels": count, "colorVsPairedJpeg": color_metrics(grid, aligned, mask) if count else None}


def validate_result(result, anchor):
    saturated = anchor >= SATURATION
    require(np.array_equal(result.mosaic[saturated], anchor[saturated]), "Fusion changed protected highlights")
    require(np.isnan(result.sigma[saturated]).all() and np.isfinite(result.sigma[~saturated]).all(),
            "Fusion uncertainty mask differs from the protected highlights")


def summarize_motion(regions, variants):
    rows = {}
    for region in regions:
        if region.kind != "motion":
            continue
        rows[region.name] = []
        for candidate in variants:
            if candidate["count"] == 1 or not candidate["motionGate"]:
                continue
            ungated = next(row for row in variants if row["count"] == candidate["count"] and not row["motionGate"])
            gated_roi = candidate["regions"][region.name]
            ungated_roi = ungated["regions"][region.name]
            rows[region.name].append({
                "count": candidate["count"],
                "gatedBayerRmsChangeVsAnchor": gated_roi["anchorBayerRmsChange"],
                "ungatedBayerRmsChangeVsAnchor": ungated_roi["anchorBayerRmsChange"],
                "gatedEffectiveFramesMedian": gated_roi["effectiveFramesP10P50P90"][1],
                "ungatedEffectiveFramesMedian": ungated_roi["effectiveFramesP10P50P90"][1],
            })
    return rows


def evaluate(manifest, output, ev=0., shoulder=False, roi_path=None, timing_repeats=1):
    require(not output.exists(), "Output directory already exists")
    require(math.isfinite(ev) and -8 <= ev <= 8, "Display EV must be in [-8, 8]")
    require(1 <= timing_repeats <= 10, "Expected 1–10 timing repetitions")
    start = time.perf_counter()
    burst = load_burst(manifest)
    require(burst.kind == "capture" and burst.reference == 0,
            "Expected a verified tele capture with chronological frame 0 as the anchor")
    frame_metadata = burst.frames[0].metadata
    inputs_ms = (time.perf_counter() - start) * 1000
    anchor, _, sensor = burst.read(0)
    validate_mosaic(anchor)
    gains = sensor.optics.gain_field(anchor.shape)
    rotation = sensor.orientation
    anchor_display, anchor_clip = develop(anchor, gains, sensor.color_matrix, ev, shoulder)
    stats = anchor_tiles(anchor_display)
    manual = load_regions(roi_path, anchor.shape)
    regions = choose_regions(anchor_display, stats, manual)
    flat_tiles = global_flat_tiles(stats)
    crops = [center_crop(region) for region in regions]
    panels = {crop.name: [] for crop in crops}
    overview = []
    jpeg, jpeg_metadata = decode_jpeg(burst.frames[0].source / "source.jpg", frame_metadata)
    jpeg_native, jpeg_analysis, jpeg_evidence = jpeg_alignment(orient_rgb(anchor_display, rotation), jpeg)
    if jpeg_analysis is not None:
        aligned_jpeg, overlap = jpeg_analysis
        anchor_grid = work_grid(orient_rgb(anchor_display, rotation))
        # Freeze a shared mask based on the anchor and practical reference.
        jpeg_mask = overlap & (anchor_grid.max(axis=2) < 250) & (aligned_jpeg.max(axis=2) < 250)
        jpeg_mask &= (anchor_grid.max(axis=2) >= 8) & (aligned_jpeg.max(axis=2) >= 8)
    else:
        jpeg_mask = aligned_jpeg = None

    index = heldout_index(len(burst.frames))
    heldout_registration, holdout = build_holdout(burst, anchor, index)
    heldout_registration.update(index=index, sha256=burst.frames[index].sha256,
                                pairId=burst.frames[index].metadata["pairId"])
    holdout_display = None
    if holdout is not None:
        holdout_display, _ = develop(holdout[0], gains, sensor.color_matrix, ev, shoulder)
        heldout_registration["validFraction"] = float(holdout[1].mean())

    baseline_noise = None
    registrations = {index: heldout_registration}
    variants = []
    for count in range(1, min(4, len(burst.frames)) + 1):
        prefix = replace(burst, frames=burst.frames[:count])
        for gated in ((True,) if count == 1 else (True, False)):
            timings = []
            for _ in range(timing_repeats):
                result, _, ms = fuse(prefix, reject_motion=gated)
                check_registration(result.evidence, registrations)
                timings.append(ms)
            validate_result(result, anchor)
            start_render = time.perf_counter()
            if count == 1:
                require(np.array_equal(result.mosaic, anchor), "Single-frame fusion did not equal the anchor")
                # Render again so the measured development is comparable to the multi-frame paths.
            display, clipped = develop(result.mosaic, gains, sensor.color_matrix, ev, shoulder)
            render_ms = (time.perf_counter() - start_render) * 1000
            label = "1 anchor" if count == 1 else f"{count} {'gated' if gated else 'ungated'}"
            visible_holdout = holdout if count <= index else None
            tile_noise = [flat_noise(result.mosaic, display, tile) for tile in flat_tiles]
            tile_raw, tile_display = (np.asarray(values) for values in zip(*tile_noise))
            if baseline_noise is None:
                baseline_noise = (tile_raw, tile_display)
            row = {"count": count, "motionGate": gated, "label": label,
                   "fuseReadRegisterAndMergeMs": timings, "fuseMedianMs": float(np.median(timings)),
                   "developMs": render_ms, "displayLinearClipFraction": clipped,
                   "frameEvidence": result.evidence,
                   "coverage": coverage(result, anchor),
                   "flatTiles": {
                       "displayLumaMad255Median": float(np.median(tile_display)),
                       "displayLumaVsAnchor": paired_noise_interval(baseline_noise[1], tile_display),
                       "bayerMadMedianByPhase": np.median(tile_raw, axis=0).tolist(),
                       "bayerMadVsAnchorByPhase": [paired_noise_interval(base, sample)
                                                 for base, sample in zip(baseline_noise[0].T, tile_raw.T)],
                   },
                   "heldOutRaw": raw_holdout_metrics(result.mosaic, result.sigma, visible_holdout)
                   if visible_holdout is not None else None,
                   "regions": {roi.name: roi_report(result, anchor, anchor_display, display, roi,
                                                    visible_holdout, holdout_display) for roi in regions},
                   "pairedJpeg": jpeg_comparison(display, aligned_jpeg, jpeg_mask, rotation)
                   if jpeg_mask is not None else None}
            variants.append(row)
            add_panels(panels, overview, label, display, crops, rotation)

    if holdout_display is not None:
        add_panels(panels, overview, f"RAW {index} held out", holdout_display, crops, rotation)
    overview.append(("Samsung paired JPEG", work_grid(jpeg, long_edge=480)))
    if jpeg_native is not None:
        for crop in crops:
            xywh = oriented_region(rotation, anchor.shape, crop.xywh)
            x, y, w, h = xywh
            corners = np.array([[x, y, 1], [x + w - 1, y, 1], [x, y + h - 1, 1], [x + w - 1, y + h - 1, 1]])
            mapped = corners @ jpeg_native.T
            if (mapped >= 0).all() and (mapped < np.asarray(jpeg.shape[1::-1]) - 1).all():
                panels[crop.name].append(("Samsung paired JPEG", crop_jpeg(jpeg, jpeg_native, xywh)))

    report = {
        "schemaVersion": 1, "manifest": str(manifest.resolve()), "provenance": burst.provenance,
        "device": {key: frame_metadata[key] for key in (
            "deviceModel", "firmware", "logicalCameraId", "physicalCameraId", "focalLengthMm",
            "iso", "exposureNs", "sensorCropRegion", "nominalOpticalZoom")},
        "inputs": [{key: frame.metadata[key] for key in ("pairId", "frameNumber", "sensorTimestampNs")}
                   | {"rawSha256": frame.sha256, "jpegSha256": frame.metadata["jpeg"]["sha256"]}
                   for frame in burst.frames],
        "captureSpanMs": (burst.frames[-1].metadata["sensorTimestampNs"] - frame_metadata["sensorTimestampNs"]) / 1e6,
        "recipe": {"demosaic": "Malvar-He-Cutler", "optics": "anchor DNG GainMaps",
                   "anchorColorCalibration": sensor.color_calibration, "orientation": rotation,
                   "displayEv": ev, "lumaShoulder": shoulder, "anchorDisplayLinearClipFraction": anchor_clip,
                   "noiseVarianceScaleRgb": burst.noise_scale_rgb.flatten().tolist()},
        "sensorShape": list(anchor.shape), "roiCoordinateSystem": "Unrotated Bayer x, y, width, height",
        "regions": [{"name": roi.name, "kind": roi.kind, "xywh": roi.xywh, "sheetXywh": crop.xywh}
                    for roi, crop in zip(regions, crops)],
        "flatTiles": [roi.xywh for roi in flat_tiles],
        "host": {"python": platform.python_version(), "platform": platform.platform(), "numpy": np.__version__,
                 "openCv": cv2.__version__, "openCvThreads": cv2.getNumThreads(), "manifestValidationMs": inputs_ms},
        "heldOut": heldout_registration, "pairedJpeg": {"metadata": jpeg_metadata, "alignment": jpeg_evidence},
        "manualMotionRegions": summarize_motion(regions, variants), "variants": variants,
        "limits": ["No independent clean ground truth. Held-out RAW is noisy and bilinear registration may favor blur.",
                   "The same held-out frame is used only while outside the prefix. Its displayed crop may have Bayer interpolation artifacts.",
                   "Low-pass anchor masks and patches are identical across variants. Flat-patch MAD can include residual texture.",
                   "Spatial bootstrap intervals describe variation across this scene, without modeling frame-to-frame variation.",
                   "Edge projection and texture-band MAD have residual noise and filtering effects. Inspect identical native crops.",
                   "Samsung JPEG is the paired processed output. Delta E includes tone, exposure, color and alignment differences.",
                   "Motion-gate disagreement and preservation of the anchor do not establish ground-truth motion accuracy.",
                   "Conditional sigma assumes modeled noise and estimated weights. It omits scene motion and interpolation bias.",
                   "Host times exclude capture, public JPEG encoding, MediaStore, and device runtime."],
    }
    output.mkdir(parents=True, exist_ok=False)
    json_write(output / "quality-report.json", report)
    sheet(output / "overview.png", overview, 3)
    for name, rows in panels.items():
        sheet(output / f"{name}.png", rows, 3)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Verified fixed-exposure capture manifest")
    parser.add_argument("--out", type=Path, required=True, help="New private output directory")
    parser.add_argument("--display-ev", type=float, default=0., help="Same linear gain for all RAW variants")
    parser.add_argument("--shoulder", action="store_true", help="Use the same optional luma shoulder for all RAWs")
    parser.add_argument("--rois", type=Path, help="JSON list of named flat/edge/texture/color/highlight/motion ROIs")
    parser.add_argument("--timing-repeats", type=int, default=1, help="Independent host fusion runs per variant")
    args = parser.parse_args()
    report = evaluate(args.manifest, args.out, args.display_ev, args.shoulder, args.rois, args.timing_repeats)
    for row in report["variants"]:
        heldout = row["heldOutRaw"]
        print(f'{row["label"]:12}  flat MAD {row["flatTiles"]["displayLumaMad255Median"]:.3f}  '
              f'Kish median {row["coverage"]["effectiveFramesP10P50P90"][1]:.2f}  '
              f'host {row["fuseMedianMs"]:.1f} ms  '
              + (f'held-out Bayer RMSE {heldout["bayerRmse"]:.5f}' if heldout else ''))
    print(args.out / "quality-report.json")


if __name__ == "__main__":
    main()
