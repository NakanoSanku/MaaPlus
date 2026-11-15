from dataclasses import asdict
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import numpy
import pytest
from maa.pipeline import (
    JAnd, JColorMatch, JCustomRecognition, JDirectHit, JFeatureMatch,
    JNeuralNetworkClassify, JNeuralNetworkDetect, JOCR, JOr, JTemplateMatch,
)

from maaplus import Runtime, UI, locator_name
from maaplus.dev import Inspector
from maaplus.locator import _NAMES


@pytest.mark.parametrize("locator", [
    JDirectHit(), JTemplateMatch(template=["a.png"]), JFeatureMatch(template=["a.png"]),
    JColorMatch(lower=[[0, 0, 0]], upper=[[255, 255, 255]]), JOCR(expected=["ready"]),
    JNeuralNetworkClassify(model="classify.onnx"), JNeuralNetworkDetect(model="detect.onnx"),
    JAnd(), JOr(), JCustomRecognition(custom_recognition="ProjectRecognition"),
])
def test_all_supported_native_parameter_types_are_named(locator):
    original = asdict(locator)

    class ScreenUI(UI):
        MARKER = locator

    assert locator_name(locator) == "ScreenUI.MARKER"
    assert ScreenUI.locators() == {"MARKER": locator}
    assert asdict(locator) == original


def test_names_use_identity_keep_native_objects_and_first_registration():
    shared = JTemplateMatch(template=["start.png"])
    original = asdict(shared)

    class LoginUI(UI):
        START = shared
        ALIAS = shared
        CLOSE = JOCR(expected=["close"])
        description = "ignored"

    class OtherUI(UI):
        START = shared

    assert LoginUI.START is shared is OtherUI.START
    assert asdict(shared) == original
    assert locator_name(shared) == "LoginUI.START"
    assert _NAMES[id(shared)][0] is shared
    assert locator_name(JTemplateMatch(template=["start.png"])) is None

    class PlainUI:
        START = JOCR(expected=["start"])

    assert locator_name(PlainUI.START) is None
    assert list(LoginUI.locators()) == ["START", "ALIAS", "CLOSE"]


def test_init_scaffold_exports_a_native_named_ui(tmp_path):
    from maaplus.cli import main

    assert main(["init", str(tmp_path)]) == 0
    project_ui = runpy.run_path(str(tmp_path / "ui.py"))["UI"]
    assert issubclass(project_ui, UI)
    assert isinstance(project_ui.READY, JTemplateMatch)
    assert locator_name(project_ui.READY) == "UI.READY"
    assert project_ui.locators() == {"READY": project_ui.READY}


def test_inspection_includes_inheritance_overrides_and_definition_order():
    class BaseUI(UI):
        FIRST = JOCR(expected=["first"])
        SECOND = JOCR(expected=["second"])
        HIDDEN = JOCR(expected=["hidden"])

    class ChildUI(BaseUI):
        SECOND = JTemplateMatch(template=["override.png"])
        HIDDEN = None
        LAST = JOCR(expected=["last"])

    assert list(ChildUI.locators()) == ["FIRST", "SECOND", "LAST"]
    assert ChildUI.locators()["FIRST"] is BaseUI.FIRST
    assert locator_name(ChildUI.FIRST) == "BaseUI.FIRST"
    assert locator_name(ChildUI.SECOND) == "ChildUI.SECOND"
    ChildUI.locators().clear()
    assert len(ChildUI.locators()) == 3


@pytest.mark.parametrize("label", [None, "manual", ""])
def test_runtime_and_inspector_share_named_labels_and_keep_native_params(label, caplog):
    class LoginUI(UI):
        START = JTemplateMatch(template=["start.png"])

    image = numpy.zeros((2, 2, 3), dtype=numpy.uint8)
    detail = SimpleNamespace(hit=True, box=(0, 0, 1, 1))
    job = Mock(succeeded=True)
    job.wait.return_value = job
    job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(recognition=detail)])
    tasker = Mock()
    tasker.post_recognition.return_value = job
    debug = Mock()
    trace = Mock()
    runtime = Runtime(tasker=tasker, controller=object(), debug=debug, trace=trace)
    with caplog.at_level("DEBUG", logger="maaplus.runtime.recognition"):
        runtime.match(LoginUI.START, image, label=label)
    expected = "LoginUI.START" if label is None else label
    assert debug._match.call_args.args[3] == expected
    assert trace.write.call_args.kwargs["name"] == "LoginUI.START"
    assert tasker.post_recognition.call_args.args[1] is LoginUI.START
    assert "name=LoginUI.START" in caplog.text
    Inspector(tasker, debug=debug, output_dir=None).inspect(
        LoginUI.START, image, image_format="bgr", label=label,
    )
    assert debug._match.call_args.args[3] == expected


@pytest.mark.parametrize("locator, expected", [
    (JTemplateMatch(template=["plain.png"]), "TemplateMatch"),
    (JCustomRecognition(custom_recognition="ProjectRecognizer"), "ProjectRecognizer"),
])
def test_unnamed_fallbacks_are_unchanged(locator, expected):
    job = Mock(succeeded=True)
    job.wait.return_value = job
    job.get.return_value = SimpleNamespace(nodes=[SimpleNamespace(
        recognition=SimpleNamespace(hit=False, box=None),
    )])
    tasker = Mock()
    tasker.post_recognition.return_value = job
    debug = Mock()
    image = numpy.zeros((2, 2, 3), dtype=numpy.uint8)
    Runtime(tasker=tasker, controller=object(), debug=debug).match(locator, image)
    assert debug._match.call_args.args[3] == expected
    Inspector(tasker, debug=debug, output_dir=None).inspect(locator, image, image_format="bgr")
    assert debug._match.call_args.args[3] == expected
