# Decisiones de arquitectura - Reto 2 (Alerta temprana de flota)

**Autor:** Victor Camilo Jimenez Vargas y equipo del modulo 2.

Este documento explica el diseno arquitectonico de la solucion en Python para el Reto 2 del Modulo 2 del Diplomado en Arquitectura de Software y Cloud Computing (Pontificia Universidad Javeriana Cali). El objetivo del sistema es recibir 1.000 eventos vehiculares en 30 segundos, detectar eventos `Emergency` dentro del flujo y entregar una notificacion por correo a Gmail en menos de 15 segundos para obtener la puntuacion maxima de la rubrica, respetando el limite de 15 peticiones por segundo en API Gateway y un maximo de 10 instancias concurrentes de procesamiento.

## Atributo de calidad prioritario

**Atributo priorizado: desempeno (latencia de extremo a extremo y tasa de procesamiento), respaldado por disponibilidad.**

El escenario de negocio combina una carga de telemetria continua (`Position`) con un evento critico (`Emergency`) cuyo valor operativo depende del tiempo de respuesta. La rubrica evalua dos medidas observables:

| Escenario | Meta verificable | Evidencia |
| --- | --- | --- |
| Recepcion bajo carga | Procesar 1.000 solicitudes en <= 30 s con HTTP 200 y 0 % de error. | Resumen de k6 (`checks`, `http_req_failed`, `iterations`). |
| Entrega de alerta | Entregar el correo en Gmail en < 15 s (2,5 puntos; umbral funcional < 30 s). | Logs JSON UTC (`emergency_received`, `alert_sent`) y cabecera `Received` del buzon Gmail. |

## Arquitectura de la solucion

La implementacion sigue arquitectura hexagonal (puertos y adaptadores). El nucleo de dominio (`domain.py` y `service.py`) no depende de API Gateway, AWS Lambda ni del servidor HTTP local; cada integracion externa se aisla detras de un puerto (`AlertNotifier`, `AlertQueuePublisher`).

```mermaid
flowchart LR
    k6["Vehiculos o k6 (10 VUs, 1000 req / 30s)"] -->|"POST /prod/event-notification"| apigw["API Gateway REST (Rate 15/s, Burst default)"]
    apigw -->|"Lambda Proxy"| fn["AWS Lambda Python 3.13 (Reserved Concurrency = 10)"]
    fn -->|"Position (999/1000): valida y responde 200"| apigw
    fn -->|"Emergency: log UTC emergency_received"| cw["CloudWatch Logs (JSON UTC)"]
    fn -->|"Modo directo: SMTP TLS 465/587 o Gmail API"| gmail["Gmail"]
    fn -.->|"Modo desacoplado opcional (EMERGENCY_QUEUE_URL)"| sqs["Amazon SQS + DLQ"]
    sqs -.->|"Mismo paquete ZIP (batchItemFailures)"| fn2["Lambda Notificador"]
    fn2 -.->|"Envia correo y registra alert_sent"| gmail
    gmail --> inbox["Buzon Gmail destino"]
```

### Como se cumplen las restricciones numericas del reto

1. **API Gateway con `Rate = 15` req/s y `Burst` predeterminado (2.000):** El promedio de 1.000 peticiones en 30 segundos ronda las 33,3 req/s, superior a la tasa sostenida de 15 req/s. El algoritmo de cubeta de fichas (*token bucket*) de API Gateway inicia con el saldo completo de rafaga (`Burst = 2000`), por lo que la cubeta absorbe las 1.000 peticiones de la ventana de 30 segundos sin devolver HTTP 429 siempre que el *burst* se mantenga en su configuracion predeterminada.
2. **Maximo 10 instancias simultaneas (`ReservedConcurrentExecutions = 10`):** El script k6 usa 10 usuarios virtuales (`vus: 10`) con una pausa de 100 ms entre iteraciones (`sleep(0.1)`). Cada usuario virtual mantiene a lo sumo una peticion en vuelo, por lo que 10 instancias concurrentes de Lambda cubren el paralelismo maximo sin estrangulamiento.
3. **Ruta rapida para `Position` y aislamiento del costo SMTP:** El 99,9 % del trafico corresponde a posiciones. La funcion valida el JSON en memoria y devuelve HTTP 200 en pocos milisegundos sin abrir conexiones de red ni tocar el proveedor de correo. Solo los eventos `Emergency` invocan al adaptador SMTP sobre TLS.

## Decisiones de arquitectura y alternativas

| Decision | Justificacion | Alternativa descartada y criterio de cambio |
| --- | --- | --- |
| **AWS Lambda (Event Functions On-Demand) con Python 3.13** | Escala de forma nativa hasta el limite fijo de 10 instancias reservadas sin administrar servidores ni contenedores, y el runtime Python 3.13 soporta SnapStart y menor latencia de inicio. | EC2 o ECS requieren gestion de infraestructura y balanceador para una prueba puntual; se reconsideran solo con trafico continuo 24/7 o ejecuciones sincronas mayores a 30 minutos. |
| **API Gateway REST API (stage `prod`)** | Coincide con la configuracion solicitada en el enunciado (`Rate = 15`, `Burst = 2000`, ruta `/prod/event-notification`). | HTTP API ofrece menor costo (~70 % menos) y menor latencia cuando no se exige la configuracion de stage REST del enunciado. |
| **Paquete ZIP de biblioteca estandar (cero dependencias `pip`)** | Produce un artefacto liviano (< 25 KB), reduce el *cold start* y elimina incompatibilidades de binarios nativos entre macOS y Amazon Linux. | Empaquetar `python-dotenv`, `pydantic` o `requests` incrementa el peso del ZIP y exige compilacion cruzada por arquitectura. |
| **Envio directo por defecto con soporte SQS opcional en el mismo codigo** | Un solo archivo ZIP desplegable por cualquier integrante cumple < 15 s sin requerir aprovisionar colas ni roles IAM adicionales. Si el equipo agrega SQS (`EMERGENCY_QUEUE_URL`), el mismo `lambda_handler` publica y consume lotes con `batchItemFailures` manteniendo el total de concurrencia reservada <= 10. | Forzar SQS + DynamoDB desde el primer despliegue añade friccion operativa para un paquete ZIP compartido; en produccion con picos altos de emergencias, SQS desacopla la ingesta del proveedor de correo. |
| **Configuracion mediante `.env` con prioridad para variables de entorno del sistema** | Permite ejecutar localmente y entregar un ZIP funcional sin modificar codigo, mientras las variables de AWS Lambda Console sobrescriben cualquier valor del archivo `.env`. | Guardar credenciales en el codigo fuente viola practicas basicas de seguridad y expone secretos en el historial Git. |
| **Adaptador Gmail SMTP sobre TLS (`465` SSL / `587` STARTTLS) y Gmail API** | SMTP con TLS estricto evita renovar tokens OAuth cada hora durante la demostracion, mientras el patron Strategy conserva `console` para pruebas de carga y `gmail` para OAuth2. | Usar solo Gmail API con token manual caduca rapidamente; para volumen productivo en AWS conviene migrar el adaptador a Amazon SES. |
| **Servidor local HTTP + SQLite WAL separado de Lambda** | Permite probar k6 localmente y verificar recuperacion de reintentos sin costo en la nube. En AWS Lambda no se usan hilos en segundo plano ni SQLite local porque Lambda congela el entorno al retornar y `/tmp` es efimero por instancia. | Reutilizar un hilo daemon dentro de Lambda provoca perdida silenciosa de correos al congelarse el microVM. |

## Tacticas de arquitectura aplicadas

- **Control de demanda y concurrencia (Desempeno):** Separacion de ruta rapida (`Position` sin I/O externo) frente a ruta critica (`Emergency`), reutilizacion en caliente del servicio inicializado en fase `INIT` de Lambda, paquete minimo sin dependencias externas y concurrencia reservada fija en 10.
- **Recuperacion ante fallos (Disponibilidad):** Reintento acotado (0,5 s) ante fallos transitorios de red en Lambda sin exceder la ventana de 15 s; clasificacion explicita de errores recuperables frente a errores de autenticacion (`SMTPAuthenticationError`); soporte de respuestas parciales `batchItemFailures` cuando se usa SQS; y cola persistente en SQLite WAL para el prototipo local.
- **Validacion en frontera e interoperabilidad (Seguridad e Interoperabilidad):** Normalizacion de coordenadas numericas y decimales en texto (formato del script k6 del profesor) hacia objetos inmutables `FleetEvent` con validacion de rangos, limites de tamano de cuerpo (16 KB) y rechazo de caracteres de control para prevenir inyeccion de cabeceras de correo.
- **Observabilidad y trazabilidad (Testabilidad / Monitoreo):** Registros estructurados JSON en UTC con milisegundos y correlacion por `event_id` para `emergency_received` y `alert_sent`, omitiendo siempre contrasenas y tokens de los logs y de `repr()`.

## Referencias

- Amazon Web Services. (2025). *Best practices for working with AWS Lambda functions*. https://docs.aws.amazon.com/lambda/latest/dg/best-practices.html
- Amazon Web Services. (2025). *Throttle API requests for better throughput in API Gateway*. https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-request-throttling.html
- Pontificia Universidad Javeriana Cali. (2026). *Actividad - Reto 2: Descripcion del Reto*. Diplomado en Arquitectura de Software y Cloud Computing, Modulo 2.
