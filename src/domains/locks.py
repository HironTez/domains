"""The lock: a domain's port range, host allocations and device allocations, fixed on this machine.

Domain sessions can edit decl/domain.toml. What keeps domains apart must not follow such an edit:
the port range (which loopback ports a domain's sessions reach and its services publish), the
identity a domain has on another host (a UID, a remote account) and on a device (an Android user).
So each value is validated against the other domains once, when first needed, and stored in
data/state/lock.json, which sessions can't reach. `domain relock DOMAIN --yes` (on this machine)
adopts changed values.
"""
from . import hosts as hostmod
from .model import PORT_BOUNDS, all_domains, state_of
from .util import Fail

KEYS = ('ports', 'hosts', 'devices')


def _declared(dom):
    conf = dom.config
    ports = conf.get('ports')
    return {'ports': ports, 'hosts': dict(conf.get('hosts', {})), 'devices': dict(conf.get('devices', {}))}


def _others(dom):
    """(domain, lock) of every other domain with a lock: read from data/state directly, so another
    domain's declarations (its sessions write them) never stop this one's validation. A lock that
    can't be read is a Fail: nothing is validated against an unknown lock."""
    for other in all_domains():
        if other == dom.name:
            continue
        lock = state_of(other, 'lock')
        if lock:
            yield other, lock


def validate_ports(dom, ports):
    if ports is None:
        return None
    low, high = PORT_BOUNDS
    if (not isinstance(ports, list) or len(ports) != 2 or not all(isinstance(p, int) for p in ports)
            or not low <= ports[0] <= ports[1] <= high):
        raise Fail(f'{dom.name}: ports must be [LOW, HIGH] within {low}-{high}')
    for other, lock in _others(dom):
        theirs = lock.get('ports')
        if theirs and not (ports[1] < theirs[0] or ports[0] > theirs[1]):
            raise Fail(f'{dom.name}: ports {ports[0]}-{ports[1]} overlap with domain {other}')
    return list(ports)


def validate_host(dom, name, alloc):
    host = hostmod.get(name)
    if not isinstance(alloc, dict):
        raise Fail(f'{dom.name}: [hosts.{name}] must be a table')
    alloc = host.kind.validate_allocation(dom, host, dict(alloc))
    for other, lock in _others(dom):
        theirs = lock.get('hosts', {}).get(name)
        if theirs:
            clash = host.kind.clash(alloc, theirs)
            if clash:
                raise Fail(f'{dom.name}: [hosts.{name}] {clash} already belongs to domain {other}')
    return alloc


def validate_device(dom, name, alloc):
    host = hostmod.get(name)
    if host.devices is None:
        raise Fail(f'{dom.name}: [devices.{name}]: host {name} ({host.kind.name}) is not a device')
    alloc = host.devices.validate_allocation(dom, host, dict(alloc or {}))
    for other, lock in _others(dom):
        theirs = lock.get('devices', {}).get(name)
        if theirs:
            clash = host.devices.clash(alloc, theirs)
            if clash:
                raise Fail(f'{dom.name}: [devices.{name}] {clash} already belongs to domain {other}')
    return alloc


def lock(dom):
    """The locked values; declared values not locked yet are validated and added now."""
    current = dom.state('lock')
    declared = _declared(dom)
    changed = False
    if 'ports' not in current and declared['ports'] is not None:
        current['ports'] = validate_ports(dom, declared['ports'])
        changed = True
    for key, check in (('hosts', validate_host), ('devices', validate_device)):
        for name, alloc in declared[key].items():
            if name not in current.get(key, {}):
                current.setdefault(key, {})[name] = check(dom, name, alloc)
                changed = True
    if changed:
        dom.save_state('lock', current)
    return current


def relock(dom):
    """Take every value from domain.toml as the new lock (admin, on this machine)."""
    declared = _declared(dom)
    new = {'ports': validate_ports(dom, declared['ports']),
           'hosts': {n: validate_host(dom, n, a) for n, a in declared['hosts'].items()},
           'devices': {n: validate_device(dom, n, a) for n, a in declared['devices'].items()}}
    old = dom.state('lock')
    for name, alloc in old.get('hosts', {}).items():
        if name in new['hosts']:
            reason = hostmod.get(name).kind.relock_refusal(old['hosts'][name], new['hosts'][name])
            if reason:
                raise Fail(f'{dom.name}: [hosts.{name}]: {reason}')
    if new['ports'] is None:
        new.pop('ports')
    dom.save_state('lock', new)
    return old, new


def drift(dom):
    """Declared values that differ from the locked ones (they are ignored until relocked)."""
    current = dom.state('lock')
    declared = _declared(dom)
    found = []
    if declared['ports'] is not None and current.get('ports') not in (None, declared['ports']):
        found.append('ports')
    for key in ('hosts', 'devices'):
        for name, alloc in declared[key].items():
            locked = current.get(key, {}).get(name)
            if locked is not None and any(locked.get(k) != v for k, v in alloc.items()):
                found.append(f'{key}.{name}')
    return found
