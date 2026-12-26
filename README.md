# Rumbo Clima 2.0.1 · GOES-19 y avisos

Procesador Python para el repositorio público de GitHub. La actualización sigue funcionando sin la PC. El objetivo son intervalos de cinco minutos, sin garantía de puntualidad. [GitHub puede demorar u omitir ejecuciones](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) y puede desactivar la programación tras 60 días sin actividad en el repositorio. Evitá usar este programa como única fuente para tomar decisiones de seguridad.

- **GOES-19 GLM-L2-LCFA:** rayos cada 20 segundos (`flash_quality_flag == 0`) en ventana de 30 min para Argentina (`-59..-18`, `-78..-49`).
- **GOES-19 ABI-L2-ACHTF / ACHAF:** temperatura de tope (`<= -65 °C`), altura en km (`heightKm`) y crecimiento en 10 min (`growthKm`) con `DQF == 0`.
- **Emisor FCM solo-datos (`fcm_notifier.py`):** evalúa lugares favoritos (`users/{uid}/weatherDevices/{deviceId}`), reportes comunitarios con ≥ 2 confirmaciones, avisos/alertas vigentes del SMN y células frías en aumento. Deduplica tras la aceptación de FCM (45 min para avisos inmediatos y 3 h para modelos) y limita envíos según `PUSH_ALLOWLIST_EMAILS` (vacío = sin envíos hasta configurarlo).

## Activación paso a paso en GitHub (\$0/mes)

1. Creá un repositorio **público** nuevo en GitHub llamado por ejemplo `rumbo-meteo-worker` *(solo subís esta carpeta `rumbo-meteo-worker/` — el código de tu app Android y Web queda privado en tu PC)*.
2. Generá una clave de cuenta de servicio en **Firebase Console → Configuración del proyecto (`rumbo-clima-ar`) → Cuentas de servicio → Generar nueva clave privada** (descarga un archivo `.json`; **nunca** lo subas a GitHub ni lo guardes en el repo).
3. En tu repo de GitHub, entrá a **Settings → Secrets and variables → Actions → New repository secret**:
   - Secreto 1 — Name: `FIREBASE_SERVICE_ACCOUNT_JSON` · Value: pegá el contenido completo del `.json` descargado.
   - Secreto 2 — Name: `PUSH_ALLOWLIST_EMAILS` · Value: tu correo de Rumbo (para recibir avisos solo vos primero) o `*` (para habilitarlo a todos los usuarios que activen sus lugares).
4. En la pestaña **Actions** de GitHub, habilitá el workflow **Rumbo Clima · GOES-19 y Avisos Push** y tocá **Run workflow** para la primera corrida inmediata. La programación pide ejecuciones en los minutos 02, 07, …, 57 de cada hora UTC.

## Estado de los datos

- `updatedAt` corresponde al último archivo de rayos leído correctamente. Si falta la observación, se publica cero y `glmAvailable` queda desactivado. Las interrupciones reducen la calidad del seguimiento. Si se corta la descarga de nubes, se conservan los rayos disponibles.
- `pushCheckedAt` es la hora de la evaluación de avisos más reciente del ciclo. `pushPartial` y `smnStatus` indican cobertura parcial. Sin satélite se siguen evaluando las otras fuentes. Si falla el envío se reintentan errores transitorios con espera limitada. La aceptación de FCM no confirma recepción en el teléfono.
- Al superar 15 minutos los clientes descartan las celdas antiguas. Para diagnosticar atrasos compará las horas anteriores con el historial de Actions. No uses la hora de escritura del documento como hora del fenómeno.

## Pruebas locales sin escritura

```powershell
& "$env:LOCALAPPDATA\RumboClima\meteo-v2\venv\Scripts\python.exe" -m unittest discover -s . -p "test_*.py" -v
& "$env:LOCALAPPDATA\RumboClima\meteo-v2\venv\Scripts\python.exe" process_goes19.py --dry-run
```
