from datetime import datetime
from typing import Protocol

from app.services.active_image_service import ActiveImageRecord


class AuthenticatedAcquisitionProvider(Protocol):
    """Station adapter contract. No provider is registered by this application."""

    def acquire(self, *, station_id: str, capture_id: str) -> tuple[ActiveImageRecord, datetime]:
        """Retrieve a station-authenticated, uniquely identified and timestamped capture."""
        ...
