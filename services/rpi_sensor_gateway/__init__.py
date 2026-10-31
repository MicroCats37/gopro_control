"""Gateway de sensores de la Raspberry (ZED-F9R, NEO-M8P, ICM-20948).

Expone una API HTTP + WebSocket en ``0.0.0.0:9000`` que la NX consume y
reenvía a la AGX.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
