from __future__ import annotations

from typing import Any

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

Locator = JRecognitionParam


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

# Strong references prevent identity reuse, and work with unhashable native parameters.
_NAMES: dict[int, tuple[Locator, str]] = {}


def locator_name(locator: Locator) -> str | None:
    """Return the first project name registered for this exact native object."""
    registered = _NAMES.get(id(locator))
    return None if registered is None else registered[1]


class UI:
    """Optional namespace that names native recognition parameters without changing them."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for attribute, locator in vars(cls).items():
            if isinstance(locator, tuple(_RECOGNITION_TYPES)):
                _NAMES.setdefault(id(locator), (locator, f"{cls.__name__}.{attribute}"))

    @classmethod
    def locators(cls) -> dict[str, Locator]:
        """Inspect inherited and local locators in base-to-derived definition order."""
        attributes: dict[str, Any] = {}
        for base in reversed(cls.__mro__):
            attributes.update(vars(base))
        return {
            name: value for name, value in attributes.items()
            if isinstance(value, tuple(_RECOGNITION_TYPES))
        }


def recognition_type(locator: Locator) -> JRecognitionType:
    """Resolve the MaaFramework recognition type for a locator."""
    try:
        return _RECOGNITION_TYPES[type(locator)]
    except KeyError as exc:
        raise TypeError(f"Unsupported recognition parameter: {type(locator).__name__}") from exc
