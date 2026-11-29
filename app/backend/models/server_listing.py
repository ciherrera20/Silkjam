import enum
from typing import Literal, Self

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, PrivateAttr, model_validator


class SleepProperties(BaseModel):
    timeout: PositiveInt | None = None
    motd: str | None = None
    waking_kick_msg: str = Field(
        default="§eServer is waking up, try again soon...", alias="waking-kick-msg"
    )


class BackupStrategy(enum.StrEnum):
    EXPONENTIAL = "exponential"
    FIXED = "fixed"

    def __str__(self) -> str:
        return self.value


class BackupClock(enum.StrEnum):
    GAMEPLAY = "gameplay"
    REALTIME = "realtime"


class RconFlushBackupProperties(BaseModel):
    mode: Literal["rcon_flush"] = "rcon_flush"
    force_flush: bool = False


class RestartBackupProperties(BaseModel):
    mode: Literal["restart"] = "restart"
    announcement: str = "§eServer will restart for a backup in {remaining}."
    announce_at: list[PositiveInt] = Field(default_factory=lambda: [300, 60, 30, 5])

    @model_validator(mode="after")
    def validate_announcement_schedule(self) -> Self:
        if len(set(self.announce_at)) != len(self.announce_at):
            raise ValueError("announce_at values must be unique")
        if self.announce_at != sorted(self.announce_at, reverse=True):
            raise ValueError("announce_at values must be in descending order")
        return self


type BackupWhenRunning = Literal["disabled"] | RconFlushBackupProperties | RestartBackupProperties


class BackupProperties(BaseModel):
    interval: PositiveInt | None
    max_backups: NonNegativeInt
    strategy: BackupStrategy = BackupStrategy.EXPONENTIAL
    enabled: bool
    clock: BackupClock = BackupClock.GAMEPLAY
    backup_when_running: BackupWhenRunning = "disabled"


class Version(BaseModel):
    name: str
    protocol: int


UNKNOWN_VERSION = Version(name="unknown", protocol=0)


class ServerListing(BaseModel):
    version: Version = UNKNOWN_VERSION
    sleep_properties: SleepProperties = SleepProperties()
    backup_properties: BackupProperties = BackupProperties(
        interval=60, max_backups=1, strategy=BackupStrategy.EXPONENTIAL, enabled=False
    )
    jvm_flags: list[str] = ["-Xmx2G"]
    enabled: bool

    # Annotate listing as valid or not
    _errors: list[str] = PrivateAttr(default_factory=list)

    @property
    def valid(self) -> bool:
        return len(self._errors) == 0

    @property
    def errors(self) -> list[str]:
        return self._errors
