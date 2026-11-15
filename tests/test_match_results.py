from __future__ import annotations

import unittest
from types import SimpleNamespace

from maa.define import OCRResult
from maaplus import MatchResult


class MatchAccessorTests(unittest.TestCase):
    def test_native_ocr_results_are_exposed_without_rebuilding(self) -> None:
        best = OCRResult(box=[1, 2, 3, 4], score=0.9, text="ready")
        other = OCRResult(box=[5, 6, 7, 8], score=0.8, text="")
        result = MatchResult(SimpleNamespace(best_result=best, filtered_results=[best, other]))
        self.assertIs(result.best, best)
        self.assertEqual(result.text, "ready")
        self.assertEqual(result.score, 0.9)
        self.assertEqual(result.boxes, ((1, 2, 3, 4), (5, 6, 7, 8)))
        self.assertEqual(result.texts, ("ready", ""))

    def test_missing_and_mixed_native_fields_are_safe(self) -> None:
        for detail in (None, SimpleNamespace(), SimpleNamespace(best_result=None, filtered_results=None)):
            with self.subTest(detail=detail):
                result = MatchResult(detail)
                self.assertIsNone(result.best)
                self.assertIsNone(result.text)
                self.assertIsNone(result.score)
                self.assertEqual(result.boxes, ())
                self.assertEqual(result.texts, ())
        best = SimpleNamespace(score=0.75)
        result = MatchResult(SimpleNamespace(
            best_result=best,
            filtered_results=[best, None, SimpleNamespace(box=[1, 2, 3, 4], text="a")],
        ))
        self.assertIs(result.best, best)
        self.assertIsNone(result.text)
        self.assertEqual(result.score, 0.75)
        self.assertEqual(result.boxes, ((1, 2, 3, 4),))
        self.assertEqual(result.texts, ("a",))

    def test_malformed_duck_typed_fields_never_raise(self) -> None:
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("unavailable")

        for detail in (
            Broken(),
            SimpleNamespace(best_result=Broken(), filtered_results=1),
            SimpleNamespace(best_result=SimpleNamespace(text=12, score=10**1000),
                            filtered_results=[Broken(), SimpleNamespace(box=[1], text=None)]),
        ):
            result = MatchResult(detail)
            self.assertIsNone(result.text)
            self.assertIsNone(result.score)
            self.assertEqual(result.boxes, ())
            self.assertEqual(result.texts, ())


