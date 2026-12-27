"""Public, stable failures for the managed VM protocol.

Never pass provider stderr, request data, paths or free-form provider messages
to this boundary.
"""
import uuid

from fastapi.responses import JSONResponse

from machines.backends.base import ProvisioningError


FAILURES = {
    "invalid_request": (422, "Check the VM configuration, image, storage and network."),
    "ownership_conflict": (409, "Verify the recorded guest and workspace ownership."),
    "storage_in_use": (409, "Storage is in use. Check references before retrying."),
    "quota_exceeded": (409, "The installation has no capacity for this allocation."),
    "quota_unverified": (409, "Verify existing Virtman reservations before allocating more capacity."),
    "invalid_state": (409, "Inspect the current guest state before retrying."),
    "connection_failed": (503, "Check the Virtman service and libvirt connection."),
    "storage_failed": (503, "Check the managed storage and workspace."),
    "incomplete_inventory": (503, "Virtman could not verify all storage references."),
    "bootstrap_failed": (503, "Check the guest image and Open Terminal readiness."),
    "deadline_exceeded": (504, "Inspect the saved generation before retrying."),
    "invalid_response": (502, "Check the installed Virtman version and managed protocol."),
}


class ManagedError(ProvisioningError):
    def __init__(self, code, message=None):
        self.code = code if isinstance(code, str) and code in FAILURES else "invalid_response"
        self.status_code, default = FAILURES[self.code]
        super().__init__(message or f"Virtman: {self.code}. {default}")


def request_id(request):
    return getattr(getattr(request, "state", None), "request_id", None) or str(uuid.uuid4())


async def managed_error_response(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": str(exc), "error": str(exc), "code": exc.code, "request_id": request_id(request)},
    )
