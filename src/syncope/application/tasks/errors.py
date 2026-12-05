"""Errors internal to the task execution package."""

from syncope.exceptions import ApplicationError


class TransportAcquisitionError(ApplicationError):
    """Internal marker separating connection failures from scan failures."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original
