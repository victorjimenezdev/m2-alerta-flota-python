# Sistema de alerta temprana para flota vehicular

Módulo 2 del Diplomado en Arquitectura de Software y Cloud Computing, Pontificia Universidad Javeriana Cali.

**Victor Camilo Jimenez Vargas**

Armé este proyecto en Python para resolver el Reto 2: recibir 1.000 eventos vehiculares (`Position` y `Emergency`) en 30 segundos, registrar la entrada de cada emergencia y enviar una alerta a Gmail en menos de 15 segundos. El mismo código funciona como paquete ZIP en AWS Lambda detrás de API Gateway y como servidor HTTP local para probar la carga con k6 antes de subirlo a la nube.

Dejé el servicio sin dependencias externas de `pip` (solo biblioteca estándar de Python >= 3.12). Así el paquete ZIP pesa unos 18 KB, arranca rápido en Lambda y sirve sin cambios tanto en `x86_64` como en `arm64`, sin pelear con librerías compiladas entre macOS y Amazon Linux.

[Decisiones de arquitectura, diagrama y tácticas](docs/arquitectura.md)

## Cómo está organizado el código

Separé la lógica de negocio de los adaptadores de entrada y salida para poder correr la misma validación en Lambda y en local:

- [lambda_function.py](lambda_function.py) y [fleet_alerts/lambda_adapter.py](fleet_alerts/lambda_adapter.py) exponen `lambda_function.lambda_handler` para API Gateway (REST v1 y HTTP v2), Function URL, pruebas directas en consola y lotes de SQS (`batchItemFailures`).
- [fleet_alerts/domain.py](fleet_alerts/domain.py) valida y normaliza el payload en `parse_event`, aceptando coordenadas como números o texto decimal (tal como las envía el script del profesor).
- [fleet_alerts/service.py](fleet_alerts/service.py) responde HTTP 200 de inmediato a los eventos `Position` sin tocar correo ni red externa. Cuando llega un `Emergency`, registra `emergency_received` en UTC, dispara la notificación (con un reintento corto ante fallos de red) y registra `alert_sent`. Si se configura `EMERGENCY_QUEUE_URL`, encola el evento en SQS mediante [fleet_alerts/queue_publisher.py](fleet_alerts/queue_publisher.py).
- [fleet_alerts/notifier.py](fleet_alerts/notifier.py) implementa tres modos de envío: `console` (simulado), `smtp` (Gmail sobre SSL 465 o STARTTLS 587) y `gmail` (Gmail REST API).
- [fleet_alerts/config.py](fleet_alerts/config.py) lee `.env` desde la carpeta de trabajo o la raíz de Lambda (`/var/task/.env`), respetando siempre las variables de entorno del sistema por encima del archivo.
- [fleet_alerts/__main__.py](fleet_alerts/__main__.py), [fleet_alerts/store.py](fleet_alerts/store.py) y [fleet_alerts/worker.py](fleet_alerts/worker.py) levantan el servidor local con SQLite en modo WAL y un hilo trabajador para probar reintentos en local.

## Configuración con `.env`

El repositorio no incluye credenciales: `.env` y los archivos `.zip` están ignorados en `.gitignore`. Para trabajar en local, crea tu `.env` desde la plantilla:

```sh
cp .env.example .env
chmod 600 .env
```

Las variables configuradas en AWS Lambda o en la terminal tienen prioridad sobre `.env`. Para enviar por Gmail SMTP, Google requiere verificación en dos pasos activa en la cuenta y una contraseña de aplicación (App Password de 16 caracteres) en `SMTP_PASSWORD`.

## Generar el ZIP y desplegar en AWS Lambda

El script [scripts/build_lambda_zip.sh](scripts/build_lambda_zip.sh) empaqueta el código listo para subir a la consola de AWS:

```sh
# ZIP limpio sin .env (recomendado si las variables se cargan en AWS Console)
./scripts/build_lambda_zip.sh

# ZIP privado con el .env local incluido para compartirlo directo con un compañero
./scripts/build_lambda_zip.sh --include-env
```

Parámetros para montar la función y el endpoint en AWS según las restricciones del reto:

1. **AWS Lambda:** runtime `Python 3.13` (o `Python 3.12`), handler `lambda_function.lambda_handler`, memoria `256 MB` o `512 MB`, timeout `15 seconds` y **Reserved concurrency = `10`** (límite de instancias simultáneas). Si subiste el ZIP limpio, agrega las variables de `.env.example` en **Configuration -> Environment variables**.
2. **API Gateway (REST API):** crea `POST /event-notification` con integración **Lambda Proxy** en el stage `prod`. Configura **Rate = `15`** peticiones por segundo y deja **Burst** en su valor predeterminado (`2000`) para absorber la ráfaga de 1.000 peticiones sin rechazos HTTP 429.
3. **CloudWatch Logs:** cada emergencia deja dos líneas JSON en UTC con el mismo `event_id` (`emergency_received` y `alert_sent`) para cruzar la hora exacta contra el buzón de Gmail.

## Probar en local y con k6

En una terminal, inicia el servicio en modo simulado (`console`) o usando tu `.env` real (`smtp`):

```sh
MAIL_MODE=console EVENT_DB=ensayo.sqlite python3 -m fleet_alerts
```

En otra terminal, corre la carga de 1.000 solicitudes:

```sh
k6 run --log-output=file=k6-envios.log load.js
```

En la prueba local completa con 10 usuarios virtuales y Gmail SMTP activo, el servicio procesó las 1.000 solicitudes con 100 % HTTP 200 (`avg = 3,41 ms`, `p95 = 7,93 ms`), guardó 999 posiciones y 1 emergencia, y aceptó el correo en Gmail 1,37 segundos después del último envío de k6.

Para apuntar `load.js` al despliegue en AWS Lambda (sin tocar el archivo):

```sh
ENDPOINT="https://<api-id>.execute-api.<region>.amazonaws.com/prod/event-notification" \
  k6 run --log-output=file=k6-aws.log load.js
```

El script original del profesor (`k6-script.js`) también funciona tal cual: solo hay que reemplazar la URL de `http.post` por el endpoint desplegado en `prod/event-notification`.

Para revisar los registros locales en SQLite:

```sh
sqlite3 -header -column ensayo.sqlite \
  "SELECT type, delivery, count(*) AS total FROM events GROUP BY type, delivery;"
```

## Pruebas y estilo

Antes de subir cambios, verifico formato, linting y pruebas unitarias:

```sh
ruff check
ruff format --check
python3 -m unittest discover -s tests -v
```
