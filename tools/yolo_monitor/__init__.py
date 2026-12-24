"""YOLO camera monitoring service (Phase 1 backend).

The package is self-contained under ``tools/yolo_monitor`` and is not imported
by the NAS runtime.  Heavy dependencies (``ultralytics`` / ``torch``) are
imported lazily so tests can run with fake detectors and no model downloads.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
