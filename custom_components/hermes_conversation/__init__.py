"""Private Assist turns. No legacy services, discovery, migration or direct gateway."""

from homeassistant.const import Platform, __version__
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from pymicro_vad import MicroVad

from .api import Bridge, client_tls
from .const import CORE, DOMAIN, VERSION
from .source import private_capture
from .turns import Adapter
from .vad import check_detector

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (Platform.STT, Platform.CONVERSATION, Platform.TTS)


async def async_setup_entry(hass, entry):
    if (__version__ != CORE or entry.version != VERSION or entry.unique_id != DOMAIN
            or len(hass.config_entries.async_entries(DOMAIN)) != 1):
        raise ConfigEntryError("Requires the pinned Core and a fresh, single private entry")
    try:
        await hass.async_add_executor_job(check_detector, MicroVad)
    except Exception:
        raise ConfigEntryError("The native speech detector failed the compatibility check") from None
    try:
        if not private_capture(hass, entry.data["device"]):
            raise ConfigEntryError("Disable Assist recording, capture and Voice Support preview")
        tls = await hass.async_add_executor_job(client_tls, entry.data["bundle"])
        bridge = Bridge(entry.data["address"], entry.data["port"], tls)
    except (OSError, ValueError, TypeError, KeyError):
        raise ConfigEntryError("Invalid private bridge configuration") from None
    entry.runtime_data = Adapter(hass, entry, bridge)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    await entry.runtime_data.close()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
