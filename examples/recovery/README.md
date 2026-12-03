# AIFactoryPoC: recuperar sin volver a enviar

[Read in English](README.en.md) · [Probar la demo](#probar-la-demo) · [Ver el caso en Movibe Coding](https://movibecoding.com/projects/aifactory-poc?lang=es)

**De una idea a cambios de código que puedes revisar.** Diseñé una AI Factory para convertir un objetivo de software en tareas dependientes, preparar cambios en un repositorio autorizado y mostrar qué se ha hecho antes de integrarlo.

Esta demo prueba una parte decisiva del diseño: **si un proceso se interrumpe después de guardar un resultado, otro recupera el recibo sin volver a despachar la tarea. Lo siguiente espera la aceptación del operador.** La demo es determinista: no escribe código del proyecto, no llama a modelos ni usa Tailscale.

![De un objetivo a cambios revisables: alcance aprobado, plan y tareas dependientes, ejecutor autorizado, cambios y recibo para revisión. La banda de la PoC muestra aparte el recorrido local probado.](docs/media/idea-a-revision.es.svg)

## Cómo encaja este ejemplo

En el [caso de reservas de equipo](https://movibecoding.com/projects/aifactory-poc?lang=es), un objetivo se convierte en reglas comunes para la API, el calendario y las pruebas. Dos solicitudes al mismo hueco sólo deben dejar una reserva activa. Si se interrumpe el trabajo, interesa recuperar qué hizo el agente sin volver a enviar el encargo. Esta demo comprueba ese mecanismo de continuidad por separado, con dos tareas fijas.

| Nivel | Qué hay detrás |
|---|---|
| **[Coordinador](../../README.md)** | Prepara planes. En el recorrido supervisado, el plan aprobado habilita las tareas, que sólo se despachan cuando sus dependencias están verificadas. Un ejecutor configurado trabaja en la copia, rama y rutas autorizadas. El coordinador contrasta el recibo con la referencia Git y los criterios. Una persona revisa e integra por separado si procede. |
| **Esta demo de recuperación** | Dos tarjetas fijas, datos sintéticos, estado en SQLite, transporte simulado y aceptación por la CLI. Reproduce el control y la recuperación, no la generación de código ni el flujo completo de un proveedor real. |
| **Instalación propia** | Puedes configurar un modelo local y acceder al panel desde otro equipo autorizado. Esta demo no usa esas opciones. Consulta la [instalación](../../docs/INSTALLATION.md) y el [ensayo con un modelo local](../../docs/RECORRIDO.md). |

La aprobación del plan fija el alcance; no concede permisos de herramienta por sí sola. Un recibo registra la declaración del ejecutor. Un cambio Git referenciado permite cotejar qué bytes quedaron en la entrega; ni el recibo ni el commit demuestran por sí solos que las pruebas pasaron o que alguien aceptó el resultado.

## Probar la demo

Empieza en la raíz del clon en **Linux con Python 3.12, venv y SQLite**. Ejecuta los bloques en la misma terminal. No necesitas GPU, claves de API ni paquetes de pip.

```sh
cd examples/recovery
lab=$(mktemp -d)
python3.12 -m venv --without-pip "$lab/env"
"$lab/env/bin/python" -m zipapp src -o "$lab/factory.pyz"
demo() { "$lab/env/bin/python" -I "$lab/factory.pyz" --state "$lab/run" "$@"; }
demo init
```

La primera tarjeta, `draft`, cuenta tres muestras. La segunda, `decision`, compara el recuento con un umbral de tres. Cada orden inicia un proceso nuevo sobre la misma base.

```sh
demo run draft || printf 'Salida: %s\n' "$?"  # Esperada: 1. Falta aprobar el plan.
demo approve
demo run draft --interrupt-after-receipt || printf 'Salida: %s\n' "$?"  # Esperada: 75.
demo status
demo run draft
```

Tras la salida **75**, ya está guardado el recibo, pero aún no se ha conciliado: `status` muestra `intent` y un despacho. La última orden recupera **el recuento 3**, pasa a `received` y mantiene **un solo despacho**. El resultado sigue sin aceptar.

```sh
demo run decision || printf 'Salida: %s\n' "$?"  # Esperada: 1. Falta aceptar draft.
demo accept draft
demo run decision
demo accept decision
```

La segunda tarjeta sólo arranca tras la aceptación. El resultado esperado es **«Umbral alcanzado»**, con **dos despachos en total**. Para inspeccionar el estado, ejecuta `demo serve`, abre la dirección local que imprima y ciérralo con **Ctrl+C**. Es una vista JSON de sólo lectura, sin autenticación, en loopback: **no la expongas a la red**.

![Ensayo local reproducido: salida 75, recuento 3 recuperado con un solo despacho, aceptación explícita y «Umbral alcanzado» con dos despachos.](docs/media/evidencia.es.svg)

**Qué está acreditado:** un recorrido aislado en Linux reprodujo esos pasos y devolvió el mismo estado final por HTTP local y por CLI. El informe original recoge ocho pruebas aprobadas; no se repitió la batería en la revisión editorial. El contador indica despachos registrados por la demo, no efectos sobre servicios externos. Si se conserva intención pero falta recibo, la demo se detiene sin reintentar. No demuestra recuperación sin disco, tolerancia a cualquier fallo ni escrituras externas exactamente una vez.

```sh
"$lab/env/bin/python" -B -m unittest discover -s tests -v
```

La prueba del visor necesita permiso para un socket local. Cuando termines puedes eliminar el directorio temporal que creaste.

## Cómo lo adoptaría en un equipo

1. **Empieza con un cambio limitado y reversible.** Usa un repositorio autorizado, una copia de trabajo aislada y criterios que otra persona pueda comprobar. Recibe el cambio y su evidencia antes de integrarlo.
2. **Añade un modelo local si aporta valor.** Puede ayudar a proponer un plan o redactar código. Mantén su API en el equipo, limita qué archivos recibe y conserva una revisión independiente del resultado. No hay un modelo de IA en esta demo.
3. **Si necesitas acceso remoto, comparte sólo la revisión.** En una instalación propia, [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) puede llevar un panel preparado para ese fin a tu red privada. Restringe dispositivos o usuarios y protege los datos en la aplicación. No expongas el visor de la demo, los archivos, la API del modelo ni el canal de ejecución.

La demo no tiene coste de API porque no llama a ningún proveedor. Un modelo local sigue usando equipo, energía y mantenimiento. Antes de ampliar, compara tiempo hasta un cambio aceptado, retrabajo y revisión humana; la [guía de GovernanceAIAdvisor](https://movibecoding.com/blog/gobernanza-coste-por-ticket) explica cómo evaluar esos costes y entregas.

[Artículo técnico](https://movibecoding.com/blog/aifactory-recuperacion-recibos) · [Código de la demo](src/demo.py) · [Pruebas del recorrido](tests/test_demo.py) · [Pruebas del contrato](tests/test_contract.py) · [Arquitectura de la demo](docs/arquitectura.svg) · [Secuencia técnica](docs/secuencia.svg) · [Procedencia](docs/material.md) · [Licencia MIT](../../LICENSE)
