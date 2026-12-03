"""Six presentation areas over existing routes. This map grants no access."""
from __future__ import annotations


def navigation(path, cfg, login):
    sections = [
        ('summary', 'Resumen', '/', '⌂', []),
        ('work', 'Trabajo', '/tasks', '☑', [
            ('Encargos y tareas', '/tasks'), ('Nuevo encargo', '/jobs/new'),
            ('Objetivos supervisados', '/goals'), ('Agenda', '/agenda'), ('Programaciones', '/schedules'),
            ('Mensajes', '/inbox'), ('Opiniones de modelos', '/reviews'),
            ('Resultados y pruebas', '/evidence')]),
        ('projects', 'Proyectos', '/projects', '▱', [('Todos los proyectos', '/projects')]),
        ('agents', 'Agentes', '/agents', '♧', []),
        ('system', 'Sistema', '/operation', '⚙', [
            ('Estado y diagnóstico', '/operation'), ('Equipos', '/machines'),
            ('Conexiones y puentes', '/bridges'),
            ('Alcance de esta versión', '/evolution')]),
        ('settings', 'Ajustes', '/settings', '◉', [
            ('Modelos de revisión', '/settings/models'), ('Supervisión y preguntas', '/settings/supervision'), ('Proyectos y agentes', '/settings/projects'),
            ('Máquinas y conexiones', '/settings/machines'), ('Acceso y sistema', '/settings/system')]),
    ]
    def within(prefix):
        return path == prefix or path.startswith(prefix + '/')
    if path in ('/', '/attention'):
        active = 'summary'
    elif within('/settings') or within('/review-profiles'):
        active = 'settings'
    elif within('/projects'):
        active = 'projects'
    elif within('/agents'):
        active = 'agents'
    elif any(within(prefix) for prefix in ('/goals', '/tasks', '/jobs', '/agenda', '/schedules', '/inbox', '/reviews', '/evidence')):
        active = 'work'
    elif within('/machines') and any(part in path.split('/')[3:] for part in ('jobs', 'schedules')):
        active = 'work'
    else:
        active = 'system'
    out = []
    for sid, label, href, icon, children in sections:
        links = []
        for child_label, child_href in children:
            selected = within(child_href)
            if child_href in ('/operation', '/projects'):
                selected = path == child_href or (child_href == '/operation' and within('/diagnostics'))
            if child_href == '/settings/models':
                selected = selected or path in ('/settings/review-limits', '/review-profiles')
            if child_href == '/settings/system':
                selected = selected or path == '/settings/access'
            if child_href == '/jobs/new':
                selected = path in ('/jobs/new', '/jobs/preview', '/jobs/form')
            if child_href == '/tasks':
                selected = selected or (within('/jobs') and path not in ('/jobs/new', '/jobs/preview', '/jobs/form') and not path.endswith('/reviews'))
            if child_href == '/reviews':
                selected = selected or path.endswith('/reviews')
            links.append({'label': child_label, 'href': child_href, 'active': selected})
        out.append({'id': sid, 'label': label, 'href': href, 'icon': icon,
                    'active': sid == active, 'children': links})
    return {'navigation_sections': out, 'active_area': active}
