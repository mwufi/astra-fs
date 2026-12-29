"""Single-authority model of file identity over immutable namespace roots."""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Identity:
    workspace: str
    birth: int


@dataclass(frozen=True)
class File:
    identity: Identity
    revision: int
    data: bytes


@dataclass(frozen=True)
class Root:
    workspace: str
    serial: int = 0
    entries: tuple[tuple[str, File], ...] = ()

    @property
    def token(self):
        return self.workspace, self.serial


@dataclass(frozen=True)
class Draft:
    target: Identity
    revision: int
    data: bytes


class Conflict(Exception):
    def __init__(self, draft):
        super().__init__("target removed or revision changed")
        self.draft = draft


class StaleNamespace(Exception):
    """Re-evaluate the name operation against a fresh root."""


class Volume:
    """One serialized authority and its volatile open file table."""

    def __init__(self, root):
        self.root = root
        self.handles = {}
        self.detached = {}

    def _commit(self, names):
        linked = {file.identity for file in names.values()}
        unlinked = set(self.handles.values()) - linked
        for _, file in self.root.entries:
            if file.identity in unlinked:
                self.detached[file.identity] = file.data
        self.root = Root(self.root.workspace, self.root.serial + 1, tuple(sorted(names.items())))

    def _names(self, expected):
        if expected is not None and expected != self.root.token:
            raise StaleNamespace()
        return dict(self.root.entries)

    def create(self, name, data, *, expected=None):
        names = self._names(expected)
        if name in names:
            raise FileExistsError(name)
        serial = self.root.serial + 1
        names[name] = File(Identity(self.root.workspace, serial), serial, bytes(data))
        self._commit(names)

    def unlink(self, name, *, expected=None):
        names = self._names(expected)
        del names[name]
        self._commit(names)

    def rename(self, old, new, *, expected=None):
        names = self._names(expected)
        file = names.pop(old)
        if old != new:
            names[new] = file
            self._commit(names)

    def open(self, name):
        handle = object()
        self.handles[handle] = dict(self.root.entries)[name].identity
        return handle

    def close(self, handle):
        identity = self.handles.pop(handle)
        if identity not in self.handles.values():
            self.detached.pop(identity, None)

    def _find(self, identity):
        return next((f for _, f in self.root.entries if f.identity == identity), None)

    def read(self, handle):
        identity = self.handles[handle]
        if identity in self.detached:
            return self.detached[identity]
        return self._find(identity).data

    def write(self, handle, data):
        identity = self.handles[handle]
        if identity in self.detached:
            self.detached[identity] = bytes(data)
        else:
            self.reconnect(self.draft(handle, data))

    def draft(self, handle, data):
        file = self._find(self.handles[handle])
        if file is None:
            raise FileNotFoundError("unlinked file has no publication target")
        return Draft(file.identity, file.revision, bytes(data))

    def reconnect(self, draft):
        # Resolve against the latest immutable root in the same atomic step
        # as publication. A successful rename follows the object, even if the
        # original path has since been reused.
        names = dict(self.root.entries)
        for name, file in names.items():
            if file.identity == draft.target and file.revision == draft.revision:
                names[name] = replace(file, revision=self.root.serial + 1, data=bytes(draft.data))
                self._commit(names)
                return
        raise Conflict(draft)
