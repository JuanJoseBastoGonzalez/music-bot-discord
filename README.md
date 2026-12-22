# Bot musical de Discord

Bot para reproducir canciones en un canal de voz. Acepta solicitudes habladas y escritas. La recepción de voz usa una rama experimental de Pycord con soporte DAVE.

## Requisitos

- Windows y Python 3.13. La rama de Pycord configurada no admite Python 3.15.
- FFmpeg disponible en `PATH`.
- Bot de Discord invitado al servidor con permisos **Ver canal**, **Conectar**, **Hablar** y **Enviar mensajes**.
- **Message Content Intent** activado en Developer Portal → aplicación → **Bot** → **Privileged Gateway Intents**.
- Modelo español pequeño de Vosk en `model-es`.
- WebRTC VAD (`webrtcvad-wheels`), instalado junto con el resto de dependencias.

## Instalación

Desde PowerShell, en la carpeta del proyecto:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Invoke-WebRequest https://alphacephei.com/vosk/models/vosk-model-small-es-0.42.zip -OutFile model-es.zip
Expand-Archive model-es.zip -DestinationPath .
Rename-Item vosk-model-small-es-0.42 model-es
Remove-Item model-es.zip
```

Configura el token como variable de entorno. En PowerShell:

```powershell
$env:DISCORD_TOKEN = 'TOKEN_DEL_BOT'
python main.py
```

En Git Bash:

```bash
source .venv/Scripts/activate
export DISCORD_TOKEN='TOKEN_DEL_BOT'
python main.py
```

No pegues el token en `main.py` ni lo compartas. El programa lee `DISCORD_TOKEN` del entorno.

## Uso

1. Inicia el bot y entra tú al canal de voz.
2. Escribe `!entrar` en un canal de texto del servidor. La consola indicará cuándo graba y cuándo procesa.
3. Durante la escucha, di **“música”** o **“canción”** seguido del título; la palabra clave puede aparecer después de otras palabras, por ejemplo: “Diego, canción, Mago de Oz”. La búsqueda por voz toma hasta ocho palabras. Para pausar o reanudar, menciona tanto la acción como **“canción”** o **“música”**, así las palabras sueltas de una conversación no activan esos comandos.
4. También puedes escribir `!cancion nombre de la canción`. Debes estar en un canal de voz; esta solicitud reemplaza la canción actual.

La búsqueda revisa cinco resultados, descarta títulos que parecen tutoriales, reseñas o reacciones y prepara el audio en un archivo temporal antes de reproducirlo para evitar cortes del flujo. Prioriza los que YouTube identifica como música o que incluyen señales como “official audio”, “lyrics”, “official video”, VEVO o canales Topic. Es un filtro heurístico: si no encuentra un resultado con esas señales, pide artista y título o usa `!cancion` con más detalle.

La recepción usa WebRTC VAD para detectar voz en fragmentos de audio de 20 ms. Espera hasta 4 segundos por actividad, conserva 300 ms previos al inicio de voz para no cortar el comienzo de una palabra y cierra la frase después de 0,8 segundos de silencio, con un máximo de 8 segundos por frase. Vosk transcribe solo el audio de la frase detectada y calcula la confianza media de las palabras; por debajo de 0,45 el bot pide repetir en vez de ejecutar una acción. Cuando comienza una canción, detiene la captura. Mientras suena, abre una ventana VAD de hasta 4 segundos cada 10 segundos. Si en esa ventana alguien pide otra, corta la actual y reproduce la nueva. Al pausar, vuelve de inmediato a la escucha para aceptar órdenes; al reanudar, vuelve al monitoreo de la canción. Al terminar una canción vuelve a la escucha normal.

Cada 78 segundos el bot ejecuta la recolección de basura de Python en un hilo de fondo y registra en consola cuántos objetos liberó. Esto reduce objetos no referenciados; no reinicia el proceso ni libera recursos que sigan en uso.

## Comandos escritos en Discord

| Comando | Acción |
| --- | --- |
| `!entrar` | Se une al canal de voz y activa la escucha. |
| `!cancion <título>` | Busca el título escrito y reemplaza la canción actual. |
| `!pausa` | Pausa la canción; avisa si ya estaba pausada o no hay canción. |
| `!continuar` | Reanuda una canción pausada. |
| `!play` | Alias de reanudar; solo funciona cuando la canción está pausada. |
| `!otra` | Detiene la canción y reactiva la escucha para pedir otra por voz. |
| `!salir` | Detiene reproducción/grabación y desconecta el bot. |

## Comandos por voz

| Puedes decir | Acción |
| --- | --- |
| **“música [título]”** o **“canción [título]”** | Busca y reproduce el título. La palabra clave puede aparecer después de otras palabras. |
| **“pon [título]”**, **“ponme [título]”** o **“pon otra [título]”** | Busca el título y cambia a la nueva canción. |
| **“reproduce [título]”**, **“reproducir [título]”** o **“reproduce la canción [título]”** | Busca el título y cambia a esa canción, por ejemplo: “reproducir Rata Blanca”. |
| **“cámbiala por [título]”**, **“cambia la canción por [título]”** o **“cambia la por [título]”** | Cambia la canción actual por el título indicado. |
| Si se oye una palabra dudosa como **“reproducen”** o **“musical”**, el bot pregunta si quiere cambiar a un título que haya reconocido después de esa palabra. | Responde por voz **“sí”**, **“cambiar”**, **“cámbiala”** o **“cambiarla”** para confirmar; di **“no”** o **“abortar”** para ignorarlo. La confirmación caduca en 25 segundos. |
| **“pausa la canción”**, **“pausa la música”**, **“detén la canción”** o **“para la música”** | Pausa la reproducción. Requiere una orden de pausa y la palabra “canción” o “música”. |
| **“continúa la canción”**, **“reanuda la música”** o **“reproduce la canción”** sin un título | Reanuda la canción si está pausada. Requiere una orden de reanudación y “canción” o “música”. |
| **“desconecta el bot”**, **“desconectar bot”**, **“sal del canal”** o **“salte del canal”** | Detiene la reproducción y la escucha, y desconecta el bot del canal de voz. |
