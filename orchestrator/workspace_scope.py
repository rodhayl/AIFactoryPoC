"""Read-only catalog of local configuration and exact authorized remote bindings.

Remote identities remain machine/project/agent/thread tuples. Displaying one never
creates a local checkout, starts an agent, probes a bridge or changes its authority.
"""
from collections import Counter

from .remote_web import observed_capabilities


def catalog(cfg, machines=()):
    projects = {p.id: {"id": p.id, "label": p.label, "mode": p.mode, "path": p.path,
                       "machines": []} for p in cfg.projects.values()}
    agents = {a.id: {"id": a.id, "label": a.label} for a in cfg.agents.values()}
    remote = []
    for machine in machines:
        # Scope and verified capabilities are both required. Disabled registrations
        # remain visible at /machines, but cannot authorize a priority mutation.
        observed = []
        for project in observed_capabilities(machine):
            pid = project["project_id"]
            for agent in project["agents"]:
                aid, thread = agent["agent_id"], agent["thread_id"]
                if (aid in machine["agents"].get(pid, []) and thread
                        and agent["dispatch_enabled"] and "dispatch" in agent["operations"]):
                    observed.append((pid, aid, thread, agent["backend"]))
        counts = Counter((p, a, t) for p, a, t, _ in observed)
        for pid, aid, thread, backend in observed:
            if counts[pid, aid, thread] != 1:
                continue  # ambiguous identity is not an available destination
            project = projects.setdefault(pid, {"id": pid, "label": pid, "mode": "remote_machine",
                                                 "path": None, "machines": []})
            if not any(m["id"] == machine["id"] for m in project["machines"]):
                project["machines"].append({"id": machine["id"], "label": machine["label"]})
            agents.setdefault(aid, {"id": aid, "label": aid})
            remote.append({"machine_id": machine["id"], "machine_label": machine["label"],
                           "project_id": pid, "agent_id": aid, "thread_id": thread,
                           "backend": backend, "status": machine["status"],
                           "priority_allowed": machine["status"] in {"ready", "probed", "paused"}})
    return {"scope_projects": list(projects.values()), "scope_agents": list(agents.values()),
            "remote_agents": remote}


def priority_allowed(cfg, project_id, agent_id, target, remote_agents=()):
    if not isinstance(target, dict):
        return False
    if target.get("mode") == "remote_machine":
        return (target.get("project_id") == project_id and target.get("agent_id") == agent_id
                and any(row["priority_allowed"] and
                        (row["machine_id"], row["project_id"], row["agent_id"], row["thread_id"]) ==
                        (target.get("machine_id"), project_id, agent_id, target.get("thread_id"))
                        for row in remote_agents))
    project = cfg.projects.get(project_id)
    return bool(project and project.mode == "herdr")
