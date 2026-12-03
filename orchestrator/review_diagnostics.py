"""Offline provider checks and allowlisted error descriptions. Never probe a provider."""
import importlib.metadata

SDK_VERSION = "1.111.0.dev4"
ERRORS = {
    "authentication": "El proveedor rechazó la autenticación. Revisa la credencial fuera de esta pantalla.",
    "permission": "El proveedor rechazó el acceso a esta operación o modelo.",
    "quota_or_rate_limit": "Límite de peticiones o cuota del proveedor. El código 429 no permite distinguirlos con certeza.",
    "timeout": "Tiempo agotado. El proveedor puede haber recibido y procesado la petición.",
    "connection": "Fallo de conexión. No se puede asegurar si la petición fue procesada.",
    "provider_unavailable": "El proveedor devolvió un error de servicio.",
    "request_rejected": "El proveedor rechazó la petición o el modelo solicitado.",
    "invalid_response": "La respuesta no cumple el contrato de decisiones. No se aplicó ninguna decisión.",
    "unknown": "No se pudo evaluar; no hay información segura suficiente para clasificar el fallo.",
}


def classify_error(exc):
    """Read only a numeric HTTP status and known exception types, never their messages/bodies."""
    name = type(exc).__name__
    code = getattr(exc, "status_code", None)
    code = code if type(code) is int and 100 <= code <= 599 else None
    if code == 401 or name == "AuthenticationError": category = "authentication"
    elif code == 403 or name == "PermissionDeniedError": category = "permission"
    elif code == 429 or name == "RateLimitError": category = "quota_or_rate_limit"
    elif code in (408, 504) or isinstance(exc, TimeoutError) or name in ("Timeout", "APITimeoutError", "ReadTimeout", "ConnectTimeout"): category = "timeout"
    elif name in ("APIConnectionError", "ConnectError", "ConnectionError", "NetworkError"): category = "connection"
    elif code and code >= 500: category = "provider_unavailable"
    elif code and 400 <= code < 500: category = "request_rejected"
    elif name in ("ReviewError", "JSONDecodeError", "ValidationError"): category = "invalid_response"
    else: category = "unknown"
    return {"category": category, "message": ERRORS[category], "http_status": code,
            "request_outcome": "response_rejected" if category in ("authentication", "permission", "quota_or_rate_limit", "request_rejected") else "uncertain",
            "automatic_retry": False, "billing": "unknown"}


def profile_diagnostics(profile, allow_calls=False, *, credential_source=None):
    """Metadata and boolean presence only. No SDK import, key reveal, DNS or network."""
    from .reviews import environment_key, profile_fields, profile_from_fields, ReviewError, proxy_enabled
    try:
        clean = profile_from_fields(profile_fields(profile))
    except (ReviewError, ValueError, TypeError):
        return {"status": "invalid_profile", "checks": ["Configuración incompatible o no válida."],
                "network_checked": False, "call_ready": False}
    simulated = clean["provider"] == "simulated"
    local = clean["provider"].startswith("local_") or clean["provider"] == "ollama"
    try:
        installed = importlib.metadata.version("litellm")
    except importlib.metadata.PackageNotFoundError:
        installed = None
    supported = clean["mode"] != "unavailable"
    proxy = not simulated and proxy_enabled()
    if credential_source is None:
        credential_source = ("stored_unavailable" if profile.get("credential_ref") else
                             ("environment" if environment_key(clean).strip() else "missing"))
    credential = credential_source in ("stored", "environment")
    credential_ok = simulated or credential or (local and credential_source != "stored_unavailable")
    credential_check = {
        "stored": "clave guardada en el servidor",
        "stored_unavailable": "clave guardada no disponible en el almacén privado",
        "environment": "referencia presente en el servidor",
        "missing": "no requerida" if simulated or (local and not clean["key_env"]) else "referencia ausente o vacía",
    }[credential_source]
    checks = ["Operación configurada: " + ("compatible con el adaptador; modelo concreto sin probar" if supported else "contrato pendiente de verificación en esta integración"),
              "SDK: " + ("no necesario para simulación" if simulated else ("versión fijada presente" if installed == SDK_VERSION else "ausente o diferente de la versión fijada")),
              "Credencial: " + credential_check,
              "Llamadas reales: " + ("habilitadas con vista previa y confirmación" if allow_calls else "desactivadas")]
    checks.append("Transporte directo: " + ("proxy ambiental incompatible; no se enviará" if proxy else "sin proxy detectado"))
    ready = supported and not proxy and (simulated or (installed == SDK_VERSION and credential_ok and allow_calls))
    if simulated: status = "simulation_ready"
    elif not supported: status = "unsupported"
    elif proxy: status = "proxy_blocked"
    elif installed != SDK_VERSION: status = "sdk_unavailable"
    elif not credential_ok: status = "credential_missing"
    elif not allow_calls: status = "calls_disabled"
    else: status = "locally_ready"
    return {"status": status, "checks": checks, "sdk_matches_pin": installed == SDK_VERSION,
            "credential_present": credential, "call_ready": ready, "network_checked": False,
            "connectivity": "not_tested", "quota": "unknown", "model_availability": "not_tested"}
