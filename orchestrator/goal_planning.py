"""Build the same bounded planning input for preview and invocation."""
import hmac

from .goals import enc, need
from .reviews import contains_secret


def input_for(objective, scope, authority):
    payload = {"objetivo": objective, "alcance": scope}
    workflow = authority.get("workflow")
    if workflow:
        payload["fases"] = workflow["stages"]
        if workflow.get("scenario_version"):
            payload["scenario_version"] = workflow["scenario_version"]
            payload["recorridos_exigidos"] = workflow.get("required_scenarios", [])
        if workflow.get("source"):
            payload["carpeta_producto"] = workflow["source"]
            payload["recorridos_exigidos"] = workflow.get("required_scenarios", [])
        if workflow.get("package"):
            payload["paquete"] = workflow["package"]
    if authority.get("verification_version") == 1 and authority.get("provider") in (None,"ollama","local_openai"):
        payload["rutas_aprobadas"] = authority.get("allowed_paths", [])
        if authority.get("delivery_only"):
            payload["entrega"] = "Sin Git. Usa archivos concretos con artifact_json/artifact_test o usa el recibo. No uses criterios git_* ni una carpeta como archivo."
        if not payload["rutas_aprobadas"] and authority.get("autonomy") in ("manual","yolo"):
            payload["verificación_disponible"] = "Sin ruta de archivo que AIO pueda comprobar. Un recibo prueba una entrega textual; si falta una prueba del producto, indica la limitación."
    return payload


def preview_stamp(secret, key, operator, binding, planner, payload, authority):
    need(not contains_secret(payload), "Revisa los campos protegidos antes de consultar un proveedor.")
    message = enc(["goal-planning/1", key, operator, binding, planner, payload, authority])
    return hmac.digest(secret,message.encode(),"sha256").hex()


def output_limit(profile_limit, requested=""):
    if not requested:
        return profile_limit
    need(str(requested).isascii() and str(requested).isdecimal() and int(requested) > 0,
         "Indica un límite positivo o deja el campo vacío.")
    value = int(requested)
    need(profile_limit is None or value <= profile_limit, "El límite del plan supera el del perfil.")
    return value
