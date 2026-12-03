"""Shared, side-effect-free checks for existing Tailscale Serve JSON."""
from __future__ import annotations

import re
from urllib.parse import urlsplit


def private_bridge_targets(data, port, host='127.0.0.1'):
    """Verify this backend without changing unrelated services' Funnel policy.

    Every visible proxy is inspected for aliases to this port. Unknown routing,
    public aliases and non-root/direct-TCP aliases fail closed. This function
    never configures Serve and does not grant permission to add an endpoint.
    """
    if not isinstance(data, dict) or type(port) is not int or not 1 <= port <= 65535 or data.get('Services'):
        raise ValueError('Serve contiene rutas no inspeccionables para el puente')
    targets = _bridge_routes(data, port, host)
    listen_ports = {endpoint.rsplit(':', 1)[1] for endpoint, _ in targets}
    foreground = data.get('Foreground', {})
    if not isinstance(foreground, dict):
        raise ValueError('Serve Foreground no verificable')
    for config in foreground.values():
        if (not isinstance(config, dict) or not config or set(config) - {'TCP', 'Web', 'AllowFunnel'}
                or not (config.get('TCP') or config.get('Web'))):
            raise ValueError('Serve contiene rutas Foreground no inspeccionables')
        if _bridge_routes(config, port, host):
            raise ValueError('Serve Foreground también alcanza el puente o su puerto HTTPS')
        foreground_ports = set(config.get('TCP', {})) | {endpoint.rsplit(':', 1)[1] for endpoint in config.get('Web', {})}
        if listen_ports & foreground_ports:
            raise ValueError('Serve Foreground también alcanza el puente o su puerto HTTPS')
    return targets


def _bridge_routes(data, port, host):
    web, tcp, funnel = data.get('Web', {}), data.get('TCP', {}), data.get('AllowFunnel', {})
    if not all(isinstance(x, dict) for x in (web, tcp, funnel)):
        raise ValueError('Contrato Serve no compatible')
    if any(not isinstance(k, str) or type(v) is not bool for k, v in funnel.items()):
        raise ValueError('Funnel no verificable')
    if any(enabled and key not in web for key, enabled in funnel.items()):
        raise ValueError('Funnel con destino no inspeccionable')
    for listener in tcp.values():
        if not isinstance(listener, dict):
            raise ValueError('Listener Serve no verificable')
        forward = listener.get('TCPForward')
        if forward is not None:
            try:
                forward_port = urlsplit('tcp://' + forward).port
            except (TypeError, ValueError):
                raise ValueError('Forwarding Serve no verificable') from None
            if forward_port is None:
                raise ValueError('Forwarding Serve sin puerto verificable')
            if forward_port == port:
                raise ValueError('El puente también tiene un forwarding TCP; no es sólo HTTPS privado')
    backend = '[' + host + ']' if ':' in host else host
    expected = 'http://' + backend + ':' + str(port)
    targets = []
    for endpoint, site in web.items():
        match = re.fullmatch(r'[A-Za-z0-9_.-]+\.ts\.net:([0-9]+)', str(endpoint))
        if not match or not isinstance(site, dict) or not isinstance(site.get('Handlers'), dict):
            raise ValueError('Ruta Serve no inspeccionable')
        handlers = site['Handlers']
        for route, handler in handlers.items():
            if not isinstance(route, str) or not isinstance(handler, dict) or not isinstance(handler.get('Proxy'), str):
                raise ValueError('Handler Serve no inspeccionable')
            proxy = handler['Proxy']
            try:
                parsed = urlsplit(proxy)
                if (parsed.scheme == 'unix' and not parsed.netloc and parsed.path.startswith('/')
                        and len(parsed.path) > 1 and not parsed.query and not parsed.fragment):
                    continue  # An absolute Unix socket is not an alias of this TCP backend.
                if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError()
                proxy_port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            except ValueError:
                raise ValueError('Proxy Serve no verificable') from None
            if proxy_port != port:
                continue
            if funnel.get(endpoint, False):
                raise ValueError('Funnel público expone el puente; no se cambia')
            listener = tcp.get(match[1], {})
            if (route != '/' or set(handlers) != {'/'} or proxy != expected
                    or listener.get('HTTPS') is not True or set(listener) != {'HTTPS'}):
                raise ValueError('El puente requiere HTTPS privado raíz con proxy loopback exacto')
            targets.append((endpoint, port))
    return targets


def private_https_targets(data, host='127.0.0.1'):
    """Return (host:port, backend-port) pairs, never configure a listener.

    Keep the bridge lifecycle's existing contract: no Funnel, HTTPS, root route,
    exact loopback HTTP proxy. Unsupported shapes are not proof of isolation.
    """
    if not isinstance(data, dict):
        raise ValueError('Serve no devuelve una configuración verificable')
    funnel = data.get('AllowFunnel', {})
    if not isinstance(funnel, dict) or any(funnel.values()):
        raise ValueError('Funnel público habilitado o no verificable; no se cambia')
    web, tcp = data.get('Web', {}), data.get('TCP', {})
    if not isinstance(web, dict) or not isinstance(tcp, dict):
        raise ValueError('Contrato Serve no compatible')
    targets = []
    backend = '[' + host + ']' if ':' in host else host
    for hostport, site in web.items():
        match = re.fullmatch(r'[A-Za-z0-9_.-]+\.ts\.net:([0-9]+)', str(hostport))
        if not match or not isinstance(site, dict):
            continue
        listeners = tcp.get(match[1], {})
        handlers = site.get('Handlers', {})
        if isinstance(handlers, dict) and isinstance(listeners, dict) and listeners.get('HTTPS') is True:
            handler = handlers.get('/')
            proxy = handler.get('Proxy') if isinstance(handler, dict) else None
            if isinstance(proxy, str):
                port = re.fullmatch(re.escape('http://' + backend + ':') + r'([0-9]+)', proxy)
                if port and port[1] == str(int(port[1])):
                    targets.append((hostport, int(port[1])))
    return targets
