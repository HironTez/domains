"""Platform interfaces: storage (snapshots), container engine, service manager.

Each has one implementation today (Btrfs or plain directories, Podman, systemd user units).
The rest of the tool only talks to these objects, so another platform is a new class here.
"""
from .engine import engine, podman
from .services import Unit, manager
from .storage import storage

__all__ = ['engine', 'podman', 'storage', 'manager', 'Unit']
