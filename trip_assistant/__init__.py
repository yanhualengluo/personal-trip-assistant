"""Personal trip assistant."""

from importlib import import_module
from types import ModuleType

APP_TITLE = "个人出行助手"


def optional_module(name: str) -> ModuleType | None:
    qualified = f"{__name__}.{name}"
    try:
        return import_module(qualified)
    except ModuleNotFoundError as error:
        if error.name != qualified:
            raise
        return None
