"""HTTP package. ``create_app`` is loaded when it is used: small commands need one module here, not the whole server."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from panestria.api.main import create_app

__all__ = ["create_app"]


if not TYPE_CHECKING:  # A type checker would accept every name otherwise.

    def __getattr__(name: str) -> Any:
        if name == "create_app":
            from panestria.api.main import create_app

            return create_app
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
