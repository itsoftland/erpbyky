"""
OLD MODULE, kept only so old hooks.py lines do not break.

Everything that is sent to RMS now lives in byky_app/rms_callbacks.py (logged in
RMS Sync Log, retried, one answer per request). The old _post() here used the wrong
RMS Settings fields and the RMS Event Log DocType, so it is gone.

Point hooks.py at rms_callbacks directly, then delete this file:
    Vehicle Transfer Request on_update -> byky_app.rms_callbacks.on_status_change
    Service Request          on_update -> byky_app.rms_callbacks.on_service_status_change
"""

from byky_app.rms_callbacks import on_service_status_change as send_service_callback  # noqa: F401
from byky_app.rms_callbacks import on_status_change as send_transfer_callback  # noqa: F401