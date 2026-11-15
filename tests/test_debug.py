from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy

try:
    from PIL import Image
except ImportError:  # Optional ``maaplus[debug]`` dependency is absent.
    Image = None  # type: ignore[assignment]

from maa.pipeline import JTemplateMatch
from maaplus import Debug, Runtime, Tick
from maaplus.debug import _static_roi


@unittest.skipIf(Image is None, "Pillow extra is not installed")
class DebugTests(unittest.TestCase):
    def test_draw_preserves_source_and_writes_metadata(self) -> None:
        image = numpy.zeros((20, 30, 3), dtype=numpy.uint8)
        original = image.copy()
        with tempfile.TemporaryDirectory() as directory:
            path = Debug(directory).draw(image, (2, 3, 5, 4), label="battle")
            self.assertTrue(path.exists())
            self.assertTrue(numpy.array_equal(image, original))
            with Image.open(path) as rendered:
                payload = json.loads(rendered.info["maaplus"])
                self.assertEqual(rendered.size, (480, 84))
                self.assertEqual(payload["image_size"], [30, 20])
                self.assertEqual(payload["boxes"][0]["box"], [2, 3, 5, 4])

    def test_retention_keeps_newest_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            debug = Debug(directory, max_images=2)
            for _ in range(3):
                debug.draw(numpy.zeros((4, 4, 3), dtype=numpy.uint8))
            self.assertEqual(len(list(Path(directory).glob("maaplus-*.png"))), 2)

    def test_tick_draw_is_noop_when_disabled(self) -> None:
        runtime = Runtime(tasker=object(), controller=object())
        self.assertIsNone(Tick(runtime, numpy.zeros((4, 4, 3), dtype=numpy.uint8)).draw((0, 0, 2, 2)))

    def test_runtime_match_attaches_debug_path_without_mutating_image(self) -> None:
        image = numpy.zeros((20, 30, 3), dtype=numpy.uint8)
        detail = SimpleNamespace(hit=True, box=(4, 5, 8, 6))
        job = Mock(succeeded=True)
        job.wait.return_value = job
        job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(recognition=detail)])
        tasker = Mock()
        tasker.post_recognition.return_value = job
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(
                tasker=tasker, controller=object(), debug=Debug(directory)
            )
            result = runtime.match(JTemplateMatch(template=["button.png"]), image)
            self.assertTrue(result.hit)
            self.assertIsNotNone(result.debug_path)
            self.assertTrue(result.debug_path.is_file())
            self.assertTrue(numpy.array_equal(image, numpy.zeros_like(image)))

    def test_runtime_trace_links_debug_path_and_image_hash(self) -> None:
        image = numpy.zeros((4, 4, 3), dtype=numpy.uint8)
        detail = SimpleNamespace(hit=False, box=None)
        job = Mock(succeeded=True)
        job.wait.return_value = job
        job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(recognition=detail)])
        tasker = Mock()
        tasker.post_recognition.return_value = job
        trace = Mock()
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(tasker=tasker, controller=object(), debug=Debug(directory), trace=trace)
            result = runtime.match(JTemplateMatch(template=["button.png"]), image)

        event_name = trace.write.call_args.args[0]
        event = trace.write.call_args.kwargs
        self.assertEqual(event_name, "recognition")
        self.assertEqual(event["debug_path"], result.debug_path)
        self.assertTrue(event["image_sha256"])

    def test_static_roi_follows_maa_zero_negative_and_offset_rules(self) -> None:
        self.assertEqual(_static_roi(JTemplateMatch(template=[], roi=(10, 20, 0, 0)), 100, 80), (10, 20, 90, 60))
        self.assertEqual(_static_roi(JTemplateMatch(template=[], roi=(-10, -20, -30, -40)), 100, 80), (60, 20, 30, 40))
        self.assertEqual(_static_roi(JTemplateMatch(template=[], roi=(10, 20, 30, 40), roi_offset=(2, 3, 4, 5)), 100, 80), (12, 23, 34, 45))


if __name__ == "__main__":
    unittest.main()


def _match_runtime(debug, hits):
    """Runtime whose native recognition returns the given hit flags in order."""
    details = iter(SimpleNamespace(hit=hit, box=(1, 1, 2, 2) if hit else None) for hit in hits)

    def post_recognition(*args, **kwargs):
        job = Mock(succeeded=True)
        job.wait.return_value = job
        job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(recognition=next(details))])
        return job

    tasker = Mock()
    tasker.post_recognition.side_effect = post_recognition
    return Runtime(tasker=tasker, controller=object(), debug=debug)


@unittest.skipIf(Image is None, "Pillow extra is not installed")
class DebugSavePolicyTests(unittest.TestCase):
    def test_rejects_unknown_policy_and_buffer(self) -> None:
        with self.assertRaises(ValueError):
            Debug(".", save="misses")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            Debug(".", buffer=0)

    def test_hits_policy_writes_hits_and_buffers_misses(self) -> None:
        image = numpy.zeros((8, 8, 3), dtype=numpy.uint8)
        with tempfile.TemporaryDirectory() as directory:
            debug = Debug(directory, save="hits")
            runtime = _match_runtime(debug, [True, False])
            hit = runtime.match(JTemplateMatch(template=["a.png"]), image)
            miss = runtime.match(JTemplateMatch(template=["b.png"]), image)
            self.assertTrue(hit.debug_path.is_file())
            self.assertIsNone(miss.debug_path)
            self.assertEqual(debug.pending, 1)
            self.assertEqual(len(list(Path(directory).glob("maaplus-*.png"))), 1)
            paths = debug.flush()
            self.assertEqual(paths, [miss.debug_path])
            self.assertTrue(miss.debug_path.is_file())
            self.assertEqual(debug.pending, 0)

    def test_on_failure_policy_writes_nothing_and_keeps_newest_buffer(self) -> None:
        image = numpy.zeros((8, 8, 3), dtype=numpy.uint8)
        with tempfile.TemporaryDirectory() as directory:
            debug = Debug(directory, save="on_failure", buffer=2)
            runtime = _match_runtime(debug, [True, False, True])
            results = [runtime.match(JTemplateMatch(template=[f"{i}.png"]), image) for i in range(3)]
            self.assertFalse(list(Path(directory).glob("*.png")))
            self.assertTrue(all(result.debug_path is None for result in results))
            paths = debug.flush()
            self.assertEqual(len(paths), 2)
            self.assertIsNone(results[0].debug_path)
            self.assertEqual([results[1].debug_path, results[2].debug_path], paths)

    def test_failure_report_flushes_buffered_recognitions(self) -> None:
        from maaplus.dev import TraceSession
        image = numpy.zeros((8, 8, 3), dtype=numpy.uint8)
        with tempfile.TemporaryDirectory() as directory:
            with TraceSession(directory) as session:
                debug = session.create_debug(save="on_failure")
                runtime = _match_runtime(debug, [False])
                runtime.match(JTemplateMatch(template=["gone.png"]), image)
                report = session.failure_report("task", RuntimeError("boom"), attempts=1)
                summary = json.loads((report.parent / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(len(summary["debug_paths"]), 1)
                self.assertTrue(Path(summary["debug_paths"][0]).is_file())
                self.assertEqual(debug.pending, 0)
