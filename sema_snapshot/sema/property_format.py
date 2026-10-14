import re
from typing import Annotated

from pydantic import BeforeValidator, Field, StrictFloat


# --- patterns ---
FIRMWARE_COMMIT_PATTERN = re.compile(r"^([0-9a-f]{40}(-dirty)?|unstamped)$")

SPACEHEAT_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


# --- methods ---
def is_firmware_commit(v: str) -> str:
    if not isinstance(v, str):
        raise ValueError(f"<{v}>: firmware.commit must be a string.")

    if not FIRMWARE_COMMIT_PATTERN.fullmatch(v):
        raise ValueError(
            f"<{v}>: Fails firmware.commit format (a 40-character lowercase "
            "git hash, optionally suffixed -dirty, or the literal unstamped)."
        )

    return v


def is_positive_int(v: int) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise TypeError("Not an int!")
    if v <= 0:
        raise ValueError(f"{v} must be positive")
    return v


def is_spaceheat_name(v: str) -> str:
    if not isinstance(v, str):
        raise ValueError(f"<{v}>: SpaceheatName must be a string.")

    if len(v) > 64:
        raise ValueError(f"<{v}>: SpaceheatName exceeds maximum length of 64.")

    if not SPACEHEAT_NAME_PATTERN.fullmatch(v):
        raise ValueError(f"<{v}>: Fails SpaceheatName format.")

    return v


# --- annotated types ---
FirmwareCommit = Annotated[
    str,
    BeforeValidator(is_firmware_commit),
]

PositiveFloat = Annotated[
    StrictFloat,
    Field(gt=0),
]

PositiveInt = Annotated[
    int,
    BeforeValidator(is_positive_int),
]

SpaceheatName = Annotated[
    str,
    BeforeValidator(is_spaceheat_name),
]
