# SPDX-License-Identifier: Apache-2.0
"""Living Proof Labs capability verifier."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("livingproof-verifier")
except PackageNotFoundError:
    __version__ = "0.1.dev0"

__all__ = ["__version__"]
