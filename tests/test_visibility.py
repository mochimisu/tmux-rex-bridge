import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tmux_rex.common import Registry, tmux_env
from tmux_rex.visibility import Visibility, visible


def tab(*ids):
    return {"layers": [{"kind": "tiled", "blocks": [{"block_id": i} for i in ids]}]}


class VisibilityTest(unittest.TestCase):
    def setUp(self):
        self.view = Visibility()
        self.layout = {"windows": [tab("a", "b"), tab("c")]}
        self.phone = {"client_id": "p", "info": {"kind": "app"}}
        self.view.update_apps([self.phone])

    def test_split_zoom_blur_and_reconnect(self):
        self.view.report("b", "client-focus-in")
        self.assertEqual(self.view.targets(self.layout), {"a", "b"})
        self.layout["windows"][0]["tiled_zoomed_block_id"] = "a"
        self.assertEqual(self.view.targets(self.layout), {"a"})
        self.view.report("b", "client-focus-out")
        self.assertFalse(self.view.targets(self.layout))
        self.view.resize("p", "c")
        self.assertEqual(self.view.targets(self.layout), {"c"})
        self.view.update_apps([{**self.phone, "connection_state": "lost"}])
        self.assertFalse(self.view.targets(self.layout))
        self.view.update_apps([self.phone])
        self.assertFalse(self.view.targets(self.layout))

    def test_focus_precedes_background_resize(self):
        self.view.report("a", "client-focus-in")
        self.view.resize("p", "c", 200)
        self.assertEqual(self.view.targets(self.layout), {"a", "b"})

    def test_late_sizes_and_non_app_clients(self):
        self.view.update_apps([self.phone, {"client_id": "cli", "info": {"kind": "cli"}}])
        self.view.requested("c", [{"client_id": "p", "updated_at": "2026-01-02T00:00:00Z"}])
        self.view.requested("a", [{"client_id": "p", "updated_at": "2026-01-01T00:00:00Z"}])
        self.view.resize("cli", "a")
        self.assertEqual(self.view.targets(self.layout), {"c"})
        self.assertFalse(visible(self.layout, "missing"))

    def test_two_clients(self):
        self.view.update_apps([self.phone, {**self.phone, "client_id": "mac"}])
        self.view.resize("p", "a")
        self.view.resize("mac", "c")
        self.view.report("c", "client-focus-in")
        self.view.report("a", "client-focus-in")
        self.assertEqual(self.view.targets(self.layout), {"a", "b", "c"})
        self.view.update_apps([self.phone])
        self.assertEqual(self.view.targets(self.layout), {"a", "b"})

    def test_audit_cannot_restore_a_blurred_client(self):
        with patch("tmux_rex.visibility.time.time", return_value=100):
            self.view.resize("p", "a", 50)
            self.view.report("a", "client-focus-in")
            self.view.resize("p", "c", 90)
            self.view.report("a", "client-focus-out")
        self.view.resize("p", "a", 50)
        self.view.resize("p", "c", 90)
        self.assertFalse(self.view.targets(self.layout))
        self.view.resize("p", "c", 101)
        self.assertEqual(self.view.targets(self.layout), {"c"})

    def test_late_blur_does_not_drop_a_new_focus(self):
        self.view.report("a", "client-focus-in")
        self.view.report("c", "client-focus-in")
        self.view.report("a", "client-focus-out")
        self.assertEqual(self.view.targets(self.layout), {"c"})
        self.view.disconnect("p")
        self.view.update_apps([self.phone])
        self.assertFalse(self.view.targets(self.layout))

    def test_background_siblings_cannot_replace_a_different_hint(self):
        self.view.report("a", "client-focus-in", self.layout)
        self.view.report("a", "client-focus-out", self.layout)
        self.view.resize("p", "c")
        self.view.report("a", "client-active", self.layout)
        self.view.resize("p", "b")
        self.view.report("a", "client-focus-out", self.layout)
        self.assertEqual(self.view.targets(self.layout), {"c"})
        self.view.report("b", "client-focus-in", self.layout)
        self.assertEqual(self.view.targets(self.layout), {"a", "b"})

    def test_late_blur_still_suppresses_background_activity(self):
        for block, event in (("a", "in"), ("c", "in"), ("a", "out"), ("c", "out")):
            self.view.report(block, "client-focus-" + event, self.layout)
        self.view.resize("p", "a")
        self.assertFalse(self.view.targets(self.layout))


class RegistryTest(unittest.TestCase):
    def test_server_environment_matches_the_user_socket(self):
        base = {"XDG_RUNTIME_DIR": "/run/fixture", "REX_BLOCK": "block:aa", "TMUX": "nested"}
        with patch.dict("os.environ", base, clear=True):
            self.assertEqual(tmux_env(), {"XDG_RUNTIME_DIR": "/run/fixture"})
        with patch.dict("os.environ", {**base, "TRB_SECURE_SOCKET": "true"}, clear=True):
            self.assertEqual(tmux_env()["TMUX_TMPDIR"], "/run/fixture")
            with patch.dict("os.environ", {"TMUX_TMPDIR": "/other"}):
                self.assertEqual(tmux_env()["TMUX_TMPDIR"], "/other")

    def test_bad_registry_is_never_replaced_or_left_locked(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"TRB_STATE_DIR": tmp}):
            path = Path(tmp) / "registry.json"
            for data in [
                b"{",
                b"[]",
                b'{"version":1}',
                b'{"version":2,"owner":"ok","links":{"k":0}}',
            ]:
                path.write_bytes(data)
                with self.assertRaises((RuntimeError, ValueError)) as raised:
                    Registry()
                self.assertNotIn("Another bridge", str(raised.exception))
                self.assertEqual(path.read_bytes(), data)

    def test_single_writer_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"TRB_STATE_DIR": tmp}):
            first = Registry()
            try:
                with self.assertRaises(RuntimeError):
                    Registry()
                first.data["links"]["key"] = {"opening": "in-flight"}
                first.save()
                before = first.path.stat()
                first.save_if_changed()
                self.assertEqual(first.path.stat().st_ino, before.st_ino)
            finally:
                first.close()
            next_writer = Registry()
            try:
                self.assertEqual(next_writer.data, first.data)
                self.assertEqual(next_writer.path.stat().st_mode & 0o077, 0)
            finally:
                next_writer.close()

    def test_refuse_shared_state(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"TRB_STATE_DIR": tmp}):
            Path(tmp).chmod(0o755)
            with self.assertRaises(RuntimeError):
                Registry()
