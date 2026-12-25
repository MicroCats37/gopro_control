"""Paquete de procesadores del pantógrafo.

Cada algoritmo vive en su propio módulo y **no** importa la
implementación de otro: lo que comparten son los contratos
(``contracts``), la geometría (``geometry``) y la calibración
(``calibration``).

- ``legacy``: los detectores que ya estaban en producción (nada,
  orientación de gradiente, banda de contacto) y el armazón que los
  convierte en procesadores del contrato estable.
- ``double_edge``: el detector de doble borde.
- ``mask_first_legacy``: el prototipo mask-first **legacy**, que no es la
  versión canónica v16.1.
- ``mask_first_v16_1``: el paquete autocontenido de la versión canónica
  v16.1 y su procedencia.

Este módulo no importa nada: cada algoritmo se importa desde su propio
módulo, así que importar el paquete no arrastra ``torch`` ni ``kornia``.
"""

__all__ = ["double_edge", "legacy", "mask_first_legacy", "mask_first_v16_1"]
