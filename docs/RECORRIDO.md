# Revisar un cambio de código con un agente local

Esta prueba usa un checkout nuevo del coordinador y un repositorio Git desechable para el trabajo del agente. El ejemplo de recuperación en `examples/recovery` tiene su propia guía y usa un ejecutor simulado.

## Preparar el repositorio de trabajo

Desde un directorio vacío, en un entorno desechable con Python 3.12 y Git, crea la línea base. El código y la prueba son sintéticos.

```sh
git init -b main
git config user.name "Example Operator"
git config user.email operator@example.invalid
printf '%s\n' 'def minutes(seconds):' '    return seconds // 100' > duration.py
cat > test_duration.py <<'PY'
import unittest
from duration import minutes

class Duration(unittest.TestCase):
    def test_whole_minutes(self):
        self.assertEqual([minutes(s) for s in (0, 59, 60, 119, 120)], [0, 0, 1, 1, 2])
PY
git add -- duration.py test_duration.py
git commit -m 'Synthetic baseline'
git switch -c work/minutes
python3 -B -m unittest -v
```

La prueba inicial debe fallar. Expón este repositorio al agente como `/sample` dentro del entorno aislado. Usa un HOME desechable, sin configuración personal, sin remotos Git y sin conectividad exterior. En el ensayo, el coordinador y las dependencias se montaron en sólo lectura. El checkout, los directorios temporales, el estado del ensayo y el HOME desechable admitían escritura.

## Preparar el modelo y el ejecutor

El ensayo utilizó llama.cpp `b12962` en CPU. Descarga los pesos por separado y verifica su SHA-256 antes de cargarlos. El servidor escucha sólo en loopback dentro del entorno aislado.

| Uso | Repositorio público de pesos | Revisión | SHA-256 del GGUF usado |
|---|---|---|---|
| Proponer tarjetas | Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF, Q4_K_M | `f86cb2c1fa58255f8052cc32aeede1b7482d4361` | `cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046` |
| Editar código | ggml-org/Qwen3-4B-Instruct-2507-Q8_0-GGUF | `e6f794d44f9395d0184a966c27b5ae99ea356fcb` | `ae916ede1c010a26955ee8ae2e908bf8815a3f135ec860439ab924701c69d5f1` |

```sh
llama-server -m "$PLAN_GGUF" --alias local-coder --host 127.0.0.1 --port 28147 --threads 2 --parallel 1 --ctx-size 16384 --device none --offline --no-webui
# En otro proceso, para ejecutar las tarjetas
llama-server -m "$EDIT_GGUF" --alias local-coder --host 127.0.0.1 --port 28149 --threads 2 --parallel 1 --ctx-size 16384 --device none --offline --no-webui
```

Fuentes de los componentes externos: [llama.cpp](https://github.com/ggml-org/llama.cpp), [pesos del planificador](https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF), [pesos del ejecutor](https://huggingface.co/ggml-org/Qwen3-4B-Instruct-2507-Q8_0-GGUF).

Instala Herdr 0.9.5, Node 22.23.2 y el agente Pi 0.84.3 (`@earendil-works/pi-coding-agent`) en el entorno de prueba. En el HOME desechable de Pi, guarda este proveedor en `.pi/agent/models.json`. El valor de apiKey es ficticio y el servidor local del ejemplo no exige autenticación.

```json
{"providers":{"sample":{"baseUrl":"http://127.0.0.1:28149/v1","api":"openai-completions","apiKey":"local-placeholder","models":[{"id":"local-coder","contextWindow":16384,"maxTokens":1536}],"compat":{"supportsDeveloperRole":false,"supportsReasoningEffort":false}}}}
```

Arranca `herdr server` en ese mismo entorno con un socket dedicado. En la copia de `config/local.example.toml`, fija el campo `socket` de la tabla `[herdr]` a ese socket y añade las siguientes tablas. Usa una instalación privada de ensayo con su propio origen e identidad web si utilizas el navegador.

```toml
[[projects]]
id = "sample"
path = "/sample"

[[agents]]
id = "coder"
kind = "pi"
projects = ["sample"]
args = ["--provider", "sample", "--model", "local-coder", "--tools", "read,edit,write"]
```

## Plan, autorización y entrega

1. Configura el planificador como perfil `local_openai`, modo `completion`, modelo `local-coder`, base `http://127.0.0.1:28147/v1`, 60 segundos y 900 tokens. Autoriza la llamada para el objetivo de prueba. La API del producto usada fue `Runtime.goals.draft` seguida de `Runtime.tick`. El objetivo escrito fue «Corregir el cálculo de minutos enteros y documentar su uso».
2. Pide dos tarjetas en el alcance. A modifica sólo `duration.py` para aplicar división entera por 60. B depende de A y documenta `minutes(120)` en `README.md`. Pide criterios `git_text` con los cuatro campos `kind`, `label`, `path` y `text`, y limita los destinos a esos dos archivos en `work/minutes`.
3. Revisa el borrador. El modelo produjo T1 y T2 con `after: ["T1"]` en T2. Hubo que quitar el prefijo de rama de las rutas y guardar la revisión del plan antes de aprobarla (`Goals.save` y `Goals.approve`). Comprueba que instrucciones, dependencia y criterios siguen coincidiendo con el objetivo. Un borrador rechazado por el validador requiere corrección.
4. Para repetir la ejecución con Pi, transcribe las dos tarjetas aprobadas como tareas ordinarias del proyecto de ensayo, con agente `coder` y destino gestionado. Guarda T1 primero y selecciona su ID de tarea como dependencia de T2. Encola ambas revisiones una vez. En el ensayo se utilizaron `DB.create_task` con `depends_on`, `DB.create_job`, `Dispatcher`, `Engine` y el socket de Herdr. Este paso fue manual. Autoriza las ediciones sólo en la copia desechable. Pide al agente usar sus herramientas para editar el archivo y escribir su resultado en la ruta que acompaña el encargo.
5. Inspecciona la cola y la copia Git. Si el recibo falta, conserva el intento y la reserva para su conciliación. Lee los archivos antes de ejecutar la prueba y contrasta el propio test con el blob de la línea base.

```sh
git status --short --branch
git diff -- duration.py test_duration.py README.md
git diff --exit-code main -- test_duration.py
python3 -B -m unittest -v
```

Para conservar el resultado en la rama de trabajo, usa `git add -- duration.py` y `git commit` después de inspeccionar el diff. Una persona revisa el cambio, los cinco casos y el estado del recibo. La decisión sobre el código del ejemplo se registra aparte de la decisión sobre el encargo en AIO. El repositorio de trabajo carece de remoto.

## Comprobar el cambio aprobado

Desde la raíz de la distribución:

```sh
python3 -B -m unittest discover -s examples/minutes -p test_duration.py -v
```

[Implementación](../examples/minutes/duration.py) y [prueba](../examples/minutes/test_duration.py) son los dos archivos del commit de muestra `0a1f4070838d9c556c8c7293675f83676864d633`. La prueba conserva el blob `5884424db9f72e9de41b13d3289b7c59505420d8` de la línea base. El commit `78e85b533f2b1be0783e4d0830b735d31fa6d638` registra la aprobación humana de esa corrección.

## Evidencia del ensayo

| Paso | Observación |
|---|---|
| Planificación | El modelo local produjo dos tarjetas con dependencia. Un intento anterior dio un criterio inválido. El operador corrigió las rutas del borrador válido y aprobó la revisión. |
| Despacho nativo | El ensayo con Codex y llama.cpp falló al combinar herramientas con el esquema JSON. Se conservó el intento. |
| Despacho con Herdr y Pi | En un primer ensayo con el modelo pequeño se obtuvo texto sin edición. En una copia nueva e independiente, Pi con Qwen3 invocó lectura y edición reales sobre `duration.py`. |
| Código y pruebas | La única línea modificada pasó de `return seconds // 100` a `return seconds // 60`. El test conservó su blob original y pasó con los cinco valores de la tabla inferior. El commit local de la rama fue `0a1f4070838d9c556c8c7293675f83676864d633`. |
| Cola | La primera tarjeta terminó en `needs_decision` por falta de un resultado vinculado. La segunda seguía en `queued`. El README del ejemplo quedó pendiente. |
| Revisión humana | El operador aprobó expresamente la corrección del commit de muestra tras revisar el cambio y el resultado de los cinco casos. La aprobación se registró fuera de la cola de AIO. |

| Segundos | 0 | 59 | 60 | 119 | 120 |
|---|---:|---:|---:|---:|---:|
| Minutos comprobados | 0 | 0 | 1 | 1 | 2 |

El ensayo dejó el cambio en la rama aislada. El código del ejemplo no se integró ni se desplegó. La edición y la prueba acreditan el cambio observable. El cierre técnico automático y la ejecución de T2 siguen sin verificar.

Del ensayo desechable se conservó el Git de la muestra. Su base de datos de cola se retiró al cerrar el banco. Sin el resultado vinculado a T1, el último estado acreditado sigue siendo `needs_decision`. T2 quedó en cola y el recorrido carece de cierre técnico.
