"""Editable test fixtures scoped to an individual test or isolated SDK replay."""
from dataclasses import fields

from core.infrastructure import configs


class Overrides:
    def __init__(self, snapshot):
        for field in fields(snapshot):
            name = field.name.removeprefix("_")
            value = getattr(snapshot, name)
            setattr(self, name, list(value) if isinstance(value, tuple) else value)

    def reload(self, raw):
        self.__init__(configs.RuntimeConfig.from_mapping(raw, revision=self.REVISION + 1))


def overrides() -> Overrides:
    active = configs.current_config()
    if not isinstance(active, Overrides):
        active = Overrides(active)
        configs._selected.set(active)
    return active
