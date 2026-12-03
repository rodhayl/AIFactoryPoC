# AIFactoryPoC

**Ejecuta en tu máquina. Recupera el trabajo si el proceso se interrumpe. Decide tú cuándo puede avanzar.**

Imagina que tienes una máquina con GPU en casa o en la oficina. Desde el portátil quieres ver qué ha terminado, revisar un resultado y decidir si se usa en la siguiente tarea. El cálculo podría quedarse en tu máquina, con tu propio modelo. Lo importante es que, al volver a conectarte, puedas saber qué pasó y no tengas que empezar de nuevo.

Este repositorio prueba la pieza de la que depende ese escenario: **un flujo local recupera un resultado al abrir un proceso nuevo tras una interrupción sin volver a despachar la tarea, y espera tu aceptación antes de continuar**. Puedes reproducirlo en Linux con Python 3.12 y SQLite, sin GPU, claves de API ni dependencias de terceros.

[Probar la demo](#probar-la-demo) · [Ver qué se verificó](#qué-se-verificó) · [Diseñar una instalación propia](#de-la-demo-a-tu-aifactory)

![Arquitectura de referencia: un portátil autorizado accede por la red privada de Tailscale a un panel en el equipo propio. El coordinador conserva el estado local y podría usar un modelo local mediante un adaptador; la persona conserva la revisión.](docs/media/valor-local.es.svg)

*Arquitectura de referencia. El acceso remoto y el modelo local son opciones de una instalación propia, no funciones de la demo.*

## Qué te aporta una AIFactory local

- **Puedes retomar un trabajo donde quedó.** Un registro persistente distingue una tarea pendiente, un resultado recibido y un resultado aceptado. Si falta evidencia, el coordinador se detiene para que puedas aclararlo.
- **Puedes revisar antes de encadenar tareas.** Si un ejecutor resume un lote de documentos, puedes contrastar el borrador antes de generar la versión final. Si clasifica ejemplos para un equipo, puedes revisar las excepciones antes de usar esa clasificación en otro proceso.
- **Puedes decidir dónde se procesan los datos.** En una instalación propia, el coordinador y la inferencia pueden vivir en tu equipo. También puedes separar el acceso remoto al panel del acceso al modelo y a los archivos. Eso requiere una configuración deliberada; ejecutar en local no protege por sí solo los datos.

Esos dos ejemplos de trabajo son **posibles usos del patrón**, no funciones incluidas en la demo. Aquí contamos tres muestras sintéticas para que puedas comprobar a mano tanto el resultado como la decisión de continuar.

## Probar la demo

### 1. Preparar un entorno desechable

Desde la raíz del clon, en Linux con **Python 3.12**, `venv` y el módulo `sqlite3` disponibles, ejecuta esto en una misma terminal. El ejecutable empaqueta únicamente `src/`, sin instalar paquetes con pip.

```sh
lab=$(mktemp -d)
python3.12 -m venv --without-pip "$lab/env"
"$lab/env/bin/python" -m zipapp src -o "$lab/factory.pyz"
demo() { "$lab/env/bin/python" -I "$lab/factory.pyz" --state "$lab/run" "$@"; }
demo init
```

Verás dos tarjetas con sus criterios, el plan sin aprobar (`approved: false`) y cero despachos. `draft` cuenta las muestras; `decision` compara ese recuento con un umbral de tres. Cada llamada a `demo` abre un proceso nuevo sobre la misma base de estado.

### 2. Interrumpir y recuperar

```sh
demo run draft || printf 'Salida: %s\n' "$?"   # Esperada: 1, falta aprobar el plan
demo approve
demo run draft --interrupt-after-receipt || printf 'Salida: %s\n' "$?"   # Esperada: 75
demo status
demo run draft
```

Tras la salida **75**, `status` muestra **un despacho** y la primera tarjeta en `intent`: el ejecutor ya guardó el recibo, pero el coordinador aún no lo reconoció. La última orden recupera el recuento **3**, cambia la tarjeta a `received` y mantiene **un solo despacho**. El resultado sigue sin aceptar (`accepted: 0`).

### 3. Revisar y avanzar

```sh
demo run decision || printf 'Salida: %s\n' "$?"   # Esperada: 1, falta aceptar el recuento
demo accept draft
demo run decision
demo accept decision
```

Acepta el recuento después de contrastarlo con el criterio de la tarjeta y el veredicto después de leerlo. El resultado esperado es **«Umbral alcanzado»**, con **dos despachos en total**. El informe del ejecutor se conserva como declaración; tu aceptación queda registrada aparte.

![Recorrido reproducido: salida 75 después de guardar el recibo, otro proceso recupera el recuento 3 con un solo despacho, la segunda tarjeta espera la aceptación y el resultado final llega con dos despachos.](docs/media/secuencia.es.svg)

Para ver el estado en el navegador, ejecuta `demo serve`, abre la dirección local que imprima y detén el visor con **Ctrl+C**. Es una vista JSON de sólo lectura en `127.0.0.1`, con puerto efímero y sin autenticación. **No la expongas a la red:** se hizo para datos sintéticos y acceso desde la máquina de la demo. Para empezar otro ensayo, usa otro directorio temporal.

## De la demo a tu AIFactory

La demo trae el control del trabajo. Este esquema muestra **una arquitectura de referencia**, no una instalación incluida o probada en el repositorio.

1. **Deja el estado en una máquina que controles.** Conserva allí los criterios, los recibos y la aceptación. Empieza con un trabajo reversible y un ejecutor determinista para poder comprobar el flujo sin depender de un modelo.
2. **Añade un modelo local sólo donde ayude.** Un adaptador podría enviar a un servidor como [`llama-server`](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) la parte del encargo que necesita inferencia y devolver un resultado con los mismos criterios. El modelo puede proponer o redactar; no decide si su entrega se acepta. Mantén su API en local, sin acceso directo desde el portátil. La elección del modelo, los permisos sobre los datos y la calidad de sus respuestas se evalúan aparte.
3. **Si necesitas acceso remoto, comparte sólo la interfaz adecuada.** En una instalación propia, un panel preparado para ese fin podría quedar accesible a través de [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) dentro de la red privada de dispositivos autorizados, con [permisos explícitos](https://tailscale.com/docs/features/access-control/grants) y autenticación de la aplicación cuando corresponda. [Funnel](https://tailscale.com/docs/features/tailscale-funnel) publica en internet y no es lo que se busca aquí. No expongas el visor de la demo, la API del modelo ni el almacén de recibos.

Por ejemplo, puedes imaginar un equipo propio que redacta un borrador local con los documentos que tú elijas. Desde un portátil autorizado revisas el resultado en el panel. El siguiente paso sigue bloqueado hasta que alguien lo acepta. **Este repositorio demuestra el control y la recuperación, no el modelo, la conexión remota ni la aplicación documental de ese ejemplo.**

## Qué se verificó

![Evidencia del ensayo reproducido: salida 75, recuento 3 con un despacho, segunda tarjeta bloqueada hasta aceptación, «Umbral alcanzado» con dos despachos, y visor local HTTP 200.](docs/media/evidencia.es.svg)

| Verificado en el recorrido reproducido | Fuera del alcance |
|---|---|
| Aprobación del plan antes de ejecutar; recuperación del recibo tras una interrupción controlada; un despacho en la primera tarjeta y dos en total; aceptación explícita para continuar. | Fallos arbitrarios, pérdida del disco, operaciones reales en sistemas externos o garantía de que sus efectos ocurran una única vez. |
| Estado local persistido en SQLite; visor HTTP 200 en loopback con el mismo estado final que la CLI. | Tailscale, modelos o proveedores reales, integraciones como Jira, recuperación documental (RAG), gestión multiusuario y despliegue. |

SQLite conserva la intención, el recibo y la aceptación. Si hay una intención sin recibo, la demo se detiene sin redespachar. El coordinador relaciona la declaración con el ejecutor y el turno **sintéticos**, y comprueba la huella contra el informe ya conciliado. La huella presupone un directorio de estado de confianza: no protege frente a alguien con permiso para reescribir todo el almacén.

El informe original registró ocho pruebas de la PoC aprobadas. En la revisión del candidato se reprodujo el recorrido descrito arriba; la batería no se volvió a ejecutar. Si quieres correrla en tu clon, después de preparar el entorno:

```sh
"$lab/env/bin/python" -B -m unittest discover -s tests -v
```

Las pruebas usan temporales propios. La del visor requiere permiso para abrir un socket local. Elimina el directorio temporal que creaste cuando termines.

## Código y licencia

[Demo](src/demo.py) · [Pruebas del recorrido](tests/test_demo.py) · [Pruebas del contrato](tests/test_contract.py) · [Arquitectura de la demo](docs/arquitectura.svg) · [Secuencia técnica](docs/secuencia.svg) · [Procedencia del material](docs/material.md) · [Licencia MIT](LICENSE)
