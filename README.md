# Procesador GOES-19 y Emisor FCM (Rumbo Clima 2.0 · Opción A Gratis)

Procesador autónomo en Python diseñado para correr **24/7 con la PC apagada** usando **GitHub Actions** (\$0 en repositorio público, sin incluir ninguna clave en el código):

- **GOES-19 GLM-L2-LCFA:** rayos cada 20 segundos (`flash_quality_flag == 0`) en ventana de 30 min para Argentina (`-59..-18`, `-78..-49`).
- **GOES-19 ABI-L2-ACHTF / ACHAF:** temperatura de tope (`<= -65 °C`), altura en km (`heightKm`) y crecimiento en 10 min (`growthKm`) con `DQF == 0`.
- **Emisor FCM solo-datos (`fcm_notifier.py`):** evalúa lugares favoritos (`users/{uid}/weatherDevices/{deviceId}`), reportes comunitarios con ≥ 2 confirmaciones, avisos/alertas vigentes del SMN y células frías en aumento. Deduplica 45 min y limita envíos según `PUSH_ALLOWLIST_EMAILS` (vacío = sin envíos hasta configurarlo).

## Activación paso a paso en GitHub (\$0/mes)

1. Creá un repositorio **público** nuevo en GitHub llamado por ejemplo `rumbo-meteo-worker` *(solo subís esta carpeta `rumbo-meteo-worker/` — el código de tu app Android y Web queda privado en tu PC)*.
2. Generá una clave de cuenta de servicio en **Firebase Console → Configuración del proyecto (`rumbo-clima-ar`) → Cuentas de servicio → Generar nueva clave privada** (descarga un archivo `.json`; **nunca** lo subas a GitHub ni lo guardes en el repo).
3. En tu repo de GitHub, entrá a **Settings → Secrets and variables → Actions → New repository secret**:
   - Secreto 1 — Name: `FIREBASE_SERVICE_ACCOUNT_JSON` · Value: pegá el contenido completo del `.json` descargado.
   - Secreto 2 — Name: `PUSH_ALLOWLIST_EMAILS` · Value: tu correo de Rumbo (para recibir avisos solo vos primero) o `*` (para habilitarlo a todos los usuarios que activen sus lugares).
4. En la pestaña **Actions** de GitHub, habilitá el workflow **Rumbo Clima · GOES-19 y Avisos Push** y tocá **Run workflow** para la primera corrida inmediata. Luego corre automáticamente cada **5 minutos**.

## Pruebas locales sin escritura

```powershell
& "$env:LOCALAPPDATA\RumboClima\meteo-v2\venv\Scripts\python.exe" -m unittest discover -s . -p "test_*.py" -v
& "$env:LOCALAPPDATA\RumboClima\meteo-v2\venv\Scripts\python.exe" process_goes19.py --dry-run
```
