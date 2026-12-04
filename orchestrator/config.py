"""Load and validate the orchestrator configuration (TOML)."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from .control_delivery import ControlDelivery
from .control_job_result import ControlJobReturn

PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9]{0,11}$")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9]{0,11}$")
HERDR_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
KNOWN_KINDS = {
    "pi", "claude", "codex", "gemini", "cursor", "devin", "agy", "cline", "omp", "mastracode",
    "opencode", "copilot", "kimi", "kiro", "droid", "amp", "grok", "hermes", "kilo", "qodercli",
    "qwen", "letta", "maki", "muse",
}
# Only these variables may be injected into an agent's Herdr shell; credentials never are.
AGENT_ENV_ALLOWED = {"CODEX_HOME"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Project:
    id: str
    label: str
    path: Path
    mode: str  # "herdr" dispatch or existing CONTROL owner, optional Git publication
    control_state: Path | None = None
    control_delivery: ControlDelivery | None = None
    control_followup_source: str = ""
    control_followup_owner: str = ""
    control_job_return: ControlJobReturn | None = None
    control_reader: object | None = None

    @property
    def result_dir(self) -> Path:
        return self.path / ".orq" / "results"


@dataclass(frozen=True)
class Agent:
    id: str
    label: str
    kind: str
    args: tuple[str, ...]
    env: dict[str, str]
    projects: tuple[str, ...]

    def herdr_name(self, project_id: str) -> str:
        return f"orq-{self.id}-{project_id}"


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    public_origin: str
    allowed_logins: tuple[str, ...]
    herdr_bin: str
    herdr_socket: str
    herdr_timeout_s: float
    agent_start_timeout_ms: int
    poll_interval_s: float
    no_result_grace_s: float
    data_dir: Path
    review_allow_calls: bool = False
    prepare_tickets: bool = False
    default_tz: str = "Europe/Madrid"
    scheduler_tick_s: float = 5.0
    projects: dict[str, Project] = field(default_factory=dict)
    agents: dict[str, Agent] = field(default_factory=dict)
    inbound_sources: dict = field(default_factory=dict)
    bridges: dict = field(default_factory=dict)
    remote_git_channels: dict = field(default_factory=dict)
    remote_admin: dict = field(default_factory=dict)
    central_maintenance: dict | None = None
    max_reserved_jobs: int | None = None
    local_agent_bridge: object | None = None
    local_project_bridges: tuple = ()
    local_deployments: object | None = None
    local_services: dict = field(default_factory=dict)
    trading_sources: object | None = None
    goal_cycle_tests: dict = field(default_factory=dict)
    goal_channels: dict = field(default_factory=dict)
    individual_git_inputs: dict | None = None

    def agents_for(self, project_id: str) -> list[Agent]:
        return [a for a in self.agents.values() if project_id in a.projects]


def _req(d: dict, key: str, typ, where: str):
    if key not in d:
        raise ConfigError(f"{where}: falta '{key}'")
    v = d[key]
    if not isinstance(v, typ):
        raise ConfigError(f"{where}: '{key}' tiene un tipo no válido")
    return v


def load(path: str | Path) -> Config:
    path = Path(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.parent.parent
    srv = raw.get("server", {})
    host = _req(srv, "host", str, "server")
    if host not in ("127.0.0.1", "::1"):
        raise ConfigError("server.host debe ser loopback")
    herdr = raw.get("herdr", {})
    disp = raw.get("dispatch", {})
    max_reserved_jobs = disp.get("max_reserved_jobs")
    if max_reserved_jobs is not None and (type(max_reserved_jobs) is not int or max_reserved_jobs < 1):
        raise ConfigError("dispatch.max_reserved_jobs debe ser un entero positivo; omítelo para no limitar")
    auth = raw.get("auth", {})
    logins = tuple(_req(auth, "allowed_logins", list, "auth"))
    if not logins or not all(isinstance(x, str) and "@" in x for x in logins):
        raise ConfigError("auth.allowed_logins debe contener identidades de Tailscale")
    data_dir = Path(raw.get("storage", {}).get("data_dir", "var"))
    if not data_dir.is_absolute():
        data_dir = base / data_dir

    projects: dict[str, Project] = {}
    for p in raw.get("projects", []):
        pid = _req(p, "id", str, "projects")
        if not PROJECT_ID_RE.match(pid) or pid in projects:
            raise ConfigError(f"projects: id no válido o duplicado: {pid}")
        ppath = Path(_req(p, "path", str, f"projects.{pid}"))
        if not ppath.is_absolute() or not ppath.is_dir():
            raise ConfigError(f"projects.{pid}: la ruta debe ser absoluta y existir")
        mode = p.get("mode", "herdr")
        if mode not in ("herdr", "control"):
            raise ConfigError(f"projects.{pid}: modo desconocido")
        cstate = None
        if mode == "control":
            cstate = ppath / _req(p, "control_state", str, f"projects.{pid}")
        delivery = None
        if "control_delivery" in p:
            from .control_delivery import parse_config, DeliveryError
            if mode != "control":
                raise ConfigError(f"projects.{pid}: control_delivery exige mode=control")
            try:
                delivery = parse_config(p["control_delivery"])
            except DeliveryError as e:
                raise ConfigError(f"projects.{pid}: {e}") from None
        followup = p.get("control_followup_source", "")
        owner = p.get("control_followup_owner", "")
        for name, value in (("control_followup_source", followup), ("control_followup_owner", owner)):
            if not isinstance(value, str) or (value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value)):
                raise ConfigError(f"projects.{pid}: {name} no válido")
        job_return = None
        if "control_job_return" in p:
            from .control_job_result import parse_config as parse_job_return
            try:
                job_return = parse_job_return(p["control_job_return"], delivery)
            except ValueError as exc:
                raise ConfigError(f"projects.{pid}: {exc}") from None
            if mode != "control" or not followup or not owner:
                raise ConfigError(f"projects.{pid}: retorno por job exige origen y propietario CONTROL explícitos")
        from .control_reader import parse_config as parse_reader
        try:
            reader = parse_reader(p.get('control_reader'))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if reader and (mode != 'control' or not followup or reader.executor_id != owner):
            raise ConfigError('control_reader exige fuente y propietario CONTROL ya configurados')
        projects[pid] = Project(pid, p.get("label", pid), ppath.resolve(), mode, cstate, delivery, followup, owner, job_return, reader)

    agents: dict[str, Agent] = {}
    for a in raw.get("agents", []):
        aid = _req(a, "id", str, "agents")
        if not AGENT_ID_RE.match(aid) or aid in agents:
            raise ConfigError(f"agents: id no válido o duplicado: {aid}")
        kind = _req(a, "kind", str, f"agents.{aid}")
        if kind not in KNOWN_KINDS:
            raise ConfigError(f"agents.{aid}: kind desconocido")
        env = dict(a.get("env", {}))
        bad = set(env) - AGENT_ENV_ALLOWED
        if bad:
            raise ConfigError(f"agents.{aid}: variables de entorno no permitidas: {sorted(bad)}")
        plist = tuple(_req(a, "projects", list, f"agents.{aid}"))
        for pid in plist:
            if pid not in projects or projects[pid].mode != "herdr":
                raise ConfigError(f"agents.{aid}: proyecto no despachable: {pid}")
            if not HERDR_NAME_RE.match(f"orq-{aid}-{pid}"):
                raise ConfigError(f"agents.{aid}: nombre Herdr no válido para {pid}")
        args = tuple(str(x) for x in a.get("args", []))
        agents[aid] = Agent(aid, a.get("label", aid), kind, args, env, plist)

    from .agent_inbox import parse_source, InboundError
    inbound_sources = {}
    for item in raw.get("inbound_sources", []):
        try:
            source = parse_source(item, projects)
            if source.id in inbound_sources:
                raise InboundError("Fuente de retorno duplicada")
            inbound_sources[source.id] = source
        except InboundError as e:
            raise ConfigError(str(e)) from None

    for project in projects.values():
        if project.control_job_return:
            source = inbound_sources.get(project.control_followup_source)
            if (source is None or source.project_id != project.id or source.kind not in ("bridge", "git")
                    or not source.expected_source or not source.thread_id):
                raise ConfigError(f"projects.{project.id}: retorno por job exige fuente existente con origen e hilo explícitos")

    from .bridge_manager import parse_bridge, BridgeError
    bridges = {}
    for item in raw.get("bridges", []):
        try:
            bridge = parse_bridge(item, projects)
            if bridge.project_id in bridges:
                raise BridgeError("ERROR", "Un solo puente por proyecto")
            bridges[bridge.project_id] = bridge
        except BridgeError as e:
            raise ConfigError(str(e)) from None

    for project in projects.values():
        reader = project.control_reader
        if reader:
            bridge = bridges.get(project.id)
            source = inbound_sources.get(project.control_followup_source)
            if (bridge is None or source is None or source.project_id != project.id
                    or source.expected_source != reader.source or bridge.source != reader.source):
                raise ConfigError('control_reader exige el puente y fuente del mismo proyecto/propietario')

    from .remote_git import parse_config as parse_remote_git
    remote_git_channels = {}
    for item in raw.get("remote_git_channels", []):
        try:
            channel = parse_remote_git(item)
            if channel.project_id in bridges or channel.project_id in remote_git_channels:
                raise BridgeError("ERROR", "Un solo canal Git por proyecto")
            remote_git_channels[channel.project_id] = channel
        except (BridgeError, ValueError) as exc:
            raise ConfigError(str(exc)) from None

    sched = raw.get("scheduling", {})
    default_tz = sched.get("default_timezone", "Europe/Madrid")
    from .timing import SpecError, zone
    try:
        zone(default_tz)
    except SpecError as e:
        raise ConfigError(f"scheduling.default_timezone: {e}")
    tick_s = float(sched.get("tick_s", 5))
    if not 1 <= tick_s <= 60:
        raise ConfigError("scheduling.tick_s debe estar entre 1 y 60")

    review = raw.get("review", {})
    if type(review.get("allow_model_calls", False)) is not bool:
        raise ConfigError("review.allow_model_calls debe ser booleano")
    if type(review.get("prepare_tickets", False)) is not bool:
        raise ConfigError("review.prepare_tickets debe ser booleano")

    from .remote_admin_ssh import profiles
    try:
        remote_admin = profiles(raw.get('remote_admin', []))
        from .central_maintenance import profile as central_profile
        central_maintenance = central_profile(raw.get('central_maintenance'))
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    try:
        from .local_agent_bridge import parse_config as local_config, parse_project_configs
        local_agent_bridge = local_config(raw.get('local_agent_bridge'), base)
        local_project_bridges = parse_project_configs(raw.get('local_project_bridges', []), base, local_agent_bridge)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    if any(key in raw for key in ("trading_sources", "local_deployments", "local_services")):
        raise ConfigError("Esta distribución no admite las recetas específicas de una instalación.")

    from .goal_cycles import profiles as cycle_profiles
    from .goal_git import channels as goal_channels
    from .remote_git import individual_file_profile
    try:
        individual_git_inputs = individual_file_profile(raw.get("individual_git_inputs"))
        cycle_tests = cycle_profiles(raw.get("goal_cycle_tests", []))
    except ValueError as exc: raise ConfigError(str(exc)) from None
    return Config(
        goal_cycle_tests=cycle_tests,
        individual_git_inputs=individual_git_inputs,
        goal_channels=goal_channels(raw.get('goal_channels',[])),
        local_agent_bridge=local_agent_bridge,
        local_project_bridges=local_project_bridges,
        max_reserved_jobs=max_reserved_jobs,
        remote_admin=remote_admin,
        central_maintenance=central_maintenance,
        review_allow_calls=review.get("allow_model_calls", False),
        prepare_tickets=review.get("prepare_tickets", False),
        default_tz=default_tz,
        scheduler_tick_s=tick_s,
        host=host,
        port=int(_req(srv, "port", int, "server")),
        allowed_hosts=tuple(_req(srv, "allowed_hosts", list, "server")),
        public_origin=_req(srv, "public_origin", str, "server"),
        allowed_logins=logins,
        herdr_bin=herdr.get("bin", "herdr"),
        herdr_socket=herdr.get("socket", str(Path.home() / ".config/herdr/herdr.sock")),
        herdr_timeout_s=float(herdr.get("command_timeout_s", 30)),
        agent_start_timeout_ms=int(herdr.get("agent_start_timeout_ms", 60000)),
        poll_interval_s=float(disp.get("poll_interval_s", 2)),
        no_result_grace_s=float(disp.get("no_result_grace_s", 90)),
        data_dir=data_dir,
        projects=projects,
        agents=agents,
        inbound_sources=inbound_sources,
        bridges=bridges,
        remote_git_channels=remote_git_channels,
    )
