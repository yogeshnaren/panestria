"""Goal contract types. They are loaded when they are used: every command needs a module here, and few need a goal."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from panestria.contracts.acceptance import ContractRejected
    from panestria.contracts.goal import GoalContract, contract_sha256, load_contract, revise

__all__ = [
    "ContractRejected",
    "GoalContract",
    "contract_sha256",
    "load_contract",
    "revise",
]


if not TYPE_CHECKING:  # A type checker would accept every name otherwise.

    def __getattr__(name: str) -> Any:
        if name not in __all__:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        return getattr(
            import_module("panestria.contracts." + ("acceptance" if name == "ContractRejected" else "goal")), name
        )
