# Es para poder usar el decorador @asynccontextmanager que permite definir un contexto asíncrono para la aplicación FastAPI, 
# lo que permite ejecutar código antes y después de que la aplicación se inicie y se cierre, respectivamente
from contextlib import asynccontextmanager 
# -----------------------------------------
# Es para poder usar el tipo Literal que permite definir un conjunto de valores literales que una variable puede tomar, 
# lo que permite validar que los valores recibidos en la solicitud sean válidos y evitar errores de configuración
from typing import Literal
# -----------------------------------------
# Es para poder usar la clase FastAPI que permite crear una aplicación web con FastAPI,
# lo que permite definir rutas, controladores y modelos de datos para la API RESTful
from fastapi import FastAPI, HTTPException
# -----------------------------------------
# Es para poder usar la clase BaseModel que permite definir modelos de datos con validación automática,
# lo que permite definir la estructura de los datos que se reciben y se envían en la API RESTful, y 
# validar que los datos recibidos cumplan con la estructura definida
from pydantic import BaseModel
# -----------------------------------------
# Es para poder usar la clase GoProManager que permite controlar la cámara GoPro HERO10 desde la aplicación FastAPI,
# lo que permite conectar, desconectar, configurar y controlar la grabación de video de la cámara GoPro HERO10 desde la API RESTful
from gopro_manager import GoProManager
# -----------------------------------------
# Es para poder usar la clase CORSMiddleware que permite habilitar CORS (Cross-Origin Resource Sharing) 
# en la aplicación FastAPI, lo que permite que la API RESTful sea accesible desde otros dominios y 
# aplicaciones web
from fastapi.middleware.cors import CORSMiddleware

# =========================================================
# INSTANCIA DE GOPRO MANAGER
# =========================================================
gopro_manager = GoProManager()

# =========================================================
# MODELOS
# --------------------------------------------------------
# aquí se definen los **modelos de datos** que se usan en la API RESTful, que son **clases** que heredan de BaseModel y que definen los 
# campos y tipos de datos que se esperan en las solicitudes y respuestas de la API RESTful
# los modelos de datos son útiles para validar que los datos recibidos cumplan con la estructura definida y 
# para generar documentación automática de la API RESTful
# =========================================================

# Modelo de configuración de video (VideoConfig), que define los **campos y tipos de datos** que se esperan en la solicitud de 
# configuración de video aquí se definen los campos y tipos de datos que se esperan en la solicitud de configuración de video, 
# que son resolución, fps, lente, hypersmooth y gps
class VideoConfig(BaseModel):
    # dato resolution: Literal["1080", "2.7k", "4k", "5.3k"] = "1080" es un campo de tipo Literal que define los valores literales que se esperan para la resolución de video,
    # que son "1080", "2.7k", "4k" y "5.3k", y que tiene un valor por defecto de "1080"
    resolution: Literal[
        "1080",
        "2.7k",
        "4k",
        "5.3k"
    ] = "1080"

    fps: Literal[
        24,
        30,
        60,
        120,
        240
    ] = 240

    lens: Literal[
        "wide",
        "linear",
        "narrow",
        "superview"
    ] = "wide"

    hypersmooth: Literal[
        "off",
        "low",
        "high",
        "boost"
    ] = "off"

    gps: bool = True

# =========================================================
# MODELOS DE DESCARGA Y GPMF
# --------------------------------------------------------  
class DownloadRequest(BaseModel):
    camera_file: str # el nombre del archivo en la cámara GoPro HERO10 que se desea descargar, debe incluir la extensión del archivo (ej. .MP4, .GPR, .THM, etc.)
    local_name: str | None = None # el nombre del archivo local donde se guardará el archivo descargado de la cámara GoPro HERO10, si no se especifica se usará el mismo nombre que el archivo en la cámara.

# =========================================================
# MODELOS DE GPMF
# --------------------------------------------------------
class GpmfRequest(BaseModel):
    camera_file: str # el nombre del archivo en la cámara GoPro HERO10 del cual se desea extraer los datos GPMF, debe incluir la extensión del archivo (ej. .MP4, .GPR, .THM, etc.)

# =========================================================
# MODELOS DE ÚLTIMO ARCHIVO
# --------------------------------------------------------
class LatestDownloadRequest(BaseModel):
    media_type: Literal[
        "video",
        "photo"
    ] = "video"

    local_name: str | None = None 
       
# =========================================================
# LIFESPAN
# --------------------------------------------------------
# aquí se define el **contexto de vida** de la aplicación FastAPI, que permite ejecutar código antes y después de que la aplicación 
# se inicie y se cierre, respectivamente
# =========================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Gestiona el ciclo de vida completo de la aplicación.

    El código antes de 'yield' se ejecutaría al iniciar FastAPI.

    El código después de 'yield' se ejecuta cuando FastAPI
    se está cerrando, por ejemplo:

    - systemctl stop gopro-api
    - reinicio de la Jetson
    - actualización del backend
    - cierre normal de Uvicorn

    Aquí aprovechamos para dejar la cámara y FFmpeg en un
    estado seguro.
    """
    print("=======================================")
    print(" GoPro Train Vision API")
    print(" NVIDIA Jetson AGX Orin")
    print("=======================================")

    yield

    print("\nCerrando servicio...")
    
    # Si había streaming, detenemos primero Preview y FFmpeg.
    try:

        if gopro_manager.streaming:
            print("Deteniendo streaming activo...")

            await gopro_manager.stop_stream()

    except Exception as exc:

        # Durante un shutdown no queremos impedir que FastAPI
        # termine porque la cámara haya sido desconectada.
        print(
            "Advertencia al detener streaming:",
            exc,
        )

    # Cerramos finalmente la sesión WiredGoPro.
    try:

        if (
            gopro_manager.gopro is not None
            and gopro_manager.gopro.is_open
        ):
            print("Desconectando GoPro...")

            await gopro_manager.disconnect()

    except Exception as exc:

        print(
            "Advertencia al desconectar GoPro:",
            exc,
        )

    print("GoPro API cerrada.")

# =========================================================
# FASTAPI
# =========================================================

# aquí se define la instancia de la aplicación FastAPI, que permite definir rutas, controladores y modelos de datos para la API RESTful
app = FastAPI(
    title="GoPro Jetson API",
    description="Control de HERO10 desde NVIDIA Jetson",
    version="3.0.0",
    lifespan=lifespan, # se pasa el contexto de vida definido anteriormente a la instancia de la aplicación FastAPI, para que se ejecute antes y después de que la aplicación se inicie y se cierre, respectivamente
)

app.add_middleware(
    CORSMiddleware,

    # Durante desarrollo React estará servido por Vite.
    #
    # 192.168.18.17 = Jetson actualmente.
    #
    # Cuando pasemos a producción, probablemente frontend y API
    # queden bajo un mismo origen y podremos endurecer esto aún
    # más.
    allow_origins=[
        "http://192.168.18.17:5173",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],

    # Permitimos cookies/autenticación si más adelante las
    # necesitamos.
    allow_credentials=True,

    # FastAPI aceptará GET, POST, PUT, DELETE, etc. desde
    # los orígenes anteriores.
    allow_methods=["*"],

    # Permitimos headers como Content-Type y Authorization.
    allow_headers=["*"],
)

# =========================================================
# HEALTH
# =========================================================
# sirve para verificar que el servicio está corriendo y funcionando correctamente
# hace un GET a /health y devuelve un JSON con el estado del servicio
# no es lo mismo que el estado de la cámara, que se obtiene con /camera/state porque la 
# cámara puede estar apagada o desconectada y el servicio sigue funcionando
# lo puedo usar para hacer un health check en un contenedor de Docker o en un orquestador de contenedores como Kubernetes 
# para verificar que el servicio está corriendo y funcionando correctamente
@app.get("/health")
def health(): # función síncrona (se ejecuta en hilo secundario) que devuelve un diccionario con el estado del servicio, que es "ok" si el servicio está corriendo y funcionando correctamente
    return {
        "service": "gopro-train-vision",
        "status": "ok"
    }

# =========================================================
# CONEXIÓN
# --------------------------------------------------------
# aquí se definen las rutas y controladores para conectar y desconectar la cámara GoPro HERO10 desde la aplicación FastAPI, 
# que permiten establecer y cerrar la conexión con la cámara GoPro HERO10 desde la API RESTful
# =========================================================

# endpoint para conectar la cámara GoPro HERO10 desde la aplicación FastAPI
@app.post("/camera/connect")
async def camera_connect():
    try:
        return await gopro_manager.connect() ## Llama a connect() para iniciar la conexión con la GoPro HERO10. Se usa await porque es una función asíncrona: suspende esta ruta y libera el hilo principal para atender otras peticiones, reanudándose automáticamente cuando la corutina se resuelva para devolver la respuesta al cliente.
    
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

@app.post("/camera/disconnect")
async def camera_disconnect():
    try:
        return await gopro_manager.disconnect() # Llama a disconnect() para cerrar la conexión con la GoPro HERO10. 
    
    except Exception as error:

        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# ESTADO
# =========================================================
@app.get("/camera/state")
async def camera_state():
    try:
        return await gopro_manager.get_state() # Llama a get_state() para obtener el estado de la GoPro HERO10. Devuelve un diccionario con información sobre la cámara, como si está conectada, si está grabando, la resolución de video, etc.

    # Captura conflictos de estado específicos de la cámara (ej. consultar estado mientras se apaga)
    except RuntimeError as error:
        raise HTTPException(
            status_code=409, # error 409: Conflict, que indica que hubo un conflicto de estado al procesar la solicitud, en este caso porque la cámara GoPro HERO10 no está conectada o no está disponible
            detail=str(error)
        )
        
    # Red de seguridad para cualquier otro fallo imprevisto del sistema o de red
    except Exception as error:
        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# CONFIGURACIÓN DE VIDEO
# =========================================================
@app.post("/camera/config/video")
async def configure_video(config: VideoConfig):
    try:
        # Configuración de video, sirve para establecer resolución, fps, lente, hypersmooth y gps
        return await gopro_manager.configure_video(
            resolution=config.resolution, # se manda la resolución de video que se desea configurar
            fps=config.fps,
            lens=config.lens,
            hypersmooth=config.hypersmooth,
            gps=config.gps,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=400, # error 400: Bad Request, que indica que la solicitud no es válida
            detail=str(error)
        )

    except RuntimeError as error:
        raise HTTPException(
            status_code=409, # error 409: Conflict, que indica que hubo un conflicto de estado al procesar la solicitud, en este caso porque la cámara GoPro HERO10 no está conectada o no está disponible
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# GRABACIÓN
# =========================================================
@app.post("/record/start")
async def record_start():
    try:
        return await gopro_manager.start_recording()

    except RuntimeError as error:
        raise HTTPException(
            status_code=409, # error 409: Conflict, que indica que hubo un conflicto de estado al procesar la solicitud, en este caso porque la cámara GoPro HERO10 no está conectada o no está disponible
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )
        
@app.post("/record/stop")
async def record_stop():
    try:
        return await gopro_manager.stop_recording()

    except RuntimeError as error:
        raise HTTPException(
            status_code=409, # error 409: Conflict, que indica que hubo un conflicto de estado al procesar la solicitud, en este caso porque la cámara GoPro HERO10 no está conectada o no está disponible
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )
        
# =========================================================
# CONFIGURACIÓN ACTUAL REAL
# =========================================================
@app.get("/camera/config/current")
async def camera_current_config():
    try:
        return await gopro_manager.get_current_video_config()

    except RuntimeError as error:
        raise HTTPException(
            status_code=409, # error 409: Conflict, que indica que hubo un conflicto de estado al procesar la solicitud, en este caso porque la cámara GoPro HERO10 no está conectada o no está disponible
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500, # error 500: Internal Server Error, que indica que hubo un error en el servidor al procesar la solicitud
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )
        
# =========================================================
# LISTAR MEDIA
# =========================================================
# aquí se definen las rutas y controladores para listar, descargar y obtener metadatos de los archivos de media (video y foto) 
# almacenados en la cámara GoPro HERO10 desde la aplicación FastAPI,
@app.get("/media/list")
async def media_list(
    media_type: Literal[
        "all",
        "video",
        "photo"
    ] = "all"
):
    try:
        return await gopro_manager.list_media(
            media_type=media_type
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )


# =========================================================
# ÚLTIMO ARCHIVO
# =========================================================
# aquí se define la ruta y controlador para obtener el último archivo de media (video o foto) almacenado en la cámara GoPro HERO10 
# desde la aplicación FastAPI.
@app.get("/media/latest")
async def media_latest(
    media_type: Literal[
        "all",
        "video",
        "photo"
    ] = "video"
):

    try:
        return await gopro_manager.get_latest_media(
            media_type=media_type
        )

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# METADATA ARCHIVO
# =========================================================
# aquí se define la ruta y controlador para obtener los metadatos de un archivo de media (video o foto) almacenado en la cámara GoPro HERO10
# desde la aplicación FastAPI. Se recibe como parámetro el nombre del archivo en la cámara
@app.get("/media/metadata")
async def media_metadata(path: str):

    try:
        return await gopro_manager.get_media_metadata(
            camera_file=path
        )

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# DESCARGAR MEDIA
# =========================================================
# aquí se define la ruta y controlador para descargar un archivo de media (video o foto) almacenado en la cámara GoPro HERO10 desde la aplicación FastAPI.
@app.post("/media/download")
async def media_download(
    request: DownloadRequest
):
    try:
        return await gopro_manager.download_media(
            camera_file=request.camera_file,
            local_name=request.local_name
        )

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# OBTENER GPMF
# =========================================================
# aquí se define la ruta y controlador para obtener los datos GPMF de un archivo de media (video o foto) almacenado en la cámara GoPro HERO10 desde la aplicación FastAPI.
@app.post("/media/gpmf")
async def media_gpmf(
    request: GpmfRequest
):
    try:

        return await gopro_manager.download_gpmf(
            camera_file=request.camera_file
        )
        
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error": type(error).__name__,
                "message": str(error)
            }
        )

# =========================================================
# DESCARGAR ÚLTIMO MEDIO
# =========================================================
# aquí se define la ruta y controlador para descargar el último archivo de media (video o foto) 
# almacenado en la cámara GoPro HERO10 desde la aplicación FastAPI.
@app.post("/media/download/latest")
async def download_latest_media(
    request: LatestDownloadRequest
):

    try:
        return (
            await gopro_manager.download_latest_media(
                media_type=
                    request.media_type,

                local_name=
                    request.local_name
            )
        )

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error)
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail={
                "error":
                    type(error).__name__,

                "message":
                    str(error)
            }
        )
        
# =========================================================
# STREAMING
# =========================================================       
@app.post("/stream/start")
async def stream_start():

    try:

        return await gopro_manager.start_stream()

    except RuntimeError as exc:

        message = str(exc)

        if (
            "grabando" in message.lower()
            or "media" in message.lower()
            or "stream" in message.lower()
        ):
            raise HTTPException(
                status_code=409,
                detail=message,
            )

        raise HTTPException(
            status_code=500,
            detail=message,
        )

    except Exception as exc:

        raise HTTPException(
            status_code=500,
            detail=str(exc),
        )
        
# =========================================================
# STOP STREAMING
# =========================================================        
@app.post("/stream/stop")
async def stream_stop():

    try:

        return await gopro_manager.stop_stream()

    except Exception as exc:

        raise HTTPException(
            status_code=500,
            detail=str(exc),
        )

# =========================================================
# STREAM STATUS
# =========================================================     
@app.get("/stream/status")
async def stream_status():

    try:

        return await gopro_manager.get_stream_status()

    except Exception as exc:

        raise HTTPException(
            status_code=500,
            detail=str(exc),
        )