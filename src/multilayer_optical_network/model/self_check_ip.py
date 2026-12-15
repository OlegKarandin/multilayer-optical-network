"""Self-check rules that need the IP layer. See ``self_check.py``."""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Iterator, List, Tuple

from .self_check import BrokenRule, Rule

if TYPE_CHECKING:
    from .network import NetworkModel


def ip_rules(model: "NetworkModel") -> Iterator[BrokenRule]:
    yield from _ip_links(model)
    yield from _service_paths(model)


def _ip_links(model: "NetworkModel") -> Iterator[BrokenRule]:
    for link in model._ip_links.values():
        lp = model._lightpaths.get(link.lightpath_id)
        if lp is None:
            yield BrokenRule(Rule.IP_LINK_WITHOUT_LIGHTPATH, link.id,
                             {"lightpath_id": link.lightpath_id})
            continue
        routers = {model._routers[link.a_router].site, model._routers[link.z_router].site}
        ends = {model._oms[lp.oms_sequence[0]].src_node_id,
                model._oms[lp.oms_sequence[-1]].dst_node_id} if lp.oms_sequence else set()
        if routers != ends:
            yield BrokenRule(Rule.IP_LINK_SITES, link.id, {
                "router_sites": tuple(sorted(routers)), "lightpath_id": lp.id,
                "lightpath_ends": tuple(sorted(ends))})


def _walk(model: "NetworkModel", start: str,
          path: Iterable[str]) -> Tuple[List[Tuple[str, bool]], str]:
    """Follow IP links from router *start*: each link with whether it is crossed from its
    a_router to its z_router, and the router reached. Stops early at a removed link, or
    one that does not touch the router reached so far."""
    crossed: List[Tuple[str, bool]] = []
    at = start
    for link_id in path:
        link = model._ip_links.get(link_id)
        if link is None or at not in (link.a_router, link.z_router):
            break
        forward = at == link.a_router
        crossed.append((link_id, forward))
        at = link.z_router if forward else link.a_router
    return crossed, at


def _service_paths(model: "NetworkModel") -> Iterator[BrokenRule]:
    """A path whose links all exist connects the service's two routers. A path naming a
    removed link is legal (see ``remove_ip_link``)."""
    for svc in model._services.values():
        for which, path in (("working", svc.working_path),
                            ("protection", svc.protection_path)):
            if not path or any(link_id not in model._ip_links for link_id in path):
                continue
            crossed, reached = _walk(model, svc.src_router, path)
            if len(crossed) < len(path) or reached != svc.dst_router:
                yield BrokenRule(Rule.SERVICE_PATH, svc.id, {
                    "which": which, "path": path, "reached": reached,
                    "dst_router": svc.dst_router})
