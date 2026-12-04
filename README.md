# AIFactoryPoC

[English](README.en.md) · [Caso visual](https://movibecoding.com/projects/aifactory-poc/?lang=es) · [Guía de implementación](https://movibecoding.com/blog/aifactory-recuperacion-recibos/?lang=es)

## De una idea a una implementación que puedes revisar

**Una AI Factory local para planificar trabajo, encargar cambios a agentes y decidir qué integrar con el código y las pruebas delante.** En lugar de perder decisiones entre conversaciones, el coordinador conserva el objetivo, las tareas, sus dependencias y los resultados de cada intento.

El repositorio incluye el servidor Python, la interfaz web, SQLite, el grafo de ejecución, el programador y los adaptadores. Puedes usar un modelo local configurado, conectar tus ejecutores autorizados y acceder a tu panel mediante Tailscale Serve configurado en tu red privada. El control de alcance y la aceptación del trabajo siguen en manos del operador.

## Un ejemplo que exige algo más que generar una pantalla

Un equipo necesita reservar un dispositivo compartido. **Si dos personas eligen a la vez el mismo horario, sólo una debe obtener la reserva.** Al cancelar, el horario debe volver a estar disponible sin perder el historial.

![Del objetivo de reservas a reglas compartidas, trabajo de API, calendario y pruebas, integración y decisión humana.](docs/media/aifactory-poc-booking-story.es.svg)

El plan de implementación separa lo que se decide primero de lo que se puede construir en paralelo:

| Paso | Trabajo y resultado esperado |
|---|---|
| **Acordar las reglas** | Un equipo, franjas fijas de una hora de 09:00 a 17:00 y una sola reserva activa por equipo, fecha y hora. Definir reserva, conflicto y cancelación antes de programar. |
| **Repartir la implementación** | Un agente construye la API y persistencia; otro, el calendario y sus estados; otro, las pruebas. Los tres trabajan con el mismo contrato. |
| **Integrar** | La API decide qué reserva se acepta. El calendario muestra la respuesta real, no una confirmación optimista que podría ser falsa. |
| **Probar el conflicto** | Dos solicitudes HTTP concurrentes: una recibe 201 y otra 409; queda una sola reserva activa. Cancelar permite volver a reservar. |
| **Revisar y aceptar** | La persona revisa el cambio, los resultados y los límites antes de integrarlo. Terminar una tarea no equivale a aprobarla. |

**La demo de reservas es una implementación de referencia independiente, no una ejecución acreditada de esos tres agentes por AIFactoryPoC.** Hace tangible el resultado y los criterios que un plan de la fábrica debe producir.

![Dos solicitudes compiten por 10:00–11:00: una confirmación, un conflicto; al cancelar se libera el hueco.](docs/media/aifactory-poc-booking-race.es.svg)

### Prueba la implementación de reservas

Con Python 3.10 o posterior, sin instalar dependencias:

```sh
cd examples/equipment-booking
python3 app.py
```

Abre `http://127.0.0.1:8765/`, elige un día y un hueco libre y pulsa **Enviar dos solicitudes simultáneas**. Cancela la reserva y comprueba que puedes repetir el recorrido. La interfaz está en español e inglés.

```sh
python3 -m unittest -v test_app.py
```

La revisión del 3 de diciembre de 2026 pasó las seis pruebas HTTP: carrera real, cancelación y nueva reserva, independencia de horarios, entradas inválidas, persistencia al reiniciar y entrega del calendario. La demo usa datos sintéticos, sólo escucha en loopback y no tiene autenticación: no la expongas a Internet. [Código y alcance](examples/equipment-booking/README.md).

## Qué aporta el coordinador

![Arquitectura local: acceso privado por Tailscale, panel y estado, modelo configurado, ejecutores autorizados y revisión de código.](docs/media/aifactory-poc-local-architecture.es.svg)

- **Planificación supervisada:** objetivo, alcance, criterios y dependencias explícitas por tarea.
- **Ejecución autorizada:** destinos y perfiles propios, con cola, reserva e intención guardada antes del despacho.
- **Estado recuperable:** SQLite, checkpoints y diarios conservan el intento original; una respuesta perdida no se convierte automáticamente en permiso para repetir.
- **Revisión separada:** recibos técnicos, comprobaciones y opinión opcional de modelo no sustituyen la aceptación del operador.
- **Modelo y acceso bajo tu control:** planificador local compatible con su perfil configurado; adaptadores para Codex, ACP, Herdr y canales Git según la configuración. Tailscale permite llegar al panel sin convertirlo en una web pública.

La persistencia de tareas y resultados es memoria de ejecución; no se presenta como un RAG documental por sí sola. Instalar el coordinador no crea cuentas, sesiones de agentes ni permisos de proveedores. [Canales y destinos](docs/CANALES.md).

## Instala la fábrica, no sólo la demo

El coordinador requiere Python 3.12 y las dependencias fijadas en `uv.lock`. La configuración de ejemplo empieza sin proyectos, agentes ni llamadas de modelo habilitadas.

```sh
cp config/local.example.toml config/local.toml
# Configura tu origen, hosts e identidades autorizadas.
./install.sh --config config/local.toml
./python.sh -m orchestrator --config config/local.toml --check-config
./run.sh --config config/local.toml
```

[Instalación y acceso Tailscale](docs/INSTALLATION.md) · [Recorrido con un modelo local](docs/RECORRIDO.md) · [Código y prueba de minutos](examples/minutes/) · [Ejemplo separado de recuperación](examples/recovery/README.md).

Los [ciclos locales de revisión](docs/LOCAL_REVIEW_CYCLES.md) están desactivados por defecto y se habilitan por proyecto. Este modo no admite ejecución remota. En una sesión local autorizada, Codex edita los archivos permitidos con `.git` en sólo lectura. AIO comprueba las rutas, crea el commit vinculado al intento y ejecuta la prueba aprobada sobre ese SHA. Si falla un criterio, el ciclo puede pedir una corrección dentro del límite aprobado. El [ensayo nativo documentado](docs/evidence/local-cycle-owner-20261204.md) quedó listo para revisión humana, sin aceptación ni integración automáticas.

## Evidencia y límites, sin confundir los recorridos

El ensayo del coordinador documenta un modelo local que propuso dos tareas y un agente Pi que realizó una edición real de código; los cinco valores de la prueba pasaron. Hubo corrección humana del borrador y traslado manual de las tareas. El operador revisó y aprobó el cambio de código del ejemplo. La primera quedó pendiente de decisión por falta de un recibo vinculado y la segunda no se ejecutó. No se afirma un ciclo autónomo completo ni un despliegue en producción.

El ejemplo de recuperación usa un ejecutor simulado para comprobar recuperación del recibo sin duplicar el despacho y aceptación explícita antes de continuar. La demo de reservas comprueba, por separado, la implementación de la funcionalidad descrita arriba.

## Distribución y licencia

Se excluyen estado y configuración operativa, credenciales, historiales privados, recetas específicas de una instalación y el renderer externo de Trading sin autorización de redistribución verificada. La configuración de ejemplo no incorpora destinos operativos. Los ejecutables de agentes, pesos de modelos y dependencias de terceros se obtienen por separado bajo sus propias licencias.

Código propio bajo [MIT](LICENSE). Creado por David Muñoz.
