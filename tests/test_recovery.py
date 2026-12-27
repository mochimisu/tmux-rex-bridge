"""Crashes, conflicting triggers and stale state at the RPC boundaries."""

import asyncio
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tmux_rex.backends import Source, Unavailable, Window, block_sessions
from tmux_rex.bindings import Action, plan
from tmux_rex.controller import Controller
from tmux_rex.relay import attach_argv, request_view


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

    def test_health_reports_stream_and_recovery_failures_without_stopping_joins(self):
        ctl = self.controller
        ctl.ready = True
        ctl.streams = {"tmux", "rex"}
        self.assertTrue(ctl.status()["healthy"])
        for stream in ("tmux", "rex"):
            ctl.streams.remove(stream)
            self.assertFalse(ctl.status()["healthy"])
            self.assertTrue(ctl.status()["ready"])
            ctl.streams.add(stream)
        ctl.recovery_error = "cannot read windows"
        self.assertFalse(ctl.status()["healthy"])
        self.assertTrue(ctl.status()["ready"])
        ctl.recovery_error = None
        self.assertTrue(ctl.status()["healthy"])

    async def test_restored_shell_waits_for_stale_native_view_to_retire(self):
        ctl = self.controller
        ctl.ready = True
        ctl.links["key"] = {"wid": "@0", "block": "block:abcd"}
        ctl.native.views["block:abcd"] = object()
        self.assertFalse(ctl.status()["healthy"])
        ctl.dirty.clear()
        self.assertEqual(
            await ctl.join({"block": "block:abcd", "protocol": 3, "key": None}),
            {"action": "retry"},
        )
        self.assertTrue(ctl.dirty.is_set())

    async def test_shell_waits_for_compatible_watcher_after_legacy_claim(self):
        key = "c" * 32
        old = {"action": "bind", "key": key, "source": "$0", "wid": "@0"}
        new = {**old, "view": "rx-0123456789", "guard": 443}
        with (
            patch("tmux_rex.relay.register", side_effect=[old, OSError(), new]) as register,
            patch("tmux_rex.relay.asyncio.sleep"),
        ):
            self.assertEqual(await request_view("block:abc", None, "/dev/pts/12", 333), new)
            self.assertEqual(register.call_args.args[0]["key"], key)
        with (
            patch("tmux_rex.relay.register", side_effect=[old, {**new, "key": "a" * 32}]),
            patch("tmux_rex.relay.asyncio.sleep"),
        ):
            self.assertEqual(
                await request_view("block:abc", None, "/dev/pts/12", 333), {"action": "release"}
            )

    async def test_size_refresh_survives_cancellation_and_immediate_reconnect(self):
        sizes = self.controller.sizes
        block = "block:aa"
        links = {"key": {"block": block}}
        blocks = {block: {"placement": "placed"}}
        clients = {"clients": [{"client_id": "phone", "info": {"kind": "app"}}]}
        release = asyncio.Event()

        async def size(*_):
            await release.wait()
            return {"desired": [{"client_id": "phone", "updated_at": "2026-01-02T12:00:00Z"}]}

        with (
            patch("tmux_rex.backends.api", return_value=clients),
            patch("tmux_rex.backends.block_info", side_effect=size),
        ):
            await sizes.update("sid", links, blocks)
            first = sizes.tasks[block]
            sizes.forget(block)  # No opportunity for the coroutine to start.
            self.assertNotIn(block, sizes.tasks)
            sizes.refresh = True
            await sizes.update("sid", links, blocks)
            second = sizes.tasks[block]
            await asyncio.sleep(0)
            sizes.reset()  # The old subprocess is still winding down.
            await sizes.update("sid", links, blocks)
            fresh = sizes.tasks[block]
            await asyncio.gather(first, second, return_exceptions=True)
            self.assertIs(sizes.tasks[block], fresh)
            release.set()
            await fresh
        self.assertFalse(sizes.tasks)
        self.assertEqual(sizes.visibility.hints["phone"][1], block)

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

    def test_close_cannot_override_live_or_transferred_views(self):
        for owner, live, last, closed, expected in (
            ("other", True, False, True, Action.TRANSFER),
            ("here", False, False, True, Action.WAIT),
            (None, True, False, True, Action.WAIT),
            (None, False, True, True, Action.PARK),
            (None, False, False, False, Action.REOPEN),
            (None, False, False, True, Action.ARCHIVE),
        ):
            self.assertEqual(
                plan(
                    {"block": "block:aa"},
                    window=True,
                    present=False,
                    owner=owner,
                    session="here",
                    live=live,
                    last=last,
                    closed=closed,
                    recent=False,
                ),
                expected,
            )

    async def test_incomplete_lookup_is_not_evidence_of_close(self):
        for result in (
            [],
            [{"query": "block:aa", "status": "ambiguous"}],
            [{"query": "block:bb", "status": "not_found"}],
        ):
            with (
                patch("tmux_rex.backends.api", return_value={"results": result}),
                self.assertRaises(Unavailable),
            ):
                await block_sessions({"block:aa"})

    def test_attachment_uses_verified_target_and_explicit_socket(self):
        key = "a" * 32
        target = {
            "wid": "@1",
            "generation": "b" * 32,
            "key": key,
            "tmux_socket": "/tmp/a socket",
            "view": "rx-0123456789",
            "guard": 45678,
        }
        args = ("block:abcd", "/dev/pts/8", 1234, key)
        argv = attach_argv(target, *args)
        self.assertEqual(argv[1:3], ["-S", "/tmp/a socket"])
        for block, tty, pid in (
            ("block:abcd", "/dev/pts/8", True),
            ("block:abcd", "/dev/pts/8", 0),
            ("block:abcd", "/dev/pts/8\n", 1234),
            ("block:abcd;", "/dev/pts/8", 1234),
        ):
            with self.assertRaises(Unavailable):
                attach_argv(target, block, tty, pid, key)
        for field, value in (
            ("key", "c" * 32),
            ("generation", "invalid"),
            ("tmux_socket", ""),
            ("view", "0"),
            ("guard", None),
            ("wid", "@2;display"),
        ):
            with self.assertRaises(Unavailable):
                attach_argv({**target, field: value}, *args)

    async def test_failed_size_does_not_block_other_views(self):
        ctl = self.controller
        blocks = {"block:aa": {"placement": "placed"}, "block:bb": {"placement": "placed"}}
        links = {b: {"block": b} for b in blocks}
        clients = {"clients": [{"client_id": "phone", "info": {"kind": "app"}}]}

        async def size(block, method):
            if block == "block:aa":
                raise Unavailable("block not ready")
            return {"desired": [{"client_id": "phone", "updated_at": "2026-01-02T12:00:00Z"}]}

        with (
            patch("tmux_rex.backends.api", return_value=clients),
            patch("tmux_rex.backends.block_info", side_effect=size),
        ):
            await ctl.sizes.update(ctl.sid, links, blocks)
            await asyncio.gather(*ctl.sizes.tasks.values())
        self.assertEqual(set(ctl.sizes.failures), {"block:aa"})
        self.assertEqual(ctl.sizes.visibility.hints["phone"][1], "block:bb")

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
        self.assertNotIn("block:aa", ctl.closes)
        self.event("block_closed", block_id="block:aa", reason="exit")
        self.assertNotIn("block:aa", ctl.closes)
        self.event("block_closed", block_id="block:aa", reason="request")
        saved = json.loads(ctl.registry.path.read_bytes())
        self.assertIn("block:aa", saved["closes"])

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
        ctl.state.update(host="here", instance="old")
        request = {"block": "block:bb"}
        result = {"blocks": [{"block_id": "block:bb", "host_id": "here"}], "instance_id": "old"}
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

    async def test_unknown_join_waits_for_restored_shell_classification(self):
        ctl = self.controller
        ctl.ready = True
        ctl.state.update(host="here", instance="old")
        entry = {
            "block_id": "block:bb",
            "host_id": "here",
            "flavor": "com.superlogical.terminal.shell",
        }
        result = {"blocks": [entry], "instance_id": "new"}
        with (
            patch("tmux_rex.controller.api", return_value=result),
            patch("tmux_rex.backends.create_window") as create,
        ):
            self.assertEqual(await ctl.join({"block": "block:bb"}), {"action": "retry"})
            ctl.observe_blocks("new", {"block:bb": entry})
            self.assertEqual(await ctl.join({"block": "block:bb"}), {"action": "skip"})
            create.assert_not_called()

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
            patch.object(ctl, "ensure_rex", return_value="test"),
            patch.object(ctl.sizes, "update"),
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
        ctl.state["instance"] = "test"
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
            patch.object(ctl, "ensure_rex", return_value="test"),
            patch.object(ctl.sizes, "update"),
            patch(
                "tmux_rex.backends.windows",
                side_effect=lambda _: {"key": self.window, "other": Window("@1", "other", "two")},
            ),
            patch("tmux_rex.backends.snapshot", side_effect=snapshot),
            patch("tmux_rex.backends.block_sessions", return_value={"block:aa": None}),
            patch("tmux_rex.backends.live_views", return_value=set()),
            patch("tmux_rex.backends.archive") as archive,
        ):
            await ctl.reconcile()
            archive.assert_not_called()
            self.assertIn("block:aa", ctl.closes)
            await ctl.reconcile()
            archive.assert_awaited_once()
        self.assertNotIn("key", ctl.links)
