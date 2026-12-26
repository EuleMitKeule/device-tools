"""Tests for referencing entities by entity id and entity registry id."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.entity import EntityCategory
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.device_tools.const import (
    CONF_ASSIGNED_ENTITIES,
    CONF_DEVICE_ID,
    CONF_ENTITY_CATEGORY,
    CONF_ENTITY_REGISTRY_IDS,
    CONF_MODIFICATION_DATA,
    CONF_MODIFICATION_ENTRY_ID,
    CONF_MODIFICATION_ORIGINAL_DATA,
    DOMAIN,
    ModificationType,
)
from custom_components.device_tools.data import DATA_KEY
from custom_components.device_tools.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.device_tools.engine import ModificationEngine
from custom_components.device_tools.original_data_store import (
    KIND_ENTITIES,
    STORAGE_KEY,
    OriginalDataStore,
)
from custom_components.device_tools.utils import async_resolve_entity_id

from .conftest import (
    create_device,
    create_entity,
    modification_entry,
    setup_entry,
    update_options,
)


def _missing_issue(hass: HomeAssistant, config_entry: MockConfigEntry) -> Any:
    """Return the repair issue about missing references of a modification."""
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"missing_references_{config_entry.entry_id}"
    )


def _original_entity_data(
    hass_storage: dict[str, Any], entities: dict[str, dict[str, Any]]
) -> None:
    """Persist original values of entities, as a previous run would have."""
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {"entities": entities, "devices": {}},
    }


def _merge_entities(config_entry: MockConfigEntry, device_id: str) -> list[str]:
    """Return the entity ids a merge modification takes from a merged device."""
    return list(
        config_entry.data[CONF_MODIFICATION_ORIGINAL_DATA][device_id]["entities"]
    )


# Entity registry ids stored instead of entity ids, see issue 105


async def test_entity_registry_id_of_entity_modification(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    entity = create_entity(hass, source_entry, "1")
    config_entry = modification_entry(
        ModificationType.ENTITY, entity.id, {CONF_ENTITY_CATEGORY: "diagnostic"}
    )
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == entity.entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {entity.entity_id: entity.id}
    assert config_entry.unique_id == f"entity_{entity.entity_id}"
    entity_registry = er.async_get(hass)
    assert (
        entity_registry.async_get(entity.entity_id).entity_category
        is EntityCategory.DIAGNOSTIC
    )
    assert _missing_issue(hass, config_entry) is None

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get(entity.entity_id).entity_category is None


async def test_entity_registry_ids_of_assigned_entities(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    other_device = create_device(hass, source_entry, "b")
    by_registry_id = create_entity(hass, source_entry, "1", device)
    by_entity_id = create_entity(hass, source_entry, "2", device)
    config_entry = modification_entry(
        ModificationType.DEVICE,
        other_device.id,
        {
            CONF_ASSIGNED_ENTITIES: [
                by_registry_id.id,
                by_entity_id.entity_id,
                # The same entity twice is assigned once
                by_registry_id.entity_id,
            ]
        },
    )
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.options[CONF_MODIFICATION_DATA] == {
        CONF_ASSIGNED_ENTITIES: [by_registry_id.entity_id, by_entity_id.entity_id]
    }
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {
        by_registry_id.entity_id: by_registry_id.id,
        by_entity_id.entity_id: by_entity_id.id,
    }
    entity_registry = er.async_get(hass)
    for entity in (by_registry_id, by_entity_id):
        assert entity_registry.async_get(entity.entity_id).device_id == other_device.id

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    for entity in (by_registry_id, by_entity_id):
        assert entity_registry.async_get(entity.entity_id).device_id == device.id


async def test_entity_registry_id_of_merged_entity(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    target = create_device(hass, source_entry, "target")
    source = create_device(hass, source_entry, "source")
    entity = create_entity(hass, source_entry, "1", source)
    config_entry = modification_entry(
        ModificationType.MERGE,
        target.id,
        original_data={source.id: {"entities": {entity.id: {}}}},
    )
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert _merge_entities(config_entry, source.id) == [entity.entity_id]
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {entity.entity_id: entity.id}
    assert er.async_get(hass).async_get(entity.entity_id).device_id == target.id


async def test_unknown_entity_registry_id(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    unknown = "4d498da96b4c5a89d391a30f16b0d34f"
    config_entry = modification_entry(
        ModificationType.ENTITY, unknown, {CONF_ENTITY_CATEGORY: "diagnostic"}
    )
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == unknown
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {}
    assert _missing_issue(hass, config_entry) is not None


async def test_original_values_stored_by_entity_registry_id(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    source_entry: MockConfigEntry,
) -> None:
    """Original values stored while the entity registry id failed are kept."""
    device = create_device(hass, source_entry, "a")
    other_device = create_device(hass, source_entry, "b")
    entity = create_entity(hass, source_entry, "1", other_device)
    _original_entity_data(hass_storage, {entity.id: {CONF_DEVICE_ID: device.id}})
    config_entry = modification_entry(
        ModificationType.ENTITY, entity.id, {CONF_DEVICE_ID: other_device.id}
    )
    await setup_entry(hass, config_entry)

    store = hass.data[DATA_KEY].store
    assert store.get(KIND_ENTITIES, entity.id) == {}
    assert store.get(KIND_ENTITIES, entity.entity_id) == {CONF_DEVICE_ID: device.id}

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(entity.entity_id).device_id == device.id


async def test_same_entity_by_both_ids(
    hass: HomeAssistant,
    source_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A modification resolving to an entity another modification targets keeps its unique id."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    by_entity_id = modification_entry(
        ModificationType.ENTITY, entity.entity_id, {CONF_DEVICE_ID: device.id}
    )
    by_registry_id = modification_entry(
        ModificationType.ENTITY,
        entity.id,
        {CONF_ENTITY_CATEGORY: "config"},
        name="Other",
    )
    await setup_entry(hass, by_entity_id)
    await setup_entry(hass, by_registry_id)

    assert by_registry_id.state is ConfigEntryState.LOADED
    assert by_registry_id.data[CONF_MODIFICATION_ENTRY_ID] == entity.entity_id
    assert by_registry_id.unique_id == f"entity_{entity.id}"
    assert by_entity_id.unique_id == f"entity_{entity.entity_id}"
    assert "targets the same entity as modification Entity: Test" in caplog.text
    modified = er.async_get(hass).async_get(entity.entity_id)
    assert modified.device_id == device.id
    assert modified.entity_category is EntityCategory.CONFIG


# Storing entity registry ids


async def test_entity_registry_ids_are_stored(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    target = create_device(hass, source_entry, "target")
    source = create_device(hass, source_entry, "source")
    entity = create_entity(hass, source_entry, "1")
    assigned = create_entity(hass, source_entry, "2")
    merged = create_entity(hass, source_entry, "3", source)
    entity_modification = modification_entry(
        ModificationType.ENTITY, entity.entity_id, {CONF_DEVICE_ID: device.id}
    )
    device_modification = modification_entry(
        ModificationType.DEVICE,
        device.id,
        {CONF_ASSIGNED_ENTITIES: [assigned.entity_id]},
    )
    merge_modification = modification_entry(
        ModificationType.MERGE,
        target.id,
        original_data={source.id: {"entities": {}}},
    )
    for config_entry in (entity_modification, device_modification, merge_modification):
        await setup_entry(hass, config_entry)

    assert entity_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        entity.entity_id: entity.id
    }
    assert device_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        assigned.entity_id: assigned.id
    }
    assert merge_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        merged.entity_id: merged.id
    }

    diagnostics = await async_get_config_entry_diagnostics(hass, device_modification)
    assert diagnostics["data"][CONF_ENTITY_REGISTRY_IDS] == {
        assigned.entity_id: assigned.id
    }


async def test_entity_registry_ids_follow_options(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    first = create_entity(hass, source_entry, "1")
    second = create_entity(hass, source_entry, "2")
    config_entry = modification_entry(
        ModificationType.DEVICE, device.id, {CONF_ASSIGNED_ENTITIES: [first.entity_id]}
    )
    await setup_entry(hass, config_entry)

    await update_options(hass, config_entry, {CONF_ASSIGNED_ENTITIES: [second.id]})
    assert config_entry.options[CONF_MODIFICATION_DATA] == {
        CONF_ASSIGNED_ENTITIES: [second.entity_id]
    }
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {second.entity_id: second.id}
    entity_registry = er.async_get(hass)
    assert entity_registry.async_get(first.entity_id).device_id is None
    assert entity_registry.async_get(second.entity_id).device_id == device.id

    await update_options(hass, config_entry, {})
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {}
    assert entity_registry.async_get(second.entity_id).device_id is None


async def test_options_update_is_applied_once(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """Resolving references in the update listener does not apply changes twice or loop."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    config_entry = modification_entry(ModificationType.DEVICE, device.id)
    await setup_entry(hass, config_entry)

    with patch.object(
        ModificationEngine,
        "async_on_entry_updated",
        autospec=True,
        side_effect=ModificationEngine.async_on_entry_updated,
    ) as on_entry_updated:
        await update_options(hass, config_entry, {CONF_ASSIGNED_ENTITIES: [entity.id]})
    assert on_entry_updated.call_count == 1
    assert er.async_get(hass).async_get(entity.entity_id).device_id == device.id


async def test_resolving_is_idempotent(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    config_entry = modification_entry(
        ModificationType.DEVICE, device.id, {CONF_ASSIGNED_ENTITIES: [entity.id]}
    )
    await setup_entry(hass, config_entry)
    data, options = dict(config_entry.data), dict(config_entry.options)

    assert not hass.data[DATA_KEY].engine.async_update_references(config_entry)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert dict(config_entry.data) == data
    assert dict(config_entry.options) == options


# Entity id changes Device Tools noticed


async def test_rename_updates_entity_registry_ids(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    target = create_device(hass, source_entry, "target")
    source = create_device(hass, source_entry, "source")
    entity = create_entity(hass, source_entry, "1")
    assigned = create_entity(hass, source_entry, "2")
    merged = create_entity(hass, source_entry, "3", source)
    entity_modification = modification_entry(
        ModificationType.ENTITY, entity.entity_id, {CONF_DEVICE_ID: device.id}
    )
    device_modification = modification_entry(
        ModificationType.DEVICE,
        device.id,
        {CONF_ASSIGNED_ENTITIES: [assigned.entity_id]},
    )
    merge_modification = modification_entry(
        ModificationType.MERGE,
        target.id,
        original_data={source.id: {"entities": {}}},
    )
    for config_entry in (entity_modification, device_modification, merge_modification):
        await setup_entry(hass, config_entry)

    entity_registry = er.async_get(hass)
    for old_entity_id, new_entity_id in (
        (entity.entity_id, "sensor.renamed_entity"),
        (assigned.entity_id, "sensor.renamed_assigned"),
        (merged.entity_id, "sensor.renamed_merged"),
    ):
        entity_registry.async_update_entity(old_entity_id, new_entity_id=new_entity_id)
    await hass.async_block_till_done()

    assert entity_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        "sensor.renamed_entity": entity.id
    }
    assert device_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        "sensor.renamed_assigned": assigned.id
    }
    assert merge_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        "sensor.renamed_merged": merged.id
    }
    assert entity_registry.async_get("sensor.renamed_entity").device_id == device.id
    assert entity_registry.async_get("sensor.renamed_assigned").device_id == device.id
    assert entity_registry.async_get("sensor.renamed_merged").device_id == target.id


async def test_rename_of_entity_of_unloaded_modification(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    assert await async_setup_component(hass, DOMAIN, {})
    config_entry = modification_entry(
        ModificationType.ENTITY,
        entity.entity_id,
        {CONF_DEVICE_ID: device.id},
        entity_registry_ids={entity.entity_id: entity.id},
    )
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_set_disabled_by(
        config_entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()

    er.async_get(hass).async_update_entity(
        entity.entity_id, new_entity_id="sensor.renamed"
    )
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == "sensor.renamed"
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {"sensor.renamed": entity.id}
    assert config_entry.unique_id == "entity_sensor.renamed"


async def test_rename_onto_missing_assigned_entity(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """An entity renamed to an entity id that was already assigned is assigned once."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    config_entry = modification_entry(
        ModificationType.DEVICE,
        device.id,
        {CONF_ASSIGNED_ENTITIES: ["sensor.missing", entity.entity_id]},
    )
    await setup_entry(hass, config_entry)

    er.async_get(hass).async_update_entity(
        entity.entity_id, new_entity_id="sensor.missing"
    )
    await hass.async_block_till_done()

    assert config_entry.options[CONF_MODIFICATION_DATA] == {
        CONF_ASSIGNED_ENTITIES: ["sensor.missing"]
    }
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {"sensor.missing": entity.id}
    assert er.async_get(hass).async_get("sensor.missing").device_id == device.id


# Entity id changes Device Tools did not notice


async def test_unnoticed_rename_of_entity_of_entity_modification(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    source_entry: MockConfigEntry,
) -> None:
    device = create_device(hass, source_entry, "a")
    other_device = create_device(hass, source_entry, "b")
    # The entity still has the modified values of a previous run
    entity = create_entity(hass, source_entry, "1", other_device)
    old_entity_id = entity.entity_id
    er.async_get(hass).async_update_entity(
        old_entity_id, new_entity_id="sensor.renamed"
    )
    _original_entity_data(hass_storage, {old_entity_id: {CONF_DEVICE_ID: device.id}})
    config_entry = modification_entry(
        ModificationType.ENTITY,
        old_entity_id,
        {CONF_DEVICE_ID: other_device.id},
        entity_registry_ids={old_entity_id: entity.id},
    )
    await setup_entry(hass, config_entry)

    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == "sensor.renamed"
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {"sensor.renamed": entity.id}
    assert config_entry.unique_id == "entity_sensor.renamed"
    assert _missing_issue(hass, config_entry) is None
    store = hass.data[DATA_KEY].store
    assert store.get(KIND_ENTITIES, old_entity_id) == {}
    assert store.get(KIND_ENTITIES, "sensor.renamed") == {CONF_DEVICE_ID: device.id}

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get("sensor.renamed").device_id == device.id


async def test_unnoticed_rename_of_assigned_entity(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    source_entry: MockConfigEntry,
) -> None:
    device = create_device(hass, source_entry, "a")
    original_device = create_device(hass, source_entry, "original")
    entity = create_entity(hass, source_entry, "1", device)
    untouched = create_entity(hass, source_entry, "2", device)
    old_entity_id = entity.entity_id
    er.async_get(hass).async_update_entity(
        old_entity_id, new_entity_id="sensor.renamed"
    )
    _original_entity_data(
        hass_storage,
        {
            old_entity_id: {CONF_DEVICE_ID: original_device.id},
            untouched.entity_id: {CONF_DEVICE_ID: original_device.id},
        },
    )
    config_entry = modification_entry(
        ModificationType.DEVICE,
        device.id,
        {CONF_ASSIGNED_ENTITIES: [old_entity_id, untouched.entity_id]},
        entity_registry_ids={
            old_entity_id: entity.id,
            untouched.entity_id: untouched.id,
        },
    )
    await setup_entry(hass, config_entry)

    assert config_entry.options[CONF_MODIFICATION_DATA] == {
        CONF_ASSIGNED_ENTITIES: ["sensor.renamed", untouched.entity_id]
    }
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {
        "sensor.renamed": entity.id,
        untouched.entity_id: untouched.id,
    }

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    entity_registry = er.async_get(hass)
    assert entity_registry.async_get("sensor.renamed").device_id == original_device.id
    assert (
        entity_registry.async_get(untouched.entity_id).device_id == original_device.id
    )


async def test_unnoticed_rename_of_merged_entity(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    source_entry: MockConfigEntry,
) -> None:
    target = create_device(hass, source_entry, "target")
    source = create_device(hass, source_entry, "source")
    entity = create_entity(hass, source_entry, "1", target)
    old_entity_id = entity.entity_id
    er.async_get(hass).async_update_entity(
        old_entity_id, new_entity_id="sensor.renamed"
    )
    _original_entity_data(hass_storage, {old_entity_id: {CONF_DEVICE_ID: source.id}})
    config_entry = modification_entry(
        ModificationType.MERGE,
        target.id,
        original_data={source.id: {"entities": {old_entity_id: {}}}},
        entity_registry_ids={old_entity_id: entity.id},
    )
    await setup_entry(hass, config_entry)

    assert _merge_entities(config_entry, source.id) == ["sensor.renamed"]
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {"sensor.renamed": entity.id}

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get("sensor.renamed").device_id == source.id


async def test_unnoticed_rename_without_entity_registry_id(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """Without a stored entity registry id a renamed entity cannot be found."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    old_entity_id = entity.entity_id
    er.async_get(hass).async_update_entity(
        old_entity_id, new_entity_id="sensor.renamed"
    )
    config_entry = modification_entry(
        ModificationType.ENTITY, old_entity_id, {CONF_DEVICE_ID: device.id}
    )
    await setup_entry(hass, config_entry)

    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == old_entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {}
    assert _missing_issue(hass, config_entry) is not None
    assert er.async_get(hass).async_get("sensor.renamed").device_id is None


async def test_unnoticed_rename_of_entity_of_two_modifications(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    source_entry: MockConfigEntry,
) -> None:
    device = create_device(hass, source_entry, "a")
    other_device = create_device(hass, source_entry, "b")
    entity = create_entity(
        hass, source_entry, "1", other_device, entity_category=EntityCategory.CONFIG
    )
    old_entity_id = entity.entity_id
    er.async_get(hass).async_update_entity(
        old_entity_id, new_entity_id="sensor.renamed"
    )
    _original_entity_data(
        hass_storage,
        {old_entity_id: {CONF_DEVICE_ID: device.id, CONF_ENTITY_CATEGORY: None}},
    )
    entity_modification = modification_entry(
        ModificationType.ENTITY,
        old_entity_id,
        {CONF_ENTITY_CATEGORY: "config"},
        entity_registry_ids={old_entity_id: entity.id},
    )
    device_modification = modification_entry(
        ModificationType.DEVICE,
        other_device.id,
        {CONF_ASSIGNED_ENTITIES: [old_entity_id]},
        entity_registry_ids={old_entity_id: entity.id},
    )
    # Both are added before either is set up, as when Home Assistant starts
    for config_entry in (entity_modification, device_modification):
        config_entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entity_modification.state is ConfigEntryState.LOADED
    assert device_modification.state is ConfigEntryState.LOADED

    assert entity_modification.data[CONF_MODIFICATION_ENTRY_ID] == "sensor.renamed"
    assert device_modification.options[CONF_MODIFICATION_DATA] == {
        CONF_ASSIGNED_ENTITIES: ["sensor.renamed"]
    }
    assert hass.data[DATA_KEY].store.get(KIND_ENTITIES, "sensor.renamed") == {
        CONF_DEVICE_ID: device.id,
        CONF_ENTITY_CATEGORY: None,
    }

    for config_entry in (entity_modification, device_modification):
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    restored = er.async_get(hass).async_get("sensor.renamed")
    assert restored.device_id == device.id
    assert restored.entity_category is None


# Replaced, removed and restored entities


async def test_replacement_entity_takes_precedence(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """An entity given the entity id of a replaced entity is modified instead."""
    device = create_device(hass, source_entry, "a")
    replacement = create_entity(hass, source_entry, "new")
    config_entry = modification_entry(
        ModificationType.ENTITY,
        replacement.entity_id,
        {CONF_DEVICE_ID: device.id},
        entity_registry_ids={replacement.entity_id: "0123456789abcdef0123456789abcdef"},
    )
    await setup_entry(hass, config_entry)

    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == replacement.entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {
        replacement.entity_id: replacement.id
    }
    assert er.async_get(hass).async_get(replacement.entity_id).device_id == device.id


async def test_entity_id_takes_precedence_over_entity_registry_id(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """The entity having the entity id is modified, even if another one has the stored registry id."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    old_entity_id = entity.entity_id
    entity_registry = er.async_get(hass)
    entity_registry.async_update_entity(old_entity_id, new_entity_id="sensor.renamed")
    replacement = create_entity(
        hass, source_entry, "new", suggested_object_id=old_entity_id.split(".")[1]
    )
    assert replacement.entity_id == old_entity_id
    config_entry = modification_entry(
        ModificationType.ENTITY,
        old_entity_id,
        {CONF_DEVICE_ID: device.id},
        entity_registry_ids={old_entity_id: entity.id},
    )
    await setup_entry(hass, config_entry)

    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == old_entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {
        old_entity_id: replacement.id
    }
    assert entity_registry.async_get(old_entity_id).device_id == device.id
    assert entity_registry.async_get("sensor.renamed").device_id is None


async def test_removed_entity_keeps_entity_registry_id(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    assigned = create_entity(hass, source_entry, "2")
    entity_modification = modification_entry(
        ModificationType.ENTITY, entity.entity_id, {CONF_DEVICE_ID: device.id}
    )
    device_modification = modification_entry(
        ModificationType.DEVICE,
        device.id,
        {CONF_ASSIGNED_ENTITIES: [assigned.entity_id]},
    )
    await setup_entry(hass, entity_modification)
    await setup_entry(hass, device_modification)

    entity_registry = er.async_get(hass)
    entity_registry.async_remove(entity.entity_id)
    entity_registry.async_remove(assigned.entity_id)
    await hass.async_block_till_done()

    assert entity_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        entity.entity_id: entity.id
    }
    assert device_modification.data[CONF_ENTITY_REGISTRY_IDS] == {
        assigned.entity_id: assigned.id
    }
    assert _missing_issue(hass, entity_modification) is not None
    assert _missing_issue(hass, device_modification) is not None

    # Restoring them gives them their entity id and entity registry id back
    restored = create_entity(hass, source_entry, "1")
    restored_assigned = create_entity(hass, source_entry, "2")
    await hass.async_block_till_done()
    assert (restored.entity_id, restored.id) == (entity.entity_id, entity.id)
    assert (restored_assigned.entity_id, restored_assigned.id) == (
        assigned.entity_id,
        assigned.id,
    )
    assert entity_registry.async_get(entity.entity_id).device_id == device.id
    assert entity_registry.async_get(assigned.entity_id).device_id == device.id
    assert _missing_issue(hass, entity_modification) is None
    assert _missing_issue(hass, device_modification) is None


async def test_removed_merged_entity_is_forgotten(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    target = create_device(hass, source_entry, "target")
    source = create_device(hass, source_entry, "source")
    removed = create_entity(hass, source_entry, "1", source)
    kept = create_entity(hass, source_entry, "2", source)
    config_entry = modification_entry(
        ModificationType.MERGE,
        target.id,
        original_data={source.id: {"entities": {}}},
    )
    await setup_entry(hass, config_entry)
    assert set(config_entry.data[CONF_ENTITY_REGISTRY_IDS]) == {
        removed.entity_id,
        kept.entity_id,
    }

    er.async_get(hass).async_remove(removed.entity_id)
    await hass.async_block_till_done()

    assert _merge_entities(config_entry, source.id) == [kept.entity_id]
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {kept.entity_id: kept.id}


async def test_replacement_while_loaded(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """A replacement created while the modification is loaded is modified, and the restored entity is not."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    entity_id = entity.entity_id
    config_entry = modification_entry(
        ModificationType.ENTITY, entity_id, {CONF_DEVICE_ID: device.id}
    )
    await setup_entry(hass, config_entry)

    entity_registry = er.async_get(hass)
    entity_registry.async_remove(entity_id)
    await hass.async_block_till_done()
    replacement = create_entity(
        hass, source_entry, "new", suggested_object_id=entity_id.split(".")[1]
    )
    await hass.async_block_till_done()

    assert replacement.entity_id == entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {entity_id: replacement.id}
    assert entity_registry.async_get(entity_id).device_id == device.id
    assert _missing_issue(hass, config_entry) is None

    restored = create_entity(hass, source_entry, "1")
    await hass.async_block_till_done()
    assert restored.id == entity.id
    assert restored.entity_id != entity_id
    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {entity_id: replacement.id}
    assert entity_registry.async_get(restored.entity_id).device_id is None
    assert entity_registry.async_get(entity_id).device_id == device.id


async def test_restored_entity_with_other_entity_id_is_followed(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    """A removed entity restored with another entity id while Device Tools was not loaded is followed."""
    device = create_device(hass, source_entry, "a")
    entity = create_entity(hass, source_entry, "1")
    entity_id = entity.entity_id
    entity_registry = er.async_get(hass)
    entity_registry.async_remove(entity_id)
    blocker = create_entity(
        hass, source_entry, "blocker", suggested_object_id=entity_id.split(".")[1]
    )
    restored = create_entity(hass, source_entry, "1")
    entity_registry.async_remove(blocker.entity_id)
    assert restored.id == entity.id
    assert restored.entity_id != entity_id
    config_entry = modification_entry(
        ModificationType.ENTITY,
        entity_id,
        {CONF_DEVICE_ID: device.id},
        entity_registry_ids={entity_id: entity.id},
    )
    await setup_entry(hass, config_entry)

    assert config_entry.data[CONF_MODIFICATION_ENTRY_ID] == restored.entity_id
    assert config_entry.data[CONF_ENTITY_REGISTRY_IDS] == {
        restored.entity_id: entity.id
    }
    assert entity_registry.async_get(restored.entity_id).device_id == device.id


# Original data store


async def test_rename_keeps_original_values_of_new_entity_id(
    hass: HomeAssistant,
) -> None:
    store = OriginalDataStore(hass)
    store.async_set(KIND_ENTITIES, "sensor.old", CONF_DEVICE_ID, "a")
    store.async_set(KIND_ENTITIES, "sensor.old", CONF_ENTITY_CATEGORY, None)
    store.async_set(KIND_ENTITIES, "sensor.new", CONF_DEVICE_ID, "b")

    store.async_rename(KIND_ENTITIES, "sensor.old", "sensor.new")

    assert store.get(KIND_ENTITIES, "sensor.old") == {}
    assert store.get(KIND_ENTITIES, "sensor.new") == {
        CONF_DEVICE_ID: "b",
        CONF_ENTITY_CATEGORY: None,
    }
    store.async_rename(KIND_ENTITIES, "sensor.unknown", "sensor.other")
    assert store.target_ids(KIND_ENTITIES) == {"sensor.new"}


async def test_resolve_entity_id(
    hass: HomeAssistant, source_entry: MockConfigEntry
) -> None:
    entity = create_entity(hass, source_entry, "1")
    assert async_resolve_entity_id(hass, entity.id) == entity.entity_id
    assert async_resolve_entity_id(hass, entity.entity_id) == entity.entity_id
    assert async_resolve_entity_id(hass, "sensor.unknown") == "sensor.unknown"
