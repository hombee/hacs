"""Follow Home Assistant's optional Matter and UniFi Network integrations."""

from __future__ import annotations

import logging
from importlib import import_module

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)


def _single_loaded(hass, domain):
    # A temporarily offline second site must not make the first one eligible.
    entries = hass.config_entries.async_entries(domain, include_ignore=False)
    if len(entries) == 1 and entries[0].state is ConfigEntryState.LOADED:
        return entries[0]
    return None


class UnifiMatterSync:
    """Keep a single serialized worker across integration restarts."""

    def __init__(self, hass: HomeAssistant):
        self.hass = hass
        self.store = Store(
            hass, 1, "hombee.unifi_matter", private=True, atomic_writes=True
        )
        self.subscriptions = []
        self.listeners = []
        self.binding = None
        self.worker = None
        self.pending = False

    @callback
    def start(self, _hass):
        self.listeners.append(
            async_dispatcher_connect(
                self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self.entry_changed
            )
        )
        self.listeners.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.stop)
        )
        self.rebind()

    @callback
    def entry_changed(self, _change, entry):
        if entry.domain in ("unifi", "matter"):
            self.rebind()

    def current(self):
        matter = _single_loaded(self.hass, "matter")
        site = _single_loaded(self.hass, "unifi")
        if matter is None or site is None or not site.unique_id:
            return None
        return (
            matter.entry_id,
            matter.runtime_data.adapter.matter_client,
            site.unique_id,
            site.runtime_data,
        )

    @callback
    def rebind(self):
        if (binding := self.current()) == self.binding:
            return
        self.detach()
        self.binding = binding
        if binding:
            self.schedule()

    @callback
    def detach(self):
        while self.subscriptions:
            self.subscriptions.pop()()
        self.binding = None

    @callback
    def stop(self, _event):
        self.detach()
        while self.listeners:
            self.listeners.pop()()
        if self.worker:
            self.worker.cancel()

    @callback
    def schedule(self):
        self.pending = True
        if not self.worker or self.worker.done():
            self.worker = self.hass.async_create_background_task(
                self.run(), "Hombee UniFi Matter sync", eager_start=False
            )

    async def run(self):
        # Both dependencies and their clients are optional. Load the adapter off
        # the event loop only when HA has finished loading both integrations.
        try:
            adapter = await self.hass.async_add_executor_job(
                import_module, f"{__package__}.unifi_matter_adapter"
            )
        except ImportError:
            _LOGGER.warning("UniFi Matter sync requires compatible HA integrations")
            return

        while self.pending and (binding := self.binding):
            self.pending = False
            if not self.subscriptions:
                self.subscriptions.extend(adapter.subscribe(self, binding))
            await adapter.reconcile(self, binding)


@callback
def async_setup_unifi_matter(hass: HomeAssistant):
    """Start after all configured sites have had an opportunity to load."""
    sync = UnifiMatterSync(hass)
    async_at_started(hass, sync.start)
    return sync
