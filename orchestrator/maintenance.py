"""Optional maintenance report. No server, database, lock or agent is started.

Only configuration/path metadata and two fixed read-only OS queries are used.
Findings are advisory, never a new startup, dispatch or deployment gate.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit

from .backup import BackupError, assert_runtime_allowed
from .config import load
from .serve_status import private_https_targets

COMMANDS = {
    'listeners': ('ss', '-H', '-ltn'),
    'serve': ('tailscale', 'serve', 'status', '--json'),
}


def query(name):
    """No shell, sudo, network probe, service operation or configuration write."""
    try:
        result = subprocess.run(COMMANDS[name], capture_output=True, text=True,
                                timeout=10, check=False)
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None


def listeners(text):
    """Parse numeric `ss -H -ltn`; a partial/unknown format is not a clean host."""
    found = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        cells = line.split()
        if len(cells) != 5 or cells[0] != 'LISTEN':
            raise ValueError('Formato de listeners no reconocido')
        address, port = cells[3].rsplit(':', 1)
        # ss can qualify IPv4 or IPv6 with an interface, including the
        # Linux form [IPv6]%interface. Compare the numeric IP independently
        # of that metadata; malformed/ambiguous scopes still remain unknown.
        if address.startswith('['):
            address, closing, suffix = address[1:].partition(']')
            if not closing or (suffix and (not suffix.startswith('%') or '%' in address)):
                raise ValueError('Dirección de listener no reconocida')
            address += suffix
        address, scoped, interface = address.partition('%')
        if scoped and not re.fullmatch(r'[A-Za-z0-9_.:-]+', interface):
            raise ValueError('Interfaz de listener no reconocida')
        if address != '*':
            ipaddress.ip_address(address)
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError('Puerto no reconocido')
        found.add((address, int(port)))
    return [{'host': host, 'port': port} for host, port in sorted(found)]


def overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def report(config_path, *, read=query):
    try:
        cfg = load(config_path)
    except AttributeError:
        # The shared parser can encounter a scalar where a TOML table belongs.
        # Keep this CLI's invalid-input contract without changing global config.
        raise ValueError('Estructura de configuración no válida') from None
    findings = []

    def finding(code, message, **details):
        findings.append({'code': code, 'message': message, **details})

    result = {
        'schema': 'aiorchestrator-maintenance/1',
        'observed_at': datetime.now(timezone.utc).isoformat(),
        'read_only': True, 'advisory': True,
        'backend': {'host': cfg.host, 'port': cfg.port, 'owner_verified': False},
        'access': {'allowed_identity_count': len(cfg.allowed_logins),
                   'agent_count': len(cfg.agents), 'project_count': len(cfg.projects)},
        'limits': ['Snapshot local; no acredita el propietario del listener, ACL de Tailscale, '
                   'salud remota, permisos efectivos de agentes ni preservación de otro host.',
                   'No ejecuta consultas de agentes, conexiones HTTP, escrituras o reparaciones.'],
    }
    text = read('listeners')
    result['listeners'] = {'status': 'unavailable', 'items': []}
    if text is not None:
        try:
            items = listeners(text)
            result['listeners'] = {'status': 'observed', 'items': items}
            local = [item for item in items if item['port'] == cfg.port]
            if not any(item['host'] == cfg.host for item in local):
                finding('backend_not_observed', 'No se observó el backend configurado; puede estar parado.')
            if any(item['host'] == '*' or not ipaddress.ip_address(item['host']).is_loopback
                   for item in local):
                finding('backend_non_loopback', 'El puerto configurado tiene una escucha no loopback; revisar su propietario.')
        except (ValueError, TypeError):
            result['listeners']['status'] = 'unrecognized'
    if result['listeners']['status'] != 'observed':
        finding('listeners_unknown', 'No se pudo inventariar listeners; no se presume el puerto libre.')

    try:
        origin = urlsplit(cfg.public_origin)
        origin_port = 443 if origin.port is None else origin.port
        expected = f'{origin.hostname}:{origin_port}'
        valid_origin = (origin.scheme == 'https' and origin.hostname and origin.hostname.endswith('.ts.net')
                        and not origin.username and not origin.password and not origin.query
                        and not origin.fragment and origin.path in ('', '/')
                        and 1 <= origin_port <= 65535
                        and origin.netloc in cfg.allowed_hosts)
    except (ValueError, TypeError):
        expected, valid_origin = None, False
    if not valid_origin:
        finding('origin_mismatch', 'Origen HTTPS privado o allowed_hosts no coherentes; no se muestran valores no validados.')
    text = read('serve')
    result['serve'] = {'status': 'unavailable', 'private_root_routes': []}
    if text is not None:
        try:
            data = json.loads(text)
            # Reuse the bridge lifecycle's HTTPS/Funnel/exact-proxy contract.
            routes = private_https_targets(data, cfg.host)
            result['serve'] = {'status': 'observed', 'private_root_routes': [
                {'endpoint': endpoint, 'backend_port': port} for endpoint, port in routes],
                'web_endpoint_count': len(data.get('Web', {})),
                'tcp_listener_count': len(data.get('TCP', {})),
                'expected_route_observed': valid_origin and (expected, cfg.port) in routes}
            if data.get('Foreground') or data.get('Services'):
                finding('serve_sections_uninspected', 'Serve contiene Foreground o Services no inspeccionados; no se acredita la ausencia global de Funnel ni aislamiento.')
            if not result['serve']['expected_route_observed']:
                finding('serve_route_missing', 'No se acreditó el origen configurado hacia el backend exacto.')
            handler_count = sum(len(site.get('Handlers', {})) if isinstance(site, dict)
                                and isinstance(site.get('Handlers', {}), dict) else 1
                                for site in data.get('Web', {}).values())
            if (len(routes) != len(data.get('Web', {})) or handler_count != len(routes)
                    or len({endpoint.rsplit(':', 1)[1] for endpoint, _ in routes}) != len(data.get('TCP', {}))):
                finding('serve_other_routes', 'Hay endpoints Serve fuera del contrato HTTPS raíz/loopback; conservarlos y revisar su configuración local.')
        except (ValueError, TypeError):
            # Raw CLI output may contain paths or credentials. Never echo it.
            result['serve']['status'] = 'unrecognized_or_public'
    if result['serve']['status'] != 'observed':
        finding('serve_unknown_or_public', 'Serve no disponible, no compatible o con Funnel; no se cambió su configuración.')

    root = Path(config_path).absolute().parent.parent.resolve()
    data_dir = cfg.data_dir.resolve()
    result['paths'] = {'checkout': str(root), 'data': str(data_dir), 'projects': []}
    projects = list(cfg.projects.values())
    for i, project in enumerate(projects):
        path = project.path.resolve()
        result['paths']['projects'].append({'id': project.id, 'path': str(path), 'mode': project.mode,
                                            'agent_ids': sorted(a.id for a in cfg.agents_for(project.id))})
        if overlaps(data_dir, path) or overlaps(root, path):
            finding('application_project_overlap', 'Datos o checkout del orquestador solapan un proyecto.', project=project.id)
        for other in projects[:i]:
            if overlaps(path, other.path.resolve()):
                finding('project_overlap', 'Dos proyectos comparten o anidan rutas.', projects=[other.id, project.id])
        if project.control_state is not None and not project.control_state.resolve().is_relative_to(path):
            finding('control_state_outside_project', 'El estado CONTROL está fuera de su proyecto.', project=project.id)
    result['storage'] = {'exists': data_dir.is_dir(), 'private_mode': None}
    if data_dir.exists():
        mode = stat.S_IMODE(data_dir.stat().st_mode)
        result['storage']['private_mode'] = not bool(mode & 0o077)
        if mode & 0o077:
            finding('storage_permissions', 'El directorio de datos permite acceso de grupo/otros; no se alteraron permisos.')
    try:
        assert_runtime_allowed(data_dir, Path(config_path).parent)
    except BackupError:
        finding('rehearsal_copy', 'Copia de ensayo de restauración; el guard existente impide arrancarla.')
    result['findings'] = findings
    result['status'] = 'review_findings' if findings else 'observed_no_findings'
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)
    try:
        value = report(args.config)
    except (OSError, ValueError, TypeError):
        print(json.dumps({'schema': 'aiorchestrator-maintenance/1', 'read_only': True,
                          'advisory': True, 'status': 'config_unreadable_or_invalid',
                          'message': 'No se pudo leer una configuración válida; no se inició ni modificó nada.'}))
        return 2
    print(json.dumps(value, ensure_ascii=False, indent=2))
    # Findings do not introduce a mandatory gate. Only invalid input returns 2.
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
