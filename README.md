# AIFactoryPoC

Una ficha sintética contiene tres muestras. La primera tarjeta cuenta las muestras y la segunda decide si el total alcanza tres. El ejercicio permite interrumpir el proceso **después de guardar el recibo y antes de reconocerlo**. Al volver a ejecutar la primera tarjeta, se puede observar qué recuperó el coordinador y quién puede habilitar la segunda.

## Instalar y arrancar

Desde la raíz del clon, en Linux con Python 3.12 y su módulo SQLite, prepara un entorno desechable. El archivo ejecutable contiene únicamente los módulos de `src/`. Tanto el empaquetador como el servidor HTTP pertenecen a la biblioteca estándar.

```sh
lab=$(mktemp -d)
python3.12 -m venv --without-pip "$lab/env"
"$lab/env/bin/python" -m zipapp src -o "$lab/factory.pyz"
demo() { "$lab/env/bin/python" -I "$lab/factory.pyz" --state "$lab/run" "$@"; }
demo init
```

La salida JSON muestra el plan en borrador, los criterios, las dependencias, `approved: false` y cero despachos. Cada orden abre un proceso nuevo sobre la misma base. Para empezar otro ensayo crea otro temporal.

## Seguir un encargo

| Paso | Orden | Qué comprobar |
|---|---|---|
| 1 | `demo run draft` | Termina con código 1. Falta aprobar el plan. |
| 2 | `demo approve` | La aprobación corresponde al plan fijo de dos tarjetas. |
| 3 | `demo run draft --interrupt-after-receipt` | El adaptador cuenta 3. El proceso termina intencionadamente con código 75. |
| 4 | `demo status` | Un despacho conservado. La primera tarjeta sigue en `intent`. |
| 5 | `demo run draft` | El nuevo proceso concilia el recibo. Su resumen es `3`, el contador sigue en 1 y `accepted` vale 0. |
| 6 | `demo run decision` | Código 1. Falta la aceptación del recuento. |
| 7 | `demo accept draft` | Tras contrastar el total, el operador acepta la primera tarjeta. |
| 8 | `demo run decision` | Aparece «Umbral alcanzado», con dos despachos en total. |
| 9 | `demo accept decision` | Si el resultado satisface el criterio, el operador acepta la segunda tarjeta. |

Para inspeccionar el resultado en el navegador usa `demo serve`, abre la dirección de loopback que imprime y termina el visor con Ctrl+C. El puerto es efímero. El visor lee la base en modo de sólo lectura. La CLI y el directorio desechable pertenecen al operador local. El visor carece de autenticación y está pensado para datos sintéticos.

## Arquitectura

![Del plan fijo al operador que acepta el resultado, pasando por el coordinador, el adaptador simulado y el contrato de recibos.](docs/arquitectura.svg)

`PLAN` define las dos tarjetas internas y su orden. `execute` comprueba aprobación y dependencias y reclama la tarjeta mediante una transacción SQLite. `simulate` es el único ejecutor autorizado. `observed_report` comprueba el identificador de ejecutor y el turno y valida el informe terminal. El informe conserva su condición de declaración incluso cuando el operador acepta el resultado en el registro de la tarjeta.

## Secuencia y recuperación

![Tras la salida 75, otro proceso recupera el recibo de draft. El operador acepta draft antes de ejecutar decision.](docs/secuencia.svg)

SQLite conserva la intención, el journal del ejecutor, la huella del informe conciliado y la aceptación. Una intención sin recibo detiene el recorrido. Repetir la orden consulta el intento original. La huella detecta cambios posteriores en el informe y presupone control local del directorio. La demo simula el transporte en el mismo almacén. Un proceso con acceso de escritura a la base queda fuera del modelo de confianza.

## Alcance comprobable

| Función | Implementado | Probado | Simulado | No incluido |
|---|---|---|---|---|
| Planificación | Plan fijo, aprobación explícita, dos tarjetas dependientes | Ejecución prematura y dependencia bloqueadas | Objetivo y muestras | Planificación generativa, autonomía configurable |
| Ejecución | Cálculo local, transacción de intención, un efecto por tarjeta | Repetición y contención sobre la misma tarjeta | Identidad, transporte y sobre terminal del agente | Shell, agentes externos, proveedores, gasto, facturación |
| Recuperación | Journal e identidad por tarjeta y turno | Salida 75, reinicio, intención sin recibo, identidad incorrecta | Interrupción en un punto elegido | Reconexión a un proveedor real, tolerancia a pérdida del disco |
| Revisión | Validador del informe y aceptación por orden independiente | Cambio de informe, recibo duplicado y turno ajeno | Rol del operador en pruebas | Opinión de modelo, revisión externa, identidad multiusuario |
| Estado | SQLite y visor GET en loopback | Lectura HTTP del estado persistido | Datos del ejercicio | Tickets externos, recuperación documental, RAG, despliegue |

Cada run admite exactamente estas dos operaciones en orden. SQLite serializa las reclamaciones de escritura. El presupuesto externo es cero por construcción. Este ejemplo no mide límites de facturación o concurrencia de proveedores.

## Repetir las pruebas

```sh
"$lab/env/bin/python" -B -m unittest discover -s tests -v
```

Las pruebas construyen el ejecutable en temporales propios. El caso HTTP requiere poder escuchar en loopback. Al terminar el ensayo puedes retirar el directorio temporal creado en el primer paso.

[Demo](src/demo.py) · [Pruebas del recorrido](tests/test_demo.py) · [Procedencia y revisión privada](docs/material.md) · [Licencia MIT](LICENSE)
