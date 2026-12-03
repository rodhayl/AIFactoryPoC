"""Operator questions by stage. Provider contracts, tools and permissions remain in code."""
import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone

from .goals import digest, enc, need
from .reviews import contains_secret

# Key, point in the workflow, default question. Only the question goes into the prompt.
STAGES = {
    "plan": ("Preparar el plan", "¿Qué entregas y pruebas observables permiten cumplir el encargo, y de qué dependen? Conserva los requisitos del usuario. Define una comprobación que distinga el resultado real de un mensaje de éxito."),
    "coverage": ("Revisar la cobertura", "¿Qué requisito cubre cada tarjeta y qué demostraría realmente su prueba? Contrasta entrega y criterio. Una lista de componentes no acredita su implementación. Un recibo puede bastar para un entregable textual. Si se piden tres filas visibles y la prueba las cuenta, está alineada. Un aviso de «listo» por sí solo es débil. Revisa omisiones y dependencias."),
    "challenge": ("Cuestionar el borrador", "¿Qué caso pasaría los criterios e incumpliría lo pedido? Contrasta también los puntos clasificados como alineados. Antes de proponer un cambio, comprueba si el contraejemplo pasa todas las condiciones vigentes. Descártalo si otra tarjeta lo detecta. Si una instrucción contradice el alcance, corrige esa instrucción. Conserva las pruebas manuales válidas y evita exigir más de lo pedido. Si no hay una mejora concreta, deja la lista vacía."),
    "idle": ("Preparar la siguiente tarjeta", "¿Qué comprobación o antecedente ayudará al ejecutor cuando termine la dependencia?"),
    "evidence": ("Contrastar una entrega", "¿Qué evidencia demuestra, contradice o deja pendiente cada criterio aprobado?"),
    "recovery": ("Orientar una continuación", "¿Qué falta y qué acción concreta podría resolverlo dentro del encargo original?"),
    "opinion": ("Pedir una segunda opinión", "¿Qué criterios respalda el recibo y qué trabajo adicional supondría ampliar el alcance?"),
    "ticket": ("Preparar un ticket al entrar", "¿Qué comprobación, evidencia o dato faltante ayudará a realizar bien este ticket?"),
    "route": ("Elegir fuentes del diagnóstico", "¿Qué fuente disponible permite responder a esta pregunta del operador?"),
    "diagnosis": ("Interpretar un diagnóstico", "¿Qué sostienen las citas, dónde discrepan y qué queda por verificar?"),
}
GOAL_STAGES = ("plan", "coverage", "challenge", "idle", "evidence", "recovery")


def policy(db, project=None):
    def read(scope):
        row = db.one("SELECT value FROM settings WHERE key=?", ("model-questions:" + scope,))
        return json.loads(row[0]) if row else {}
    base = read("global")
    own = read("project:" + project) if project else base
    defaults = {k: v[1] for k, v in STAGES.items()}
    inherited = {**defaults, **base} if project else defaults
    return dict(own=own, effective={**inherited, **own}, inherited=inherited, etag=digest([base, own]))


def save(db, project, form):
    role = form.get("question_role")
    need(role in STAGES, "Elige una etapa válida.")
    with db.tx() as tx:
        current = policy(db, project)
        need(form.get("question_version") == current["etag"], "Las preguntas cambiaron. Recarga antes de guardar.")
        values = current["own"].copy()
        if form.get("reset_question") == "1":
            values.pop(role, None)
        else:
            text = form.get("question", "").strip()
            need(0 < len(text.encode()) <= 1200 and not contains_secret(text)
                 and all(ch.isprintable() or ch in "\n\r\t" for ch in text),
                 "Escribe una pregunta de hasta 1.200 bytes, sin credenciales ni caracteres de control.")
            values[role] = text
        scope = "project:" + project if project else "global"
        tx.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", ("model-questions:" + scope, enc(values)))


def freeze(db, project):
    values = policy(db, project)["effective"]
    return {k: values[k] for k in GOAL_STAGES}


def pinned(q):
    return json.loads(dict(q).get("authority", "{}")).get("model_questions", {})


def compose(contract, question):
    if not question:
        return contract
    return "Pregunta de la etapa:\n" + question + "\n\nContrato de AIO para esta llamada:\n" + contract


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def record(db, project, stage, question, system, model, goal="", *, reported=None, revision=None, job=None, observation=None):
    if not question:
        return
    entry = dict(stage=stage, model=model, question_sha=fingerprint(question), system_sha=fingerprint(system),
                 goal=goal, reported=reported, revision=revision, job=job, observation=observation, utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))
    keys = ["model-question-used:project:" + project + ":" + stage]
    if goal:
        keys.append("model-question-used:goal:" + goal + ":" + stage)
    try:
        with db.tx() as tx:
            tx.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                       ("model-question-system:"+entry["system_sha"],system))
            tx.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", [(k, enc(entry)) for k in keys])
    except sqlite3.Error:
        logging.getLogger(__name__).warning("No se pudo retener la referencia a la pregunta del modelo.")


def usages(db, scope):
    prefix = "model-question-used:" + scope + ":"
    rows = db.rows("""SELECT u.key,u.value,s.value FROM settings u LEFT JOIN settings s
                    ON s.key='model-question-system:'||json_extract(u.value,'$.system_sha')
                    WHERE u.key>=? AND u.key<?""", (prefix, prefix+"~"))
    return {row[0][len(prefix):]: dict(json.loads(row[1]),system_text=row[2]) for row in rows}
