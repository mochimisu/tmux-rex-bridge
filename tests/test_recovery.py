"""Crashes, conflicting triggers and stale state at the RPC boundaries."""

import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tmux_rex.backends import Source, Unavailable, Window
from tmux_rex.controller import Controller


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict("os.environ", {"TRB_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.config = SimpleNamespace(label="tmux")
        self.controller = Controller(self.config)
        self.addCleanup(self.controller.registry.close)
        self.controller.sid = "session:test"
        self.controller.src = Source("$0", "g", "0")
        self.window = Window("@0", "key", "shell")

    async def test_retry_uses_creation_receipt(self):
        controller = self.controller
        link = controller.links["key"] = {"wid": "@0"}
        with patch("tmux_rex.backends.rex_window", side_effect=Unavailable("lost reply")) as create:
            with self.assertRaises(Unavailable):
                await controller.add_rex(self.window, link, {})
            op = create.call_args.args[-1]
        registry = controller.registry
        registry.close()
        replacement = Controller(self.config)
        self.addCleanup(replacement.registry.close)
        replacement.sid = controller.sid
        link = replacement.links["key"]
        self.assertEqual(link["opening"], op)
        with patch("tmux_rex.backends.rex_window") as create:
            await replacement.add_rex(self.window, link, {"block:aa": {"label": "trb-" + op}})
            create.assert_not_called()
        self.assertEqual(link["block"], "block:aa")
        self.assertNotIn("opening", link)

    def event(self, event_type, **payload):
        self.controller.rex_event(
            {
                "type": "session_event",
                "payload": {
                    "session_id": self.controller.sid,
                    "event": {"type": event_type, "payload": payload},
                },
            }
        )

    def test_close_intent_survives_restart_but_exit_is_not_a_request(self):
        ctl = self.controller
        ctl.links["key"] = {"block": "block:aa"}
        self.event("block_event", block_id="block:aa", name="child_exited")
        self.event("block_closed", block_id="block:aa")
        self.assertNotIn("closing", ctl.links["key"])
        self.event("block_closed", block_id="block:aa", reason="exit")
        self.assertNotIn("closing", ctl.links["key"])
        self.event("block_closed", block_id="block:aa", reason="request")
        saved = json.loads(ctl.registry.path.read_bytes())
        self.assertTrue(saved["links"]["key"]["closing"])

    async def test_unbound_preserves_shell_but_never_duplicates_a_direct_relay(self):
        ctl = self.controller
        link = ctl.links["key"] = {"wid": "@0", "block": "block:aa"}
        placed = {"placement": "placed"}
        with patch("tmux_rex.backends.block_info") as info:
            await ctl.check_unbound(link, placed)
            info.assert_not_called()
            ctl.unbound["block:aa"] = time.monotonic() - 60
            info.return_value = {"child": {"name": "python3"}}
            await ctl.check_unbound(link, placed)
            self.assertIn("block", link)
            info.return_value = {"child": {"name": "bash"}}
            await ctl.check_unbound(link, placed)
        self.assertNotIn("block", link)
        self.assertEqual(ctl.status()["independent_shells"], ["block:aa"])
        self.assertEqual(await ctl.join({"block": "block:aa"}), {"action": "skip"})

    async def test_rex_join_retry_finds_window_after_lost_reply(self):
        ctl = self.controller
        ctl.ready = True
        ctl.state["host"] = "here"
        request = {"block": "block:bb"}
        result = {"blocks": [{"block_id": "block:bb", "host_id": "here"}]}
        with (
            patch("tmux_rex.controller.api", return_value=result),
            patch(
                "tmux_rex.backends.create_window", side_effect=Unavailable("lost reply")
            ) as create,
        ):
            with self.assertRaises(Unavailable):
                await ctl.join(request)
            key = next(iter(ctl.links))
            with patch("tmux_rex.backends.windows", return_value={key: self.window}):
                rebound = await ctl.join(request)
            create.assert_awaited_once()
        self.assertEqual(rebound["action"], "bind")
        self.assertEqual(ctl.links[key]["wid"], "@0")
        self.assertEqual(rebound["key"], key)

    async def test_rex_join_retry_before_window_was_created(self):
        ctl = self.controller
        ctl.ready = True
        ctl.state["host"] = "here"
        ctl.links["key"] = {"block": "block:bb", "from_shell": True}
        result = {"blocks": [{"block_id": "block:bb", "host_id": "here"}]}
        with (
            patch("tmux_rex.controller.api", return_value=result),
            patch("tmux_rex.backends.windows", return_value={}),
            patch("tmux_rex.backends.create_window", return_value=self.window) as create,
        ):
            rebound = await ctl.join({"block": "block:bb"})
            create.assert_awaited_once()
        self.assertEqual(rebound["action"], "bind")
        self.assertEqual(rebound["key"], "key")
        self.assertEqual(ctl.links["key"]["wid"], "@0")

    async def test_detached_block_survives_undo_interval(self):
        ctl = self.controller
        ctl.links["key"] = {"block": "block:aa"}
        blocks = {"block:aa": {"placement": "detached"}}
        with (
            patch.object(ctl, "ensure_source", return_value=ctl.src),
            patch.object(ctl, "ensure_rex"),
            patch.object(ctl, "update_visibility"),
            patch("tmux_rex.backends.windows", return_value={"key": self.window}),
            patch("tmux_rex.backends.snapshot", return_value=({"windows": []}, blocks)),
            patch("tmux_rex.backends.archive") as archive,
            patch.object(ctl, "add_rex") as create,
        ):
            await ctl.reconcile()
            archive.assert_not_called()
            create.assert_not_called()
        self.assertEqual(ctl.links["key"]["block"], "block:aa")

    async def test_close_during_snapshot_is_not_lost(self):
        ctl = self.controller
        ctl.links["key"] = {"block": "block:aa"}
        ctl.links["other"] = {"block": "block:bb"}
        blocks = {"block:aa": {"placement": "detached"}, "block:bb": {"placement": "detached"}}

        async def snapshot(sid):
            stale = blocks.copy()
            if "block:aa" in blocks:
                self.event("block_closed", block_id="block:aa", reason="request")
                del blocks["block:aa"]
            return {"windows": []}, stale

        with (
            patch.object(ctl, "ensure_source", return_value=ctl.src),
            patch.object(ctl, "ensure_rex"),
            patch.object(ctl, "update_visibility"),
            patch(
                "tmux_rex.backends.windows",
                side_effect=lambda _: {"key": self.window, "other": Window("@1", "other", "two")},
            ),
            patch("tmux_rex.backends.snapshot", side_effect=snapshot),
            patch("tmux_rex.backends.archive") as archive,
        ):
            await ctl.reconcile()
            archive.assert_not_called()
            self.assertTrue(ctl.links["key"]["closing"])
            await ctl.reconcile()
            archive.assert_awaited_once()
        self.assertNotIn("key", ctl.links)
