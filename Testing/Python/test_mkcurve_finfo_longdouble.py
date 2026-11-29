"""MK-Curve must not take its dtype from ``np.finfo(float).eps``.

Windows CI, Slicer 5.12.4 (numpy 2.4.6): 15 DKI / MK-Curve tests failed with
"TypeError: array type float64 is unsupported in linalg". Mechanism: on Windows
(MSVC) ``np.longdouble`` is 64 bit, so ``np.dtype(np.longdouble)`` compares and
hashes equal to ``np.dtype(np.float64)``. numpy keeps ``finfo`` objects in a
dict keyed by dtype. If ``np.finfo(np.longdouble)`` is the first ``finfo`` call
in the process (nibabel.casting does this at import), its object is stored
under the float64 key, and later ``np.finfo(float).eps`` is a ``np.longdouble``
scalar. numpy >= 2.4 builds finfo constants in the dtype's own scalar type
(numpy 2.0 returned a float64 eps here), and NEP 50 promotes
``np.maximum(float64_array, longdouble_scalar)`` to a longdouble array whose
dtype name is "float64". ``np.linalg.solve`` then rejects it.

The test poisons the cache the same way and checks that the MK-Curve chunk fit
gives float64 results that equal the clean run bit for bit. It runs only where
the poisoning has that effect (numpy >= 2.4 with a 64-bit longdouble: Windows,
or macOS arm64); elsewhere it skips with the reason.
"""

import unittest

import numpy as np

from microstructure import mkcurve_tensor
from microstructure.mkcurve import _fit_chunk
from microstructure.mkcurve_tensor import _SyntheticB0Fitter, design_matrix, fit_wlls
from Testing.Python.test_microstructure_dki import synthetic_case


def _clear_mkcurve_caches():
    for value in vars(mkcurve_tensor).values():
        if callable(getattr(value, "cache_clear", None)):
            value.cache_clear()


class MKCurveFinfoLongdoubleTests(unittest.TestCase):
    def setUp(self):
        cache = np.finfo._finfo_cache
        saved = dict(cache)

        def restore():
            cache.clear()
            cache.update(saved)
            _clear_mkcurve_caches()

        self.addCleanup(restore)
        self._cache = cache
        # Clean reference state on every platform: float64 first, as numpy's own macOS check does.
        cache.clear()
        np.finfo(np.float64)
        np.finfo(np.longdouble)
        _clear_mkcurve_caches()
        self.assertIs(type(np.finfo(float).eps), np.float64)

    def _poison(self):
        self._cache.clear()
        np.finfo(np.dtype(np.longdouble))
        _clear_mkcurve_caches()
        if type(np.finfo(float).eps) is not np.longdouble:
            self.skipTest("np.finfo(np.longdouble) does not replace the float64 finfo here "
                          f"(numpy {np.__version__}, longdouble itemsize {np.dtype(np.longdouble).itemsize})")
        with self.assertRaises(TypeError):  # the CI condition: a longdouble array named float64
            np.linalg.solve(np.eye(2), np.maximum(np.ones(2), np.finfo(float).eps))

    def _assert_same_float64(self, clean, poisoned, label):
        if isinstance(clean, tuple):
            self.assertEqual(len(clean), len(poisoned), label)
            for index, (left, right) in enumerate(zip(clean, poisoned)):
                self._assert_same_float64(left, right, f"{label}[{index}]")
            return
        if isinstance(clean, dict):
            self.assertEqual(clean.keys(), poisoned.keys(), label)
            for key in clean:
                self._assert_same_float64(clean[key], poisoned[key], f"{label}[{key}]")
            return
        clean, poisoned = np.asarray(clean), np.asarray(poisoned)
        if clean.dtype.kind == "f":
            self.assertIs(poisoned.dtype.type, np.float64, label)
        np.testing.assert_array_equal(poisoned, clean, err_msg=label)

    def test_chunk_fit_is_float64_and_exact_after_longdouble_finfo(self):
        case = synthetic_case(noisy=True)
        design = design_matrix(case["bvals"], case["bvecs"])
        signals = case["data"].reshape(-1, len(design))
        grid = np.linspace(100.0, 2200.0, 80)  # >= 64 values: fit_fast and fit_grid route
        short_grid = np.arange(100.0, 2200.0, 100.0)  # < 64 values: fit route
        runs = {
            "fast_batched": lambda: _fit_chunk((signals, design, grid, 0.5, "batched")),
            "fast_reference": lambda: _fit_chunk((signals, design, grid, 0.5, "reference")),
            "short_batched": lambda: _fit_chunk((signals, design, short_grid, 0.5, "batched")),
            "wlls_batched": lambda: fit_wlls(signals, design, solver="batched"),
            "fit_fast": lambda: _SyntheticB0Fitter(signals, design, solver="batched").fit_fast(signals[:, 0].copy()),
        }
        clean = {name: run() for name, run in runs.items()}
        self._poison()
        for name, run in runs.items():
            self._assert_same_float64(clean[name], run(), name)

    def test_eps_constant_equals_float64_machine_epsilon(self):
        self.assertIs(type(mkcurve_tensor._F64_EPS), float)
        self.assertEqual(mkcurve_tensor._F64_EPS, float(np.finfo(np.float64).eps))


if __name__ == "__main__":
    unittest.main()
