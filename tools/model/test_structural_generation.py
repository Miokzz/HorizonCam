import tempfile
from pathlib import Path
import unittest

import numpy as np
from PIL import Image

from structural_generation import (
    BicubicProjection, OCCLUDER, REPO, create_destination, edges, image8, make_chart, masked_residual,
    matching_edges, measure_occlusion, rank_candidates, read_rgb, variants,
)


class StructuralGenerationTest(unittest.TestCase):
    def test_float_projection_matches_pillow_and_recovers_measurement(self):
        rng = np.random.default_rng(193)
        image = rng.random((36, 48, 3), dtype=np.float32)
        operator = BicubicProjection.for_shape((9, 12))
        pil = np.stack([
            np.asarray(Image.fromarray(image[:, :, index]).resize((12, 9), Image.Resampling.BICUBIC))
            for index in range(3)
        ], axis=-1)
        np.testing.assert_allclose(operator.reduce(image), pil, atol=2e-7)
        observation = rng.uniform(0.25, 0.75, size=pil.shape).astype(np.float32)
        projected = operator.project(image, observation)
        np.testing.assert_allclose(operator.reduce(projected), observation, atol=2e-7)
        np.testing.assert_allclose(operator.project(projected, observation), projected, atol=5e-7)

    def test_measurement_consistency_allows_an_invented_edge(self):
        base = np.full((32, 32, 3), 0.5, dtype=np.float32)
        with_invented_edge = base.copy()
        with_invented_edge[:, 15:17] -= 0.25
        operator = BicubicProjection.for_shape((8, 8))
        observation = operator.reduce(base)
        projected = operator.project(with_invented_edge, observation)
        np.testing.assert_allclose(operator.reduce(projected), observation, atol=2e-7)
        self.assertFalse(edges(base).any())
        self.assertTrue(edges(projected).any())

    def test_rank_uses_degraded_input_and_is_order_independent(self):
        small = np.tile(np.linspace(.3, .7, 8, dtype=np.float32), (8, 1))
        small = np.repeat(small[..., None], 3, axis=2)
        base = np.asarray(image8(small).resize((32, 32), Image.Resampling.BICUBIC),
                          dtype=np.float32) / 255
        operator = BicubicProjection.for_shape(small.shape[:2])
        candidates = {(12, 817): base * 0.7, (12, 193): base.copy()}
        order, _ = rank_candidates(small, base, candidates, operator)
        self.assertEqual(order[0], (12, 193))
        reverse_order, _ = rank_candidates(small, base, dict(reversed(candidates.items())), operator)
        self.assertEqual(reverse_order, order)
        outputs, selected, _, _ = variants(small, base, candidates, operator)
        self.assertEqual(selected, (12, 193))
        np.testing.assert_array_equal(outputs["bicubic"], base)
        np.testing.assert_allclose(outputs["ldm-12-817-blend-50"], base * 0.85, atol=1e-7)

    def test_mask_rejects_disagreeing_residuals_and_flat_input(self):
        columns = np.arange(32)
        texture = np.broadcast_to(0.5 + 0.2 * np.sin(columns * 0.5), (32, 32))
        base = np.repeat(texture[..., None], 3, axis=2).astype(np.float32)
        added = (0.08 * np.sin(columns * 3.1))[None, :, None]
        positive = (base + added).astype(np.float32)
        negative = (base - added).astype(np.float32)
        accepted, mask = masked_residual(base, positive, (positive,))
        rejected, _ = masked_residual(base, positive, (negative,))
        np.testing.assert_allclose(rejected, 0, atol=2e-8)
        self.assertGreater(np.abs(accepted).max(), 0.005)
        self.assertTrue(((0 <= mask) & (mask <= 1)).all())
        flat = np.full_like(base, 0.5)
        residual, _ = masked_residual(flat, flat + added, (flat + added,))
        np.testing.assert_array_equal(residual, 0)

    def test_chart_metrics_detect_impossible_streak(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "chart"
            make_chart(target)
            image = read_rgb(target / "occlusion.png")
        truth = measure_occlusion(image, edges(image))
        self.assertEqual(truth["barBoundaryP95AbsPx"], 0)
        self.assertEqual(truth["falseEdgeFractionInsideBar"], 0)
        np.testing.assert_array_equal(truth["hiddenStrandAbsContrast8"], [0, 0, 0])
        x0, _, _, _ = OCCLUDER
        image[83:118, x0 + 10:x0 + 13] = 0
        self.assertGreater(measure_occlusion(image, edges(image))["falseEdgeFractionInsideBar"], 0)

    def test_prevent_writing_generated_data_into_checkout(self):
        with self.assertRaisesRegex(ValueError, "outside the repository"):
            create_destination(REPO / "structural-test-output")

    def test_matching_edges_checks_both_false_and_missing_edges(self):
        truth = np.zeros((23, 23), dtype=bool)
        truth[:, 3] = True
        candidates = np.zeros_like(truth)
        candidates[:, [5, 19]] = True
        values = matching_edges(candidates, truth)
        self.assertEqual(values["precision"], 0.5)
        self.assertEqual(values["recall"], 1.0)
        self.assertAlmostEqual(values["f1"], 2 / 3)


if __name__ == "__main__":
    unittest.main()
