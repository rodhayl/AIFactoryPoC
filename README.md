# AIOrchestrator

Coordinador web para encargar trabajo a agentes autorizados, conservar las decisiones de despacho y revisar las entregas. Esta distribución reúne el servidor Python, la interfaz Starlette/Jinja, el almacén SQLite, el grafo de ejecución, el programador y los adaptadores del producto.

| Operación | Componente | Evidencia que conserva |
|---|---|---|
| Proponer y aprobar un plan | Objetivos supervisados | Borrador, revisión y dependencias explícitas por tarjeta |
| Ejecutar | Cola y dispatcher, con un perfil autorizado por el operador | Intención anterior al efecto, identidad, reserva y recibo técnico |
| Recuperar | Checkpoints del grafo y journal del ejecutor | Intento original y estado incierto cuando falta un retorno verificable |
| Revisar | Comprobadores, opinión opcional de modelo y decisión humana | Resultado por criterio y aceptación independiente del cierre técnico |

[Instalación Linux](docs/INSTALLATION.md) · [Recorrido real con un modelo local](docs/RECORRIDO.md) · [Canales y destinos](docs/CANALES.md) · [Ejemplo separado de recuperación](examples/recovery/README.md) · [Licencia MIT](LICENSE)

El adaptador nativo necesita una sesión Codex autorizada. Los destinos ACP y Herdr requieren sus propios ejecutables. Los puentes y canales Git requieren configuración explícita. Instalar el coordinador no crea cuentas, sesiones, destinos ni permisos de proveedor.

## Probarlo en un checkout propio

Copia la configuración de ejemplo, define tu origen y tus identidades autorizadas y ejecuta el instalador. Python 3.12 y las dependencias fijadas en `uv.lock` son parte del contrato de esta versión.

```sh
cp config/local.example.toml config/local.toml
./install.sh --config config/local.toml
./run.sh --check-config
./run.sh
```

La instalación limpia se verificó con cero proyectos y cero agentes. Para probar una ejecución, la guía crea un repositorio sin remoto, obtiene un plan de dos tarjetas con una dependencia y lleva sus revisiones aprobadas a la cola mediante un paso manual. Un agente Pi real corrigió la división de segundos a minutos y los cinco casos de prueba pasaron. AIO retuvo la segunda tarjeta al faltar el recibo de la primera. La guía incluye los modelos y sus hashes, el cambio Git, los estados de la cola y la revisión humana. [Reproducir el recorrido](docs/RECORRIDO.md)

La interfaz, los contratos del ejecutor y el código de los puentes están incluidos. La integración con proveedores comerciales, el traslado a un puente remoto y el despliegue en un sistema operativo de producción quedan fuera de la validación de este candidato.

## Límites de distribución

| Exclusión | Motivo y efecto |
|---|---|
| Visor y renderer de fuentes Trading | La redistribución del renderer externo carece de autorización verificada. Se omiten el visor y su ruta. |
| Recibo técnico histórico de un productor y anotación de archivo CONTROL | Estaban vinculados a un repositorio, un hilo y eventos privados. El lector conserva el contrato ordinario de recibos Git. |
| Recetas de despliegue y servicios locales específicas de una instalación | Fijan releases, unidades, destinos y órdenes de proyectos privados. Sus pantallas se omiten y sus admisiones quedan bloqueadas. |
| Estado y configuración operativa | Se excluyen bases, diarios, perfiles efectivos, TLS, releases internos, historiales y material de QA de la instancia. La configuración de ejemplo parte sin destinos. Se omiten también sondas de navegador ligadas a una identidad de la instalación, campañas y mediciones históricas. |

Los módulos Python, las plantillas y la interfaz proceden del coordinador. La demo conserva su implementación y pruebas bajo `examples/recovery/`. El código propio se distribuye bajo MIT. Los ejecutables de agentes, pesos de modelos y dependencias de terceros se obtienen por separado bajo sus respectivas licencias. El repositorio permanece privado para revisión.
