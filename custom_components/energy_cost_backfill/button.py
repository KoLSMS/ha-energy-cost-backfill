"""Buttons to preview / execute the backfill."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BackfillConfigEntry, BackfillManager
from .const import DOMAIN

BUTTONS: tuple[tuple[ButtonEntityDescription, bool], ...] = (
    (ButtonEntityDescription(key="preview", translation_key="preview", icon="mdi:calculator"), True),
    (
        ButtonEntityDescription(
            key="execute",
            translation_key="execute",
            icon="mdi:database-arrow-down",
            entity_category=EntityCategory.CONFIG,
        ),
        False,
    ),
)


def device_info(entry: BackfillConfigEntry) -> DeviceInfo:
    """Shared device for all entities of an entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Energy Cost Backfill & Fix",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BackfillConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up buttons."""
    async_add_entities(
        BackfillButton(entry, description, dry_run) for description, dry_run in BUTTONS
    )


class BackfillButton(ButtonEntity):
    """Runs the backfill (or a preview of it)."""

    _attr_has_entity_name = True

    def __init__(
        self, entry: BackfillConfigEntry, description: ButtonEntityDescription, dry_run: bool
    ) -> None:
        self.entity_description = description
        self._manager: BackfillManager = entry.runtime_data
        self._dry_run = dry_run
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(entry)

    async def async_press(self) -> None:
        await self._manager.async_run(dry_run=self._dry_run)
