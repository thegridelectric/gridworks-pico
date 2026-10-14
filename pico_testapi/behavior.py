"""How the test API answers the pico right now."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, StrictFloat, StrictInt


class ApiMode(StrEnum):
    """What every pico route does with a post until the mode changes."""

    Ok = "Ok"
    NotFound = "NotFound"
    Slow = "Slow"
    Drop = "Drop"
    Away = "Away"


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
    ReadTemps: bool | None = None
    """Added to every params answer when set; left out when None."""
    ParamsOverrides: dict[str, dict[str, StrictInt | StrictFloat | str | bool]] = {}
    """Per actor node name, the params answer's values that differ from
    the post, as the scada's layout would set them."""
    CodeUpdate: str | None = None
    """Path of a file whose bytes answer `code-update`; None answers the
    JSON body that means no update is pending."""
