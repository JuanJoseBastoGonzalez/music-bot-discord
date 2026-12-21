# Bot musical de Discord

Bot para reproducir canciones en un canal de voz. Acepta solicitudes habladas y escritas. La recepción de voz usa una rama experimental de Pycord con soporte DAVE.

## Requisitos

- Windows y Python 3.13. La rama de Pycord configurada no admite Python 3.15.
- FFmpeg disponible en `PATH`.
- Bot de Discord invitado al servidor con permisos **Ver canal**, **Conectar**, **Hablar** y **Enviar mensajes**.
- **Message Content Intent** activado en Developer Portal → aplicación → **Bot** → **Privileged Gateway Intents**.
- Modelo español pequeño de Vosk en `model-es`.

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
3. Durante la escucha, di **“música”** seguido del título. La búsqueda por voz toma hasta ocho palabras. También reconoce frases como **“pausa la canción”**, **“continúa reproduciendo”** y **“cámbiala por [título]”**.
4. También puedes escribir `!cancion nombre de la canción`. Debes estar en un canal de voz; esta solicitud reemplaza la canción actual.

La escucha normal graba hasta 8 segundos y deja 2 segundos para procesar. Si deja de llegar voz durante 1,2 segundos, cierra antes la ventana y procesa la frase sin esperar al límite. Cuando comienza una canción, detiene la captura. Mientras suena, hace una ventana de escucha de hasta 8 segundos cada 10 segundos. Si en esa ventana alguien pide otra, corta la actual y reproduce la nueva. Al pausar, vuelve de inmediato a la escucha para aceptar “continúa reproduciendo”; al reanudar, vuelve al monitoreo de la canción. Al terminar una canción vuelve a la escucha normal.

Cada 78 segundos el bot ejecuta la recolección de basura de Python en un hilo de fondo y registra en consola cuántos objetos liberó. Esto reduce objetos no referenciados; no reinicia el proceso ni libera recursos que sigan en uso.

## Comandos

| Comando | Acción |
| --- | --- |
| `!entrar` | Se une al canal de voz y activa la escucha. |
| `!cancion <título>` | Busca el título escrito y reemplaza la canción actual. |
| `!pausa` | Pausa la canción; avisa si ya estaba pausada o no hay canción. |
| `!continuar` | Reanuda una canción pausada. |
| `!play` | Alias de reanudar; solo funciona cuando la canción está pausada. |
| `!otra` | Detiene la canción y reactiva la escucha para pedir otra por voz. |
| `!salir` | Detiene reproducción/grabación y desconecta el bot. |
