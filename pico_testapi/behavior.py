"""How the test API answers the pico right now."""

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, StrictFloat, StrictInt, model_validator


class ApiMode(StrEnum):
    """What every pico route does with a post until the mode changes."""

    Ok = "Ok"
    NotFound = "NotFound"
    Slow = "Slow"
    Drop = "Drop"
    Away = "Away"


class CtSettings(BaseModel):
    """The CT settings an Ftp Box params answer carries when ReadCt is true.
    Every one is required."""

    model_config = ConfigDict(extra="forbid")

    CtFundamentalChannelName: str
    CtPlainChannelName: str
    CtDeviceType: str
    """The CT clamped on, a gw1.device.type value such as YhdcSct006."""
    MainsHz: StrictInt
    CtRatio: StrictInt
    """Secondary turns per primary turn: 2000 for a 100 A : 50 mA CT."""
    CtPrimaryTurns: StrictInt
    CtBurdenOhms: StrictInt
    CtGainX1000: StrictInt
    AsyncCaptureDeltaCtMicroAmps: StrictInt


class Behavior(BaseModel):
    """The scripted behaviour, settable in-process or through the
    `/_behavior` route. Keys are PascalCase like every GridWorks JSON
    body. No sema word covers this test-control payload; a
    `pico.testapi.behavior` word would retire the hand-typed model."""

    model_config = ConfigDict(extra="forbid")

    Mode: ApiMode = ApiMode.Ok
    SlowS: StrictFloat = 8.0
    """How long a Slow answer waits before answering 200."""
    AwayS: StrictFloat = 30.0
    """How long an Away server refuses connections before listening
    again and returning to Ok."""
    ReadFlow: bool | None = None
    """Added to every Ftp Box params answer when set; left out when None. False
    leaves every flow setting out of the answer; True keeps the post's (or
    ParamsOverrides')."""
    ReadTemps: bool | None = None
    """Added to every params answer when set; left out when None."""
    ReadCt: bool | None = None
    """Added to every Ftp Box params answer when set; left out when None. True
    answers with the settings in Ct; False leaves every CT setting out of
    the answer."""
    Ct: CtSettings | None = None
    """The CT settings a ReadCt answer carries."""
    ParamsOverrides: dict[str, dict[str, StrictInt | StrictFloat | str | bool]] = {}
    """Per actor node name, the params answer's values that differ from
    the post, as the scada's layout would set them."""
    CodeUpdate: str | None = None
    """Path of the file served as a code update. Set together with
    CodeUpdateActors."""
    CodeUpdateActors: list[str] = []
    """Actor node names that receive CodeUpdate. Any other actor's
    code-update post is answered with the JSON body that means nothing
    is pending."""

    @model_validator(mode="after")
    def read_ct_has_settings(self) -> Self:
        if self.ReadCt and self.Ct is None:
            raise ValueError("ReadCt true needs Ct, the settings it answers with")
        return self

    @model_validator(mode="after")
    def code_update_names_its_actors(self) -> Self:
        if self.CodeUpdate is not None and not self.CodeUpdateActors:
            raise ValueError(
                "CodeUpdate needs CodeUpdateActors, the actors that receive the file"
            )
        if self.CodeUpdate is None and self.CodeUpdateActors:
            raise ValueError(
                "CodeUpdateActors needs CodeUpdate, the file those actors receive"
            )
        return self
