"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fieldkit import guard
from fieldkit.config import Common, env_int, env_str


@dataclass(frozen=True)
class Settings:
    common: Common
    # One sweep a day; the mail goes out at the end of a sweep that found something to show.
    schedule: str
    # Most listings and group buys judged in one sweep; the rest are shown unranked at once and
    # judged by a later sweep.
    judge_cap: int
    # Where he orders from, nearest first: a group buy's shops are listed in this order.
    regions: tuple[str, ...]
    # Hostnames the pages answer to: ENDGAME_ALLOWED_HOSTS and the public URL; None accepts any.
    hosts: frozenset[str] | None

    @property
    def watch_on(self) -> bool:
        """``ENDGAME_SCHEDULE=off`` runs the collection pages alone: no sweep, by schedule or
        by hand."""
        return self.schedule.strip().lower() != "off"

    @property
    def img_dir(self) -> Path:
        return self.common.data_dir / "img"


def load() -> Settings:
    common = Common.load("ENDGAME")
    s = Settings(
        common=common,
        schedule=env_str("ENDGAME_SCHEDULE", "0 7 * * *"),
        judge_cap=env_int("ENDGAME_JUDGE_CAP", 80),
        regions=tuple(
            r.strip()
            for r in env_str("ENDGAME_REGIONS", "United Kingdom,Europe").split(",")
            if r.strip()
        ),
        hosts=guard.allowed_hosts(env_str("ENDGAME_ALLOWED_HOSTS"), common.public_url),
    )
    s.img_dir.mkdir(parents=True, exist_ok=True)
    return s
