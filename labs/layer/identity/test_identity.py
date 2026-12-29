"""Run directly with python3 -IB labs/layer/identity/test_identity.py -v."""

from copy import deepcopy
from pathlib import Path
import random
import sys
import unittest

if __package__:
    from .model import Conflict, Root, StaleNamespace, Volume
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from model import Conflict, Root, StaleNamespace, Volume


class Node:
    """Reference filesystem uses shared mutable objects and direct references."""

    def __init__(self, data):
        self.write(data)

    def write(self, data):
        self.data = data
        self.version = object()


class IdentityTests(unittest.TestCase):
    def test_open_overwrite_and_recreate(self):
        v = Volume(Root("alpha"))
        v.create("a", b"x")
        v.create("b", b"x")
        a, b, other = v.open("a"), v.open("b"), v.open("b")
        self.assertIsNot(b, other)
        self.assertNotEqual(v.handles[a], v.handles[b])
        v.rename("a", "b")
        moved = v.open("b")
        v.write(a, b"moved")
        self.assertEqual(v.read(moved), b"moved")
        before = v.root
        v.write(b, b"private")
        self.assertIs(v.root, before)
        v.close(b)
        self.assertEqual(v.read(other), b"private")
        self.assertEqual(v.read(moved), b"moved")
        with self.assertRaises(KeyError):
            v.write(b, b"closed")
        v.close(other)
        self.assertFalse(v.detached)
        v.unlink("b")
        v.create("b", b"moved")
        v.write(moved, b"unlinked")
        self.assertEqual(v.read(a), b"unlinked")
        self.assertEqual(v.read(v.open("b")), b"moved")
        with self.assertRaises(FileNotFoundError):
            v.draft(a, b"cannot publish")

    def test_reconnect_follows_rename_and_preserves_competing_draft(self):
        server = Volume(Root("alpha"))
        server.create("a", b"x")
        client = Volume(server.root)
        one = client.draft(client.open("a"), b"x")
        two = client.draft(client.open("a"), b"local")
        server.rename("a", "b")
        server.create("a", b"x")
        before = dict(server.root.entries)["b"]
        server.reconnect(one)  # A same-byte save still consumes the revision.
        after = dict(server.root.entries)["b"]
        self.assertEqual((before.identity, before.data), (after.identity, after.data))
        self.assertNotEqual(before.revision, after.revision)
        saved = server.root
        with self.assertRaises(Conflict) as conflict:
            server.reconnect(two)
        self.assertIs(server.root, saved)
        self.assertIs(conflict.exception.draft, two)
        server.create("recovered", two.data)
        self.assertEqual(server.read(server.open("recovered")), b"local")
        self.assertEqual(client.root.serial, 1)

    def test_stale_name_operations_and_overwritten_drafts_cannot_target_replacements(self):
        v = Volume(Root("alpha"))
        empty = v.root.token
        v.create("a", b"x", expected=empty)
        v.create("b", b"x")
        old = v.root.token
        displaced = v.draft(v.open("b"), b"stale")
        v.rename("a", "b", expected=old)
        v.create("a", b"x")
        current = v.root
        with self.assertRaises(StaleNamespace):
            v.unlink("a", expected=old)
        with self.assertRaises(StaleNamespace):
            v.rename("a", "b", expected=old)
        with self.assertRaises(StaleNamespace):
            v.create("c", b"x", expected=empty)
        with self.assertRaises(Conflict):
            v.reconnect(displaced)
        self.assertIs(v.root, current)

    def test_empty_restart_and_foreign_workspace_cannot_rebind(self):
        v = Volume(Root("alpha"))
        v.create("a", b"x")
        handle = v.open("a")
        draft = v.draft(handle, b"local")
        v.unlink("a")
        for root in (deepcopy(v.root), Root("beta")):
            restarted = Volume(root)
            restarted.create("a", b"x")
            self.assertNotEqual(draft.target, restarted.handles[restarted.open("a")])
            with self.assertRaises(KeyError):
                restarted.read(handle)
            with self.assertRaises(Conflict):
                restarted.reconnect(deepcopy(draft))

    def trace(self, seed, retain):
        rng = random.Random(seed)
        pick = rng.choice
        fs = Volume(Root("alpha"))
        names, opened, pending, snapshots = {}, {}, [], []
        births, revisions = {}, {}
        for step in range(200):
            free = sorted(set("abc") - names.keys())
            linked = [h for h, node in opened.items() if node in names.values()]
            choices = ["restart"]
            if free:
                choices += ["create"] * 3
            if names:
                choices += ["unlink", "rename", "rename", "open", "open"]
            if opened:
                choices += ["write", "close"]
            if linked:
                choices += ["draft"] * 2
            if pending:
                choices += ["reconnect"] * 2
            op, data = pick(choices), pick([b"x", b"y"])
            old = fs.root
            public = op in ("create", "unlink")
            if op == "create":
                name = pick(free)
                names[name] = Node(data)
                fs.create(name, data)
            elif op == "unlink":
                name = pick(list(names))
                del names[name]
                fs.unlink(name)
            elif op == "rename":
                src, dst = pick(list(names)), pick("abc")
                public = src != dst
                names[dst] = names.pop(src)
                fs.rename(src, dst)
            elif op == "open":
                name = pick(list(names))
                handle = fs.open(name)
                self.assertNotIn(handle, opened)
                opened[handle] = names[name]
            elif op == "close":
                handle = pick(list(opened))
                del opened[handle]
                fs.close(handle)
            elif op == "write":
                handle = pick(list(opened))
                public = handle in linked
                opened[handle].write(data)
                fs.write(handle, data)
            elif op == "draft":
                handle = pick(linked)
                node = opened[handle]
                pending.append((node, node.version, data, fs.draft(handle, data)))
            elif op == "reconnect":
                node, version, original, draft = pending.pop(rng.randrange(len(pending)))
                public = node in names.values() and node.version is version
                if public:
                    fs.reconnect(draft)
                    node.write(original)
                else:
                    with self.assertRaises(Conflict) as exc:
                        fs.reconnect(draft)
                    self.assertIs(exc.exception.draft, draft)
                    self.assertEqual(exc.exception.draft.data, original)
            else:
                fs = Volume(deepcopy(old))
                opened.clear()

            self.assertEqual(fs.root.serial, old.serial + int(public), (step, op))
            actual = dict(fs.root.entries)
            self.assertEqual(actual.keys(), names.keys())
            for name, node in names.items():
                file = actual[name]
                self.assertEqual(file.data, node.data)
                self.assertEqual(births.setdefault(node, file.identity), file.identity)
                self.assertEqual(revisions.setdefault(node.version, file.revision), file.revision)
            self.assertEqual(len(births), len(set(births.values())))
            self.assertEqual(len(revisions), len(set(revisions.values())))
            absent = {births[n] for n in opened.values() if n not in names.values()}
            self.assertEqual(set(fs.detached), absent)
            for handle, node in opened.items():
                self.assertEqual((fs.handles[handle], fs.read(handle)), (births[node], node.data))
            if retain and public:
                snapshots.append((old, deepcopy(old)))
        for saved, expected in snapshots:
            self.assertEqual(saved, expected)
        return fs.root

    def test_reference_with_and_without_retained_history(self):
        for seed in range(16):
            with self.subTest(seed=seed):
                self.assertEqual(self.trace(seed, False), self.trace(seed, True))


if __name__ == "__main__":
    unittest.main()
