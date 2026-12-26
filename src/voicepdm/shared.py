"""What voice-apps shares with the applications of this host, as PDM uses it: CUCM's address,
account and certificate, and the time zone. The service keeps the last ones it was given in its database
(server.State.take_settings): the phones and the command line do not need voice-apps to answer."""

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from voiceapps_client import Settings

from voicepdm.config import Config
from voicepdm.cucm import soap
from voicepdm.cucm.axl import AxlClient
from voicepdm.cucm.risport import RisClient
from voicepdm.store import Store

log = logging.getLogger(__name__)

APP = "voice-pdm"  # its name for voice-apps: its product file, system user and service
CUCM_PAGE = "Voice Apps Administration (System > CUCM Settings)"


def kept_settings(store: Store) -> Settings:
    """What voice-apps last gave; before its first answer, or not readable any more: nothing."""
    text = store.shared_settings()
    try:
        return Settings.load(text) if text else Settings()
    except (ValueError, TypeError, AttributeError) as exc:
        log.warning("voice-apps' settings kept in the database are not readable (%s): asked again", exc)
        return Settings()


def usable(settings: Settings) -> bool:
    """CUCM is set up in voice-apps, and PDM was given its account (its product file's cucm_password)."""
    return bool(settings.publisher and settings.api_user and settings.password)


def zone(settings: Settings) -> ZoneInfo | None:
    """The pages' time zone (None: the server's)."""
    return ZoneInfo(settings.timezone) if settings.timezone else None


def cucm_clients(cfg: Config, settings: Settings) -> tuple[AxlClient, RisClient] | tuple[None, None]:
    """AXL and RisPort70 clients for CUCM's account, as voice-apps gave it (None: not set up yet). They
    share one AuthGuard: once CUCM refuses the password, neither sends it again."""
    if not usable(settings):
        return None, None
    s, guard, tls = settings, soap.AuthGuard(), settings.tls_context()
    return (
        AxlClient(s.publisher, s.api_user, s.password, version=s.axl_version, verify=tls, guard=guard),
        RisClient(cfg.cucm.risport_nodes or (s.publisher,), s.api_user, s.password, verify=tls, guard=guard),
    )
