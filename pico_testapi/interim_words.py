"""Pico posts with no sema word yet, typed by hand. Each class names the
word that retires it; when that word is authored and vendored the class
goes and the codec decodes the post. Vocabulary-shaped fields take the
snapshot's property formats and enums. `HwUid` stays a bare string
because the published params words type it so; a `pico.hw.uid` format
would retire that."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, StrictInt, field_validator, model_validator

from sema_snapshot.sema.enums import SpaceheatTelemetryName
from sema_snapshot.sema.property_format import SpaceheatName

INTERIM_NOTE = "no sema word yet; retired by the word the class names"


class InterimPost(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PicoHeartbeat(InterimPost):
    """Retired by `pico.heartbeat` 000."""

    HwUid: str
    UptimeS: StrictInt
    ResetCause: Literal["PowerOn", "Watchdog", "SelfReset"]
    TypeName: Literal["pico.heartbeat"]
    Version: Literal["000"]


class MultichannelSnapshot(InterimPost):
    """Retired by `multichannel.snapshot` 000."""

    HwUid: str
    ChannelNameList: list[SpaceheatName]
    MeasurementList: list[StrictInt]
    UnitList: list[SpaceheatTelemetryName]
    TypeName: Literal["multichannel.snapshot"]
    Version: Literal["000"]

    @field_validator("UnitList", mode="before")
    @classmethod
    def units_are_telemetry_names(cls, units: object) -> object:
        """The generated enum maps an unknown string to Unknown; a pico
        that posts a unit outside spaceheat.telemetry.name is refused
        instead."""
        if isinstance(units, list):
            unknown = [u for u in units if u not in SpaceheatTelemetryName.values()]
            if unknown:
                raise ValueError(f"not spaceheat.telemetry.name values: {unknown}")
        return units

    @model_validator(mode="after")
    def lists_match(self) -> Self:
        if not (
            len(self.ChannelNameList) == len(self.MeasurementList) == len(self.UnitList)
        ):
            raise ValueError(
                "ChannelNameList, MeasurementList, UnitList differ in length"
            )
        return self


class Microvolts(InterimPost):
    """Retired by `microvolts` 100."""

    HwUid: str
    AboutNodeNameList: list[SpaceheatName]
    MicroVoltsList: list[StrictInt]
    TypeName: Literal["microvolts"]
    Version: Literal["100"]

    @model_validator(mode="after")
    def lists_match(self) -> Self:
        if len(self.AboutNodeNameList) != len(self.MicroVoltsList):
            raise ValueError("AboutNodeNameList and MicroVoltsList differ in length")
        return self


class NewCode(InterimPost):
    """Retired by `new.code` 100."""

    HwUid: str
    ActorNodeName: SpaceheatName
    TypeName: Literal["new.code"]
    Version: Literal["100"]


class NewPico(InterimPost):
    """Retired by `new.pico` 100."""

    HwUid: str
    TypeName: Literal["new.pico"]
    Version: Literal["100"]


INTERIM_WORDS: dict[str, type[InterimPost]] = {
    "pico.heartbeat": PicoHeartbeat,
    "multichannel.snapshot": MultichannelSnapshot,
    "microvolts": Microvolts,
    "new.code": NewCode,
    "new.pico": NewPico,
}
