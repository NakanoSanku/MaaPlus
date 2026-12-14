from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from maa.pipeline import (
    JAnd,
    JColorMatch,
    JCustomRecognition,
    JDirectHit,
    JFeatureMatch,
    JNeuralNetworkClassify,
    JNeuralNetworkDetect,
    JOCR,
    JOr,
    JRecognitionParam,
    JRecognitionType,
    JTemplateMatch,
)

from .geometry import Rect

if TYPE_CHECKING:
    import numpy


@runtime_checkable
class FrameMatcher(Protocol):
    """A synchronous, side-effect-free recognizer on the current BGR screenshot."""

    def match_frame(self, image: numpy.ndarray) -> Rect | None:
        """Return an absolute (x, y, width, height) box, or None on a miss."""
        ...


Locator = JRecognitionParam | FrameMatcher


_RECOGNITION_TYPES: dict[type[Any], JRecognitionType] = {
    JDirectHit: JRecognitionType.DirectHit,
    JTemplateMatch: JRecognitionType.TemplateMatch,
    JFeatureMatch: JRecognitionType.FeatureMatch,
    JColorMatch: JRecognitionType.ColorMatch,
    JOCR: JRecognitionType.OCR,
    JNeuralNetworkClassify: JRecognitionType.NeuralNetworkClassify,
    JNeuralNetworkDetect: JRecognitionType.NeuralNetworkDetect,
    JAnd: JRecognitionType.And,
    JOr: JRecognitionType.Or,
    JCustomRecognition: JRecognitionType.Custom,
}

_LOCATOR_TYPES = (*_RECOGNITION_TYPES, FrameMatcher)

# Strong references prevent identity reuse, and work with unhashable native parameters.
_NAMES: dict[int, tuple[Locator, str]] = {}


def locator_name(locator: Locator) -> str | None:
    """Return the first project name registered for this exact locator."""
    registered = _NAMES.get(id(locator))
    return None if registered is None else registered[1]


def _register_locator(value: Any, name: str) -> None:
    if isinstance(value, _LOCATOR_TYPES):
        _NAMES.setdefault(id(value), (value, name))
        return
    inner = getattr(value, "locator", None)
    if isinstance(inner, _LOCATOR_TYPES):
        _NAMES.setdefault(id(inner), (inner, name))
        return
    if isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            _register_locator(item, f"{name}[{index}]")


class UI:
    """Optional namespace that names recognition parameters without changing them."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for attribute, value in vars(cls).items():
            if attribute.startswith("__"):
                continue
            _register_locator(value, f"{cls.__name__}.{attribute}")

    @classmethod
    def locators(cls) -> dict[str, Locator]:
        """Inspect inherited and local locators in base-to-derived definition order."""
        attributes: dict[str, Any] = {}
        for base in reversed(cls.__mro__):
            attributes.update(vars(base))
        return {
            name: value for name, value in attributes.items()
            if isinstance(value, _LOCATOR_TYPES)
        }


def recognition_type(locator: Locator) -> JRecognitionType:
    """Resolve the MaaFramework recognition type for a locator."""
    try:
        return _RECOGNITION_TYPES[type(locator)]
    except KeyError as exc:
        raise TypeError(f"Unsupported recognition parameter: {type(locator).__name__}") from exc
