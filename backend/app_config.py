"""Optional Azure App Configuration for the hybrid retrieval passage limit."""
import logging
import os
from threading import Lock
from time import monotonic

logger = logging.getLogger(__name__)
DEFAULT_PASSAGES = 5
REFRESH_SECONDS = 300
SETTING_KEY = "ArguLex:HybridPassageLimit"


def _read_limit(connection_string):
    from azure.appconfiguration import AzureAppConfigurationClient

    with AzureAppConfigurationClient.from_connection_string(
        connection_string, retry_total=0, connection_timeout=3, read_timeout=3,
    ) as client:
        return int(client.get_configuration_setting(key=SETTING_KEY).value)


class PassageLimit:
    def __init__(self):
        self._lock = Lock()
        self._value = DEFAULT_PASSAGES
        self._refresh_at = 0

    def get(self):
        connection = os.getenv("AZURE_APPCONFIG_CONNECTION_STRING", "").strip()
        if not connection:
            return DEFAULT_PASSAGES

        with self._lock:
            if monotonic() < self._refresh_at:
                return self._value
            self._refresh_at = monotonic() + REFRESH_SECONDS
            try:
                from azure.core.exceptions import AzureError

                value = _read_limit(connection)
                if not 3 <= value <= DEFAULT_PASSAGES:
                    raise ValueError("The hybrid passage limit must be between 3 and 5.")
            except ImportError:
                logger.warning("Azure App Configuration SDK is missing; using the cached passage limit.")
            except (AzureError, ValueError, TypeError) as error:
                logger.warning("App Configuration unavailable (%s); using the cached passage limit.",
                               type(error).__name__)
            else:
                self._value = value
            return self._value


passage_limit = PassageLimit()
