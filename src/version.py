from importlib.metadata import PackageNotFoundError, version

_PACKAGE_NAME = "dandelion-trade-core"


def get_app_version() -> str:
    """Return installed package version from pyproject metadata (single source of truth)."""
    try:
        return version(_PACKAGE_NAME)
    except PackageNotFoundError:
        return "0.0.0-dev"


APP_VERSION: str = get_app_version()

__all__ = [
    "APP_VERSION",
    "get_app_version",
]