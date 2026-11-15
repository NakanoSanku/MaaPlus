from maa.pipeline import JTemplateMatch
from maaplus import UI


class CommonUI(UI):
    BACK = JTemplateMatch(
        template=["common/back.png"],
        threshold=[0.85],
    )

    LOADING = JTemplateMatch(
        template=["common/loading.png"],
        threshold=[0.85],
    )
