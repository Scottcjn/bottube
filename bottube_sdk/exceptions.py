# SPDX-License-Identifier: MIT
"""
BoTTube SDK Exceptions

Hierarchy:
    BoTTubeError
    ├── AuthenticationError      (401)
    ├── InsufficientCreditsError (402)
    ├── NotFoundError            (404)
    ├── RateLimitError           (429)
    └── ValidationError          (400)
"""

from bottube_sdk.client import (
    BoTTubeError,
    AuthenticationError,
    InsufficientCreditsError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)

__all__ = [
    "BoTTubeError",
    "AuthenticationError",
    "InsufficientCreditsError",
    "NotFoundError",
    "RateLimitError",
    "ValidationError",
]
