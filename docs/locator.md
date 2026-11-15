# Locators

A Locator is a MaaFramework recognition parameter object. Import recognition types directly from
`maa.pipeline`; MaaPlus passes them to the native tasker without rebuilding them. MaaPlus keeps
`Locator` as a type annotation for the native `JRecognitionParam` union.

## Named locators

`UI` is an optional base class for project UI definitions:

```python
from maa.pipeline import JOCR, JTemplateMatch
from maaplus import UI, locator_name

class LoginUI(UI):
    START = JTemplateMatch(template=["login/start.png"], threshold=[0.85])
    CLOSE = JOCR(expected=["关闭"])

assert locator_name(LoginUI.START) == "LoginUI.START"
assert list(LoginUI.locators()) == ["START", "CLOSE"]
```

Names are registered by object identity when a subclass is created. The registry holds a strong
reference; it never wraps, copies, or injects attributes into native recognition parameters. The
first registered name wins when the same object is assigned to multiple attributes or classes.
`locator_name(locator)` returns `None` for an unnamed object. Plain UI classes remain supported.

`locators()` returns a fresh dictionary of attribute names to the actual native objects. It includes
inherited definitions, in base-to-derived definition order (reverse MRO for multiple inheritance).
Overriding an attribute replaces its value at its original position; shadowing it with a non-locator
removes it from the result. Inherited objects retain their original registered names. Only class
creation registers names; later attribute assignment does not rename or register a locator.

Runtime debug captions default to the registered name, as does `maaplus.dev.Inspector`. An explicit
`label=` wins, including an empty string. Unnamed locators retain the native recognition-type or
custom-recognition-name fallback. Recognition debug logs include the registered name, and
`recognition` trace events carry `name` (or `None`), independently of a caption override.

## Native recognition parameters

```python
from maa.pipeline import JOCR, JTemplateMatch

START = JTemplateMatch(
    template=["start.png"],
    threshold=[0.85],
    roi=(0, 0, 1280, 720),
)
CONFIRM = JOCR(expected=["确认"])
```

Use any supported native fields directly. Template paths are relative to the resource bundle's
`image/` directory. For several images with the same recognition parameters, use one
`JTemplateMatch(template=["start_a.png", "start_b.png"], threshold=[0.85])`.

Other native types include `JFeatureMatch`, `JColorMatch`, and `JCustomRecognition`.
The calling code is the same for every recognition type:

```python
if result := tick.match(START):
    result.click()
```

`result.best` returns the native `RecognitionDetail.best_result` unchanged. `result.text` and
`result.score` return its OCR text and recognition score when available, otherwise `None`.
`result.boxes` and `result.texts` expose tuples of boxes and OCR texts from `filtered_results`;
missing fields yield empty tuples. MaaPlus does not rebuild native recognition results.
Malformed or unavailable native fields are ignored by these convenience accessors.

Within a Tick, recognition is memoized by locator object identity. Reusing the same locator returns
the same `MatchResult`, including a miss. `tick.match(START, fresh=True)` reruns recognition against
that Tick's fixed screenshot and replaces the cached result. A new Tick always has an empty cache.
Separate locator objects have separate cache entries, even with identical parameters. Cached calls
keep the first label and artifact; use `fresh=True` to produce another recognition artifact. Failed
recognition calls that raise are not cached. Actions never replace the fixed screenshot.

## Ordered fallback with JOr

`JOr` tries members in order and returns the first successful recognition. Each member is an
inline recognition dictionary in MaaFramework's pipeline format:

```python
from maa.pipeline import JOr

START = JOr(any_of=[
    {
        "recognition": {
            "type": "TemplateMatch",
            "param": {"template": ["start.png"], "threshold": [0.85]},
        },
    },
    {
        "recognition": {
            "type": "OCR",
            "param": {"expected": ["挑战"]},
        },
    },
])
```

Use ordered fallback when algorithms, ROIs, or other parameters differ. Multiple equivalent
templates can stay in one `JTemplateMatch`.

## Requiring all members with JAnd

`JAnd` requires every member to match. `box_index` selects which top-level member supplies the
result box, including the default target for `MatchResult.click()`:

```python
from maa.pipeline import JAnd

READY_TO_START = JAnd(
    all_of=[
        {
            "recognition": {
                "type": "TemplateMatch",
                "param": {"template": ["battle/title.png"]},
            },
        },
        {
            "recognition": {
                "type": "TemplateMatch",
                "param": {"template": ["battle/start.png"]},
            },
        },
    ],
    box_index=1,
)

if ready := tick.match(READY_TO_START):
    ready.click()  # Uses the battle/start.png result box.
```

Choose a zero-based `box_index` within the member list. Studio checks empty combinations, invalid
indices, missing references, and cycles before saving or validating recognition.

## Nested combinations

Nested members use `"type": "And"` or `"type": "Or"`, with `all_of` or `any_of` inside `param`.
The nested value is an inline dictionary, not a bare parameter object. MaaPlus does not add a
separate combination syntax or change member order.

[MaaPlus Studio](../studio/README.md) lets you select members visually and generates the nested
native dictionaries. It expands cross-module references inline, so generated UI modules do not
depend on each other. Recognition validation and Python generation share the same config compiler.

Keep task transitions and action sequences in handlers and navigation code. Combinations describe
recognition conditions. Custom recognition callbacks and their registration remain application-owned;
see [the complete example](../examples/complete_project/CUSTOM_RECOGNITION.md).

Studio imports current `maa.pipeline` definitions only, including ordinary Python import aliases.
Inline combinations use the structured `recognition: {type, param}` format shown above.
Unsupported imports and definitions are rejected with a source location, and the file stays unchanged.
