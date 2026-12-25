"""Fuentes de fotogramas del worker.

Cada adaptador entrega los mismos metadatos (``RawFrame``): tamaño, canales
e instante. Así un fotograma del RTSP por GStreamer y uno de un MP4 por
ffmpeg son intercambiables.

- ``gstreamer``: la fuente de producción (RTSP o fichero), con GStreamer.
- ``ffmpeg_rawvideo``: vídeos locales leídos del ffmpeg del sistema como
  RGB crudo, sin OpenCV ni decodificador nuevo en Python.

Este módulo no importa nada: cada adaptador se importa desde su propio
módulo, así que importar el paquete no arrastra GStreamer ni ffmpeg.
"""

__all__ = ["ffmpeg_rawvideo", "gstreamer"]
