# Ciclos locales: registro de commits por AIO

Aplicación ejecutada: `f243c9c8f8b7d8100ffbf5e9e97bbc7223c37d5b`. Base de main privado: `7ebb669c8b0612dda3352a6ab713e3796a514aab`. El export incorpora ciclos locales, correcciones de límites/ficha y registro de entregas por AIO. No activa ciclos ni ejecución remota por defecto.

## Código y regresiones

Codex edita archivos autorizados con `.git` en sólo lectura. AIO conserva la base antes del envío y, tras el retorno válido, verifica base, índice, alcance y archivos regulares; crea un commit atribuido a AIOrchestrator y vinculado al intento. La intención persistente precede al CAS de la rama. El verificador fijado lee los blobs del SHA registrado. Las aprobaciones anteriores conservan su contrato.

- Siete regresiones nuevas: PASS. Ciclo con Git de sólo lectura; recuperación antes/después del CAS sin segundo commit o envío; rechazo de cambios fuera de alcance, rama movida, enlace e índice alterado.
- Seis regresiones afectadas: PASS. Límites 0/1 y presupuesto compartido, controles de la ficha e intervención tras dos verificaciones inconclusas.
- Un ciclo controlado sobre el export: PASS, tras corregir únicamente el identificador de máquina del fixture. La primera ejecución había completado el ciclo, pero la última aserción usaba el nombre del origen. No se repitió la batería completa.

Reproducción: [guía ES/EN](../LOCAL_REVIEW_CYCLES.md), [commits y reinicio](../../tests/test_goal_cycle_commit.py), [límites y ficha](../../tests/test_goal_cycles.py). Son pruebas con transporte controlado, no evidencia de un agente real.

## Único ensayo nativo

Ejecutor: Codex CLI 0.174.0, proveedor local Gemma, modelo efectivo `gemma4-12b-qat`. Preflight PASS: PATH `/usr/bin:/bin`, edición de archivos, `.git` en sólo lectura, datos operativos ocultos y capacidad de AIO de crear un objeto Git y actualizar una ref mediante CAS. Cero turnos durante los preflights.

Base sintética `b46361b1d79e75b20d445b0ab08c720365a594b9`, con la aplicación indicada y las entradas de reservas. Verificador SHA-256 `6c10afc2962fa452ee36598437b9adeb8e74089b8584eb0f4b5034b55b56ca9b`.

T1 tuvo **un despacho nativo**. Gemma mediante Codex escribió en `booking.sql` el esquema inicial con índice único sin filtro. El turno terminó, pero la API devolvió `items=[]`; el registro nativo original conserva una respuesta con bloques Markdown y sin `phase=final_answer`. AIO registró `FINAL_COUNT`, cierre técnico `failed` y aceptación `NOT_REVIEWED`. SHA-256 del recibo conservado privadamente: `f3951e23838e3717956768b5a7b6bb726bdf79e7245b1a7b1a75fe09a6917535`.

AIO **no creó un commit de esa entrega** ni ejecutó el verificador sin el retorno requerido. No hubo feedback automático, corrección ni PASS funcional de T1. T2 conserva **cero intentos**. El objetivo está pausado; no alcanzó «Listo para revisión». No se lanzó otro ensayo ni se fabricó o sustituyó el recibo. Código editado, versiones y registros originales se conservan por vía privada.

## Paquete y decisión

Tarball del candidato `f243c9c`: 547 archivos más `SHA256SUMS`, incluidos los 539 del empaquetado anterior y ocho incorporados para ciclos. Checksums y 26 enlaces relativos de README/guía: PASS. SHA-256 `7eae4b59edb7fd9c7558461de34297ad599cbdfb32948df71a5b5a5444bd66d4`.

**NO-GO: el ensayo nativo no completó el recorrido.** No hubo integración en main, push, cambio de visibilidad, release ni despliegue. Esta evidencia posterior sólo añade documentación y su entrada al manifiesto; no cambia el código ejecutado.
