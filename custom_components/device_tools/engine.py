"""Modification engine orchestrating all Device Tools modifications."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from .const import (
    CONF_ASSIGNED_ENTITIES,
    CONF_CONNECTIONS,
    CONF_DEVICE_ID,
    CONF_ENTITIES,
    CONF_ENTITY_CATEGORY,
    CONF_ENTITY_REGISTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_IDENTIFIERS,
    CONF_LINKED_DEVICE_IDS,
    CONF_MODIFICATION_DATA,
    CONF_MODIFICATION_ENTRY_ID,
    CONF_MODIFICATION_ORIGINAL_DATA,
    CONF_VIA_DEVICE_ID,
    DOMAIN,
    ENTITY_CATEGORY_DEFAULT,
    ENTRY_TYPE_NONE,
    MODIFIABLE_ATTRIBUTES,
    MODIFICATION_PRECEDENCE,
    ModificationType,
)
from .entry_handler import (
    DeviceHandler,
    EntityHandler,
    EntryHandler,
    get_device_data,
    get_entity_data,
    is_link_identifier,
)
from .original_data_store import KIND_DEVICES, KIND_ENTITIES, OriginalDataStore
from .utils import (
    added_connections,
    assigned_entities,
    async_get_device,
    async_resolve_device_id,
    entity_registry_ids,
    link_identifier,
    linked_device_ids,
    merge_sources,
    modification_data,
    modification_entry_id,
    modification_is_custom_entry,
    modification_type,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_MISSING_REFERENCES = "missing_references"


class ModificationEngine:
    """Single orchestrator for all modifications.

    Every loaded config entry contributes to the desired state of the entities and
    devices it targets. Whenever a config entry or a targeted registry entry changes,
    the affected entities and devices are reconciled with their desired state.
    """

    def __init__(self, hass: HomeAssistant, store: OriginalDataStore) -> None:
        """Initialize the engine."""
        self._hass = hass
        self._store = store
        self._config_entries: dict[str, ConfigEntry[Any]] = {}
        self._targets: dict[str, tuple[set[str], set[str]]] = {}
        self._entity_handlers: dict[str, EntityHandler] = {}
        self._device_handlers: dict[str, DeviceHandler] = {}
        self._unsub: list[CALLBACK_TYPE] = []
        self._stale_original_data_forgotten = False

    @property
    def store(self) -> OriginalDataStore:
        """Return the original data store."""
        return self._store

    async def async_start(self) -> None:
        """Load persisted data and start listening for registry updates."""
        await self._store.async_load()
        self._unsub = [
            self._hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                self._async_on_entity_registry_updated,
            ),
            self._hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
                self._async_on_device_registry_updated,
            ),
        ]
        if self._hass.state is not CoreState.running:
            self._hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._async_on_started
            )

    @callback
    def async_stop(self) -> None:
        """Stop listening for registry updates."""
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    @callback
    def _async_on_started(self, _event: Event) -> None:
        """Handle Home Assistant being started."""
        self._async_forget_stale_original_data()

    @callback
    def _async_forget_stale_original_data(self) -> None:
        """Forget original values of attributes that no modification controls.

        This only happens if a modification could not be unloaded properly, e.g.
        because it failed to set up. The registry is left untouched in that case,
        as it is unknown whether the stored values are still accurate. It is done
        once after all modifications were loaded, or after Home Assistant started.
        """
        if self._stale_original_data_forgotten:
            return
        self._stale_original_data_forgotten = True
        self._async_remove_stale_link_identifiers()
        for kind, desired_data in (
            (KIND_ENTITIES, self.get_desired_entity_data),
            (KIND_DEVICES, self.get_desired_device_data),
        ):
            for target_id in self._store.target_ids(kind):
                desired = desired_data(target_id)
                for key in self._store.get(kind, target_id):
                    if key not in desired:
                        _LOGGER.debug(
                            "Forgetting stale original value of %s of %s %s",
                            key,
                            kind,
                            target_id,
                        )
                        self._store.async_remove(kind, target_id, key)

    @callback
    def _async_remove_stale_link_identifiers(self) -> None:
        """Remove link identifiers no loaded modification wants a device to have.

        They are left over if a modification could not be unloaded properly, e.g.
        because it failed to set up and was removed, or because an older version of
        Device Tools was installed in the meantime.
        """
        device_registry = dr.async_get(self._hass)
        for device in list(device_registry.devices):
            desired = {
                tuple(identifier)
                for identifier in self.get_desired_device_data(device.id).get(
                    CONF_IDENTIFIERS, []
                )
            }
            stale = {
                identifier
                for identifier in device.identifiers
                if is_link_identifier(identifier) and identifier not in desired
            }
            if not stale:
                continue
            _LOGGER.info(
                "Removing stale link identifiers %s from device %s", stale, device.id
            )
            device_registry.async_update_device(
                device.id, new_identifiers=device.identifiers - stale
            )

    @callback
    def async_on_entry_loaded(self, config_entry: ConfigEntry[Any]) -> None:
        """Start applying a modification."""
        self._async_discover_merge_entities(config_entry)
        # Also stores the entity registry ids of discovered entities
        self.async_update_references(config_entry)
        self._config_entries[config_entry.entry_id] = config_entry
        self._targets[config_entry.entry_id] = self.get_targets(config_entry)
        self._async_reconcile_targets(
            *self._targets[config_entry.entry_id], release=False
        )
        self._async_update_issue(config_entry)
        if all(
            entry.entry_id in self._config_entries
            for entry in self._hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
        ):
            self._async_forget_stale_original_data()

    @callback
    def async_on_entry_updated(self, config_entry: ConfigEntry[Any]) -> None:
        """Re-apply a modification after its data or options changed."""
        if config_entry.entry_id not in self._config_entries:
            return
        self._async_discover_merge_entities(config_entry)
        old_entity_ids, old_device_ids = self._targets[config_entry.entry_id]
        entity_ids, device_ids = self._targets[config_entry.entry_id] = (
            self.get_targets(config_entry)
        )
        self._async_reconcile_targets(
            old_entity_ids | entity_ids, old_device_ids | device_ids, release=True
        )
        self._async_update_issue(config_entry)

    @callback
    def async_on_entry_unloaded(self, config_entry: ConfigEntry[Any]) -> None:
        """Stop applying a modification and restore the original values."""
        if config_entry.entry_id not in self._config_entries:
            return
        del self._config_entries[config_entry.entry_id]
        entity_ids, device_ids = self._targets.pop(config_entry.entry_id)
        self._async_reconcile_targets(entity_ids, device_ids, release=True)

    @callback
    def async_on_entry_removed(self, config_entry: ConfigEntry[Any]) -> None:
        """Clean up after a modification was removed."""
        ir.async_delete_issue(
            self._hass, DOMAIN, f"{ISSUE_MISSING_REFERENCES}_{config_entry.entry_id}"
        )
        self._async_remove_stale_link_identifiers()
        if not modification_is_custom_entry(config_entry):
            return
        self._async_remove_device_references(modification_entry_id(config_entry))

    @callback
    def _async_remove_device_references(self, device_id: str) -> None:
        """Remove references to a device that was removed with its modification."""
        for config_entry in self._config_entries.values():
            data = dict(config_entry.data)
            options = modification_data(config_entry)
            match modification_type(config_entry):
                case ModificationType.ENTITY:
                    if options.get(CONF_DEVICE_ID) != device_id:
                        continue
                    del options[CONF_DEVICE_ID]
                case ModificationType.DEVICE:
                    linked = options.get(CONF_LINKED_DEVICE_IDS, [])
                    if options.get(CONF_VIA_DEVICE_ID) != device_id and (
                        device_id not in linked
                    ):
                        continue
                    if options.get(CONF_VIA_DEVICE_ID) == device_id:
                        del options[CONF_VIA_DEVICE_ID]
                    if device_id in linked:
                        options[CONF_LINKED_DEVICE_IDS] = [
                            linked_id for linked_id in linked if linked_id != device_id
                        ]
                case ModificationType.MERGE:
                    sources = dict(data.get(CONF_MODIFICATION_ORIGINAL_DATA, {}))
                    if sources.pop(device_id, None) is None:
                        continue
                    data[CONF_MODIFICATION_ORIGINAL_DATA] = sources
            _LOGGER.info(
                "Removing reference to removed device %s from modification %s",
                device_id,
                config_entry.title,
            )
            self._hass.config_entries.async_update_entry(
                config_entry,
                data=data,
                options={**config_entry.options, CONF_MODIFICATION_DATA: options},
            )

    @callback
    def async_update_references(
        self, config_entry: ConfigEntry[Any], **fields: Any
    ) -> bool:
        """Resolve the references of a modification and save them with other fields.

        Returns whether the config entry was changed.
        """
        if (resolved := async_resolve_references(self._hass, config_entry)) is not None:
            for old_entity_id, entity_id in resolved.renamed_entities.items():
                self._async_move_entity(old_entity_id, entity_id)
            fields = {**resolved.fields, **fields}
        if not fields:
            return False
        return self._hass.config_entries.async_update_entry(config_entry, **fields)

    @callback
    def _async_move_entity(self, old_entity_id: str, entity_id: str) -> None:
        """Move the handler and original values of an entity to its new entity id."""
        handler = self._entity_handlers.pop(old_entity_id, None)
        if handler is None or entity_id in self._entity_handlers:
            self._store.async_rename(KIND_ENTITIES, old_entity_id, entity_id)
            return
        handler.async_rename(entity_id)
        self._entity_handlers[entity_id] = handler

    def get_config_entries(self) -> list[ConfigEntry[Any]]:
        """Return all loaded modifications."""
        return list(self._config_entries.values())

    def get_desired_entity_data(self, entity_id: str) -> dict[str, Any]:
        """Return the attribute values all modifications want an entity to have."""
        desired_data: dict[str, Any] = {}
        for config_entry in self._sorted_config_entries():
            match modification_type(config_entry):
                case ModificationType.DEVICE:
                    if entity_id in assigned_entities(config_entry):
                        desired_data[CONF_DEVICE_ID] = modification_entry_id(
                            config_entry
                        )
                case ModificationType.MERGE:
                    if any(
                        entity_id in entity_ids
                        for entity_ids in merge_sources(config_entry).values()
                    ):
                        desired_data[CONF_DEVICE_ID] = modification_entry_id(
                            config_entry
                        )
                case ModificationType.ENTITY:
                    if modification_entry_id(config_entry) == entity_id:
                        desired_data.update(
                            _filter_data(
                                ModificationType.ENTITY, modification_data(config_entry)
                            )
                        )

        if (device_id := desired_data.get(CONF_DEVICE_ID)) is not None and (
            async_get_device(self._hass, device_id) is None
        ):
            del desired_data[CONF_DEVICE_ID]
        return desired_data

    def get_desired_device_data(self, device_id: str) -> dict[str, Any]:
        """Return the attribute values all modifications want a device to have."""
        desired_data: dict[str, Any] = {}
        identifiers: list[list[str]] = []
        connections: list[list[str]] = []
        for config_entry in self._sorted_config_entries():
            if modification_type(config_entry) != ModificationType.DEVICE:
                continue
            linked = self._get_linked_devices(config_entry)
            if modification_entry_id(config_entry) == device_id:
                desired_data.update(
                    _filter_data(
                        ModificationType.DEVICE, modification_data(config_entry)
                    )
                )
                connections.extend(added_connections(config_entry))
                identifiers.extend(
                    [DOMAIN, link_identifier(config_entry, linked_id)]
                    for linked_id in linked
                )
            elif device_id in linked:
                identifiers.append([DOMAIN, link_identifier(config_entry, device_id)])
        if identifiers:
            desired_data[CONF_IDENTIFIERS] = sorted(identifiers)
        if connections:
            desired_data[CONF_CONNECTIONS] = sorted(connections)

        if (via_device_id := desired_data.get(CONF_VIA_DEVICE_ID)) is not None and (
            via_device_id == device_id
            or async_get_device(self._hass, via_device_id) is None
        ):
            del desired_data[CONF_VIA_DEVICE_ID]
        return desired_data

    def _get_linked_devices(self, config_entry: ConfigEntry[Any]) -> set[str]:
        """Return the existing devices linked to the device of a device modification."""
        return {
            device_id
            for device_id in linked_device_ids(config_entry)
            if device_id != modification_entry_id(config_entry)
            and isinstance(async_get_device(self._hass, device_id), dr.DeviceEntry)
        }

    def get_original_entity_data(self, entity_id: str) -> dict[str, Any]:
        """Return the attribute values an entity would have without modifications."""
        return {
            **(get_entity_data(self._hass, entity_id) or {}),
            **self._store.get(KIND_ENTITIES, entity_id),
        }

    def get_original_device_data(self, device_id: str) -> dict[str, Any]:
        """Return the attribute values a device would have without modifications."""
        return {
            **(get_device_data(self._hass, device_id) or {}),
            **self._store.get(KIND_DEVICES, device_id),
        }

    def _sorted_config_entries(self) -> list[ConfigEntry[Any]]:
        """Return all loaded modifications in ascending order of precedence."""
        return sorted(
            self._config_entries.values(),
            key=lambda config_entry: MODIFICATION_PRECEDENCE[
                modification_type(config_entry)
            ],
        )

    def get_targets(self, config_entry: ConfigEntry[Any]) -> tuple[set[str], set[str]]:
        """Return the entity ids and device ids a modification targets."""
        match modification_type(config_entry):
            case ModificationType.ENTITY:
                return {modification_entry_id(config_entry)}, set()
            case ModificationType.DEVICE:
                return set(assigned_entities(config_entry)), {
                    modification_entry_id(config_entry),
                    *linked_device_ids(config_entry),
                }
            case ModificationType.MERGE:
                return {
                    entity_id
                    for entity_ids in merge_sources(config_entry).values()
                    for entity_id in entity_ids
                }, set()

    @callback
    def _async_reconcile_targets(
        self, entity_ids: Iterable[str], device_ids: Iterable[str], *, release: bool
    ) -> None:
        """Reconcile entities and devices with their desired state."""
        for device_id in device_ids:
            self._async_reconcile(
                self._device_handlers,
                DeviceHandler,
                device_id,
                self.get_desired_device_data(device_id),
                release=release,
            )
        for entity_id in entity_ids:
            self._async_reconcile(
                self._entity_handlers,
                EntityHandler,
                entity_id,
                self.get_desired_entity_data(entity_id),
                release=release,
            )

    @callback
    def _async_reconcile[HandlerT: EntryHandler](
        self,
        handlers: dict[str, HandlerT],
        handler_type: type[HandlerT],
        target_id: str,
        desired_data: dict[str, Any],
        *,
        release: bool,
    ) -> None:
        """Reconcile a single entity or device with its desired state."""
        if (handler := handlers.get(target_id)) is None:
            handler = handlers[target_id] = handler_type(
                self._hass, target_id, self._store
            )
        handler.async_reconcile(desired_data, release=release)
        if not desired_data and not handler.original_data:
            del handlers[target_id]

    @callback
    def _async_on_entity_registry_updated(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        """Handle an entity registry update."""
        entity_id = event.data["entity_id"]
        match event.data:
            case {"action": "update", "old_entity_id": old_entity_id} if (
                old_entity_id != entity_id
            ):
                self._async_on_entity_renamed(old_entity_id, entity_id)
            case {"action": "update", "changes": changes}:
                if CONF_DEVICE_ID in changes:
                    self._async_discover_merge_entity(entity_id)
                if (handler := self._entity_handlers.get(entity_id)) is not None:
                    handler.async_on_registry_updated(
                        self.get_desired_entity_data(entity_id), changes
                    )
            case {"action": "create"}:
                self._async_discover_merge_entity(entity_id)
                self._async_on_reference_changed(entity_id=entity_id)
                self._async_update_entity_references()
            case {"action": "remove"}:
                self._async_on_entity_removed(entity_id)
                self._async_update_entity_references()

    @callback
    def _async_on_device_registry_updated(
        self, event: Event[dr.EventDeviceRegistryUpdatedData]
    ) -> None:
        """Handle a device registry update."""
        device_id = event.data["device_id"]
        match event.data:
            case {"action": "update", "changes": changes}:
                if (handler := self._device_handlers.get(device_id)) is not None:
                    handler.async_on_registry_updated(
                        self.get_desired_device_data(device_id), changes
                    )
            case {"action": "create"}:
                self._async_on_reference_changed(device_id=device_id)
            case {"action": "remove"}:
                self._async_on_device_removed(device_id)

    @callback
    def _async_on_entity_renamed(self, old_entity_id: str, entity_id: str) -> None:
        """Follow an entity id change in all modifications."""
        self._async_move_entity(old_entity_id, entity_id)

        for config_entry_id, (entity_ids, device_ids) in self._targets.items():
            if old_entity_id in entity_ids:
                self._targets[config_entry_id] = (
                    (entity_ids - {old_entity_id}) | {entity_id},
                    device_ids,
                )

        for config_entry in self._hass.config_entries.async_entries(DOMAIN):
            if (data := _rename_entity(config_entry, old_entity_id, entity_id)) is None:
                continue
            _LOGGER.info(
                "Entity %s was renamed to %s, updating modification %s",
                old_entity_id,
                entity_id,
                config_entry.title,
            )
            self._hass.config_entries.async_update_entry(config_entry, **data)

    @callback
    def _async_update_entity_references(self) -> None:
        """Resolve the entity references of all loaded modifications again.

        This keeps the stored entity registry ids in line with the entities which
        have the referenced entity ids, after an entity was created or removed.
        """
        for config_entry in list(self._config_entries.values()):
            self.async_update_references(config_entry)

    @callback
    def _async_on_entity_removed(self, entity_id: str) -> None:
        """Forget an entity that was removed from the registry."""
        self._entity_handlers.pop(entity_id, None)
        self._store.async_remove(KIND_ENTITIES, entity_id)

        for config_entry in self._config_entries.values():
            if modification_type(config_entry) != ModificationType.MERGE:
                continue
            sources = config_entry.data.get(CONF_MODIFICATION_ORIGINAL_DATA, {})
            if not any(
                entity_id in entity_ids
                for entity_ids in merge_sources(config_entry).values()
            ):
                continue
            self._hass.config_entries.async_update_entry(
                config_entry,
                data={
                    **config_entry.data,
                    CONF_MODIFICATION_ORIGINAL_DATA: {
                        device_id: {
                            **device_data,
                            CONF_ENTITIES: {
                                key: value
                                for key, value in device_data.get(
                                    CONF_ENTITIES, {}
                                ).items()
                                if key != entity_id
                            },
                        }
                        for device_id, device_data in sources.items()
                    },
                },
            )

        self._async_on_reference_changed(entity_id=entity_id)

    @callback
    def _async_on_device_removed(self, device_id: str) -> None:
        """Forget a device that was removed from the registry."""
        self._device_handlers.pop(device_id, None)
        self._store.async_remove(KIND_DEVICES, device_id)

        for config_entry in self._config_entries.values():
            if modification_type(config_entry) != ModificationType.MERGE:
                continue
            sources = dict(config_entry.data.get(CONF_MODIFICATION_ORIGINAL_DATA, {}))
            if sources.pop(device_id, None) is None:
                continue
            _LOGGER.info(
                "Device %s was removed, removing it from merge modification %s",
                device_id,
                config_entry.title,
            )
            self._hass.config_entries.async_update_entry(
                config_entry,
                data={**config_entry.data, CONF_MODIFICATION_ORIGINAL_DATA: sources},
            )

        self._async_on_reference_changed(device_id=device_id)

    @callback
    def _async_on_reference_changed(
        self, *, entity_id: str | None = None, device_id: str | None = None
    ) -> None:
        """Re-apply modifications referencing an entity or device that appeared or vanished."""
        for config_entry in self._config_entries.values():
            if not _references(config_entry, entity_id=entity_id, device_id=device_id):
                continue
            self._async_reconcile_targets(
                *self._targets[config_entry.entry_id], release=True
            )
            self._async_update_issue(config_entry)

    @callback
    def _async_discover_merge_entities(self, config_entry: ConfigEntry[Any]) -> None:
        """Add entities that were added to merged devices to a merge modification."""
        if modification_type(config_entry) != ModificationType.MERGE:
            return
        sources: dict[str, Any] = config_entry.data.get(
            CONF_MODIFICATION_ORIGINAL_DATA, {}
        )
        new_sources = {
            device_id: {
                **device_data,
                CONF_ENTITIES: {
                    **device_data.get(CONF_ENTITIES, {}),
                    **{
                        entity_id: {}
                        for entity_id in self._get_merge_candidates(
                            modification_entry_id(config_entry), device_id
                        )
                        if entity_id not in device_data.get(CONF_ENTITIES, {})
                    },
                },
            }
            for device_id, device_data in sources.items()
        }
        if new_sources == sources:
            return
        _LOGGER.debug(
            "Discovered new entities for merge modification %s", config_entry.title
        )
        self._hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, CONF_MODIFICATION_ORIGINAL_DATA: new_sources},
        )

    def _get_merge_candidates(self, target_id: str, device_id: str) -> list[str]:
        """Return the entities a merge takes from a merged device.

        These are the entities of the device, including ones moved away by
        modifications. Previous versions added the config entries of merged devices
        to the target device, so Home Assistant 2026.8 split the target device and
        moved the merged entities to one of the splits. Those are included as well.
        """
        entity_registry = er.async_get(self._hass)
        candidates = [
            entity.entity_id
            for entity in er.async_entries_for_device(
                entity_registry, device_id, include_disabled_entities=True
            )
        ] + [
            entity_id
            for entity_id in self._store.target_ids(KIND_ENTITIES)
            if self._store.get(KIND_ENTITIES, entity_id).get(CONF_DEVICE_ID)
            == device_id
        ]

        device_registry = dr.async_get(self._hass)
        target = async_get_device(self._hass, target_id)
        device = async_get_device(self._hass, device_id)
        if (
            not isinstance(target, dr.DeviceEntry)
            or not isinstance(device, dr.DeviceEntry)
            or target.composite_device_id is None
        ):
            return candidates
        for split in device_registry.async_get_devices_for_composite_device_id(
            target.composite_device_id
        ):
            if split.id == target_id or split.config_entry_id != device.config_entry_id:
                continue
            candidates.extend(
                entity.entity_id
                for entity in er.async_entries_for_device(
                    entity_registry, split.id, include_disabled_entities=True
                )
                if entity.config_entry_id == device.config_entry_id
            )
        return candidates

    @callback
    def _async_discover_merge_entity(self, entity_id: str) -> None:
        """Add an entity to a merge modification if it belongs to a merged device."""
        entity_registry = er.async_get(self._hass)
        if (
            entity := entity_registry.async_get(entity_id)
        ) is None or entity.device_id is None:
            return
        for config_entry in self._config_entries.values():
            if modification_type(config_entry) != ModificationType.MERGE:
                continue
            sources = merge_sources(config_entry)
            if (
                entity.device_id not in sources
                or entity_id in sources[entity.device_id]
            ):
                continue
            self._async_discover_merge_entities(config_entry)

    @callback
    def _async_update_issue(self, config_entry: ConfigEntry[Any]) -> None:
        """Create or delete the repair issue about missing references of a modification."""
        issue_id = f"{ISSUE_MISSING_REFERENCES}_{config_entry.entry_id}"
        if not (missing := self._get_missing_references(config_entry)):
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISSING_REFERENCES,
            translation_placeholders={
                "title": config_entry.title,
                "references": ", ".join(sorted(missing)),
            },
        )

    def _get_missing_references(self, config_entry: ConfigEntry[Any]) -> set[str]:
        """Return the entity ids and device ids a modification references but which do not exist."""
        entity_registry = er.async_get(self._hass)
        entity_ids, device_ids = _referenced_ids(config_entry)
        return {
            entity_id
            for entity_id in entity_ids
            if entity_registry.async_get(entity_id) is None
        } | {
            device_id
            for device_id in device_ids
            if async_get_device(self._hass, device_id) is None
        }


@dataclass(slots=True)
class ResolvedReferences:
    """Config entry fields of a modification with resolved references."""

    fields: dict[str, Any]
    renamed_entities: dict[str, str]


@callback
def async_resolve_references(
    hass: HomeAssistant, config_entry: ConfigEntry[Any]
) -> ResolvedReferences | None:
    """Return updated config entry fields with resolved references.

    Devices that were split by Home Assistant 2026.8 get new ids, so references to
    the old composite device id are replaced by the id of the matching split device.

    Entities are referenced by entity id, and their entity registry id is stored
    alongside. The entity id takes precedence, as users give a replacement entity
    the entity id of the entity it replaces. Only if no entity has the entity id,
    the entity having the stored registry id is referenced instead, as it got
    another entity id Device Tools did not notice, e.g. while it was not loaded.
    The registry id of a removed entity is kept, as it is restored with it. The
    entity selector may also return entity registry ids instead of entity ids,
    which the entity registry does not accept for updates, so they are replaced by
    the entity id. Returns None if nothing needs to be changed.
    """
    data = dict(config_entry.data)
    options = modification_data(config_entry)
    entity_registry = er.async_get(hass)
    stored_registry_ids = entity_registry_ids(config_entry)
    renamed_entities: dict[str, str] = {}

    def resolve(device_id: str, owner_config_entry_id: str | None = None) -> str:
        resolved = async_resolve_device_id(hass, device_id, owner_config_entry_id)
        if resolved is not None and resolved != device_id:
            _LOGGER.info(
                "Device %s referenced by modification %s was split by Home Assistant, "
                "using device %s instead",
                device_id,
                config_entry.title,
                resolved,
            )
            return resolved
        return device_id

    def resolve_entity(entity_id: str) -> str:
        entity = entity_registry.async_get(entity_id)
        if entity is None and (registry_id := stored_registry_ids.get(entity_id)):
            entity = entity_registry.async_get(registry_id)
        resolved = entity_id if entity is None else entity.entity_id
        if resolved != entity_id:
            _LOGGER.info(
                "Entity %s referenced by modification %s is now %s",
                entity_id,
                config_entry.title,
                resolved,
            )
            renamed_entities[entity_id] = resolved
        return resolved

    mod_type = modification_type(config_entry)
    if mod_type == ModificationType.ENTITY:
        data[CONF_MODIFICATION_ENTRY_ID] = resolve_entity(
            modification_entry_id(config_entry)
        )
    else:
        data[CONF_MODIFICATION_ENTRY_ID] = resolve(
            modification_entry_id(config_entry),
            config_entry.entry_id
            if modification_is_custom_entry(config_entry)
            else None,
        )
    if CONF_ASSIGNED_ENTITIES in options:
        options[CONF_ASSIGNED_ENTITIES] = list(
            dict.fromkeys(
                resolve_entity(entity_id)
                for entity_id in assigned_entities(config_entry)
            )
        )
    for key in (CONF_DEVICE_ID, CONF_VIA_DEVICE_ID):
        if (device_id := options.get(key)) is not None:
            options[key] = resolve(device_id)
    if CONF_LINKED_DEVICE_IDS in options:
        options[CONF_LINKED_DEVICE_IDS] = list(
            dict.fromkeys(
                resolve(device_id) for device_id in linked_device_ids(config_entry)
            )
        )
    if mod_type == ModificationType.MERGE:
        data[CONF_MODIFICATION_ORIGINAL_DATA] = _resolve_merge_sources(
            data[CONF_MODIFICATION_ORIGINAL_DATA],
            data[CONF_MODIFICATION_ENTRY_ID],
            resolve,
            resolve_entity,
        )

    registry_ids: dict[str, str] = {}
    for entity_id in _referenced_entity_ids(mod_type, data, options):
        if (entity := entity_registry.async_get(entity_id)) is not None:
            registry_ids[entity_id] = entity.id
        elif (registry_id := stored_registry_ids.get(entity_id)) is not None:
            # Keep it, as a removed entity keeps its registry id when it is restored
            registry_ids[entity_id] = registry_id
    data[CONF_ENTITY_REGISTRY_IDS] = registry_ids

    unique_id = f"{mod_type}_{data[CONF_MODIFICATION_ENTRY_ID]}"
    if unique_id != config_entry.unique_id and (
        other := hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    ):
        _LOGGER.warning(
            "Modification %s targets the same %s as modification %s",
            config_entry.title,
            mod_type,
            other.title,
        )
        unique_id = config_entry.unique_id

    if (
        data == dict(config_entry.data)
        and options == modification_data(config_entry)
        and unique_id == config_entry.unique_id
    ):
        return None
    return ResolvedReferences(
        fields={
            "data": data,
            "options": {**config_entry.options, CONF_MODIFICATION_DATA: options},
            "unique_id": unique_id,
        },
        renamed_entities=renamed_entities,
    )


def _referenced_entity_ids(
    mod_type: ModificationType, data: dict[str, Any], options: dict[str, Any]
) -> list[str]:
    """Return the entity ids referenced by config entry data and options."""
    match mod_type:
        case ModificationType.ENTITY:
            return [data[CONF_MODIFICATION_ENTRY_ID]]
        case ModificationType.DEVICE:
            return list(options.get(CONF_ASSIGNED_ENTITIES, []))
        case ModificationType.MERGE:
            return list(
                dict.fromkeys(
                    entity_id
                    for device_data in data[CONF_MODIFICATION_ORIGINAL_DATA].values()
                    for entity_id in device_data.get(CONF_ENTITIES, {})
                )
            )


def _resolve_merge_sources(
    sources: dict[str, Any],
    target_id: str,
    resolve: Callable[[str], str],
    resolve_entity: Callable[[str], str],
) -> dict[str, Any]:
    """Return merged devices with resolved device ids and entity ids."""
    resolved_sources: dict[str, Any] = {}
    for device_id, device_data in sources.items():
        if (resolved := resolve(device_id)) == target_id:
            continue
        resolved_sources.setdefault(resolved, {CONF_ENTITIES: {}})[
            CONF_ENTITIES
        ].update(
            {
                resolve_entity(entity_id): entity_data
                for entity_id, entity_data in device_data.get(CONF_ENTITIES, {}).items()
            }
        )
    return resolved_sources


def _filter_data(mod_type: ModificationType, data: dict[str, Any]) -> dict[str, Any]:
    """Return the modifiable attributes of modification data in their JSON form."""
    return {
        key: None
        if (key, value)
        in (
            (CONF_ENTITY_CATEGORY, ENTITY_CATEGORY_DEFAULT),
            (CONF_ENTRY_TYPE, ENTRY_TYPE_NONE),
        )
        else value
        for key, value in data.items()
        if key in MODIFIABLE_ATTRIBUTES[mod_type]
    }


def _referenced_ids(config_entry: ConfigEntry[Any]) -> tuple[set[str], set[str]]:
    """Return the entity ids and device ids a modification references."""
    options = modification_data(config_entry)
    device_ids = {
        device_id
        for key in (CONF_DEVICE_ID, CONF_VIA_DEVICE_ID)
        if (device_id := options.get(key)) is not None
    }
    match modification_type(config_entry):
        case ModificationType.ENTITY:
            return {modification_entry_id(config_entry)}, device_ids
        case ModificationType.DEVICE:
            return set(assigned_entities(config_entry)), device_ids | {
                modification_entry_id(config_entry),
                *linked_device_ids(config_entry),
            }
        case ModificationType.MERGE:
            return set(), device_ids | {modification_entry_id(config_entry)}


def _references(
    config_entry: ConfigEntry[Any],
    *,
    entity_id: str | None = None,
    device_id: str | None = None,
) -> bool:
    """Return whether a modification references an entity or device."""
    entity_ids, device_ids = _referenced_ids(config_entry)
    return entity_id in entity_ids or device_id in device_ids


def _rename_entity(
    config_entry: ConfigEntry[Any], old_entity_id: str, entity_id: str
) -> dict[str, Any] | None:
    """Return updated config entry fields after an entity id changed."""
    data = dict(config_entry.data)
    match modification_type(config_entry):
        case ModificationType.ENTITY if (
            modification_entry_id(config_entry) == old_entity_id
        ):
            data[CONF_MODIFICATION_ENTRY_ID] = entity_id
            fields: dict[str, Any] = {
                "unique_id": f"{ModificationType.ENTITY}_{entity_id}"
            }
        case ModificationType.DEVICE if old_entity_id in assigned_entities(
            config_entry
        ):
            options = modification_data(config_entry)
            options[CONF_ASSIGNED_ENTITIES] = [
                entity_id if assigned == old_entity_id else assigned
                for assigned in options[CONF_ASSIGNED_ENTITIES]
            ]
            fields = {
                "options": {**config_entry.options, CONF_MODIFICATION_DATA: options}
            }
        case ModificationType.MERGE if any(
            old_entity_id in entity_ids
            for entity_ids in merge_sources(config_entry).values()
        ):
            sources: dict[str, Any] = config_entry.data[CONF_MODIFICATION_ORIGINAL_DATA]
            data[CONF_MODIFICATION_ORIGINAL_DATA] = {
                device_id: {
                    **device_data,
                    CONF_ENTITIES: {
                        entity_id if key == old_entity_id else key: value
                        for key, value in device_data.get(CONF_ENTITIES, {}).items()
                    },
                }
                for device_id, device_data in sources.items()
            }
            fields = {}
        case _:
            return None

    registry_ids = entity_registry_ids(config_entry)
    if (registry_id := registry_ids.pop(old_entity_id, None)) is not None:
        registry_ids[entity_id] = registry_id
        data[CONF_ENTITY_REGISTRY_IDS] = registry_ids
    return {"data": data, **fields}
