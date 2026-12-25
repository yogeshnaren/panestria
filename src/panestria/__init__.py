"""Installed panestria package."""

__all__ = ["package_version"]


def package_version() -> str:
    from importlib.metadata import version  # Every command loads this package, and hardly any needs the version.

    return version("panestria")
