"""Distinct exception classes so Error Tracking groups each failure type."""


class ComFuelError(Exception):
    """Base class for simulated plant failures."""

    status_code = 500


class VisionCheckFailed(ComFuelError):
    status_code = 422


class SerialBarcodeMismatch(ComFuelError):
    status_code = 409


class ImageUploadTimeout(ComFuelError):
    status_code = 504


class ImageStorageFull(ComFuelError):
    """image-store: the blob store (MinIO, standing in for Azure Blob) refused the write."""

    status_code = 507


class LogWriteError(ComFuelError):
    status_code = 500


class CorrelationTxnFailed(ComFuelError):
    status_code = 503


class PrinterJam(ComFuelError):
    status_code = 503


class PlcFault(ComFuelError):
    status_code = 500


class WorkflowStateCorrupted(ComFuelError):
    """Raised by the orchestrator under S8: the app fails while the host looks fine."""

    status_code = 500


class ReportBuildError(ComFuelError):
    status_code = 502


def record_exception(span, exc: BaseException) -> None:
    """Attach error.type, error.message and error.stack to a span."""
    if span is not None:
        span.set_exc_info(type(exc), exc, exc.__traceback__)
