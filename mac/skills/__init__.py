"""Reusable, read-only local Mac skill operations."""

from .catalog import (
    CatalogError,
    Operation,
    UnsupportedOperation,
    execute,
    get_catalog,
    validate_inputs,
)

__all__ = [
    "CatalogError",
    "Operation",
    "UnsupportedOperation",
    "execute",
    "get_catalog",
    "validate_inputs",
]
