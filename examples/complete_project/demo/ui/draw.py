from maa.pipeline import JOCR, JTemplateMatch
from maaplus import UI


class DrawUI(UI):
    MARKER = JTemplateMatch(
        template=["draw/marker.png"],
        threshold=[0.85],
    )

    FREE_DRAW = JOCR(
        expected=["免费"],
    )

    CONFIRM = JOCR(
        expected=["确定"],
    )

    RESULT_CLOSE = JTemplateMatch(
        template=["draw/result_close.png"],
        threshold=[0.85],
    )
