from __future__ import annotations

from maaplus import GraphNavigator

from ..ui.common import CommonUI
from ..ui.draw import DrawUI
from ..ui.explore import ExploreUI
from ..ui.home import HomeUI
from .scene import Scene


class YYSNavigator(GraphNavigator[Scene]):
    """Restore stable application contexts through the home hub."""

    def __init__(self) -> None:
        super().__init__()
        self.scene(Scene.HOME, HomeUI.MARKER)
        self.scene(Scene.EXPLORE, ExploreUI.MARKER)
        self.scene(Scene.DRAW, DrawUI.MARKER)
        self.link(Scene.HOME, Scene.EXPLORE, HomeUI.EXPLORE)
        self.link(Scene.HOME, Scene.DRAW, HomeUI.DRAW)
        self.link(Scene.EXPLORE, Scene.HOME, CommonUI.BACK)
        self.link(Scene.DRAW, Scene.HOME, CommonUI.BACK)
