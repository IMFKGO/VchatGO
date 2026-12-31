"""Standalone offline contracts. Run with python -I -B -S tests/run_compat.py."""
import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from contextvars import ContextVar
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
FORCE = ContextVar("force", default=False)


class ScreenBusy(Exception):
    pass


class Plain:
    def __init__(self, text):
        self.text = text


def stub(name, **fields):
    mod = ModuleType(name)
    mod.__path__ = []  # Never search installed plugin paths.
    vars(mod).update(fields)
    sys.modules[name] = mod
    if "." in name:
        parent, child = name.rsplit(".", 1)
        setattr(sys.modules[parent], child, mod)


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT.joinpath(*name.split(".")).with_suffix(".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def offline_modules(tmp):
    global adapter, window, store, plugin, postmsg
    os.environ["DSH_WECHAT_SEND_FAILURE_FILE"] = str(tmp / "failures.json")
    os.environ["DSH_WECHAT_SEND_LOG"] = str(tmp / "sender.log")
    logger = logging.getLogger("offline")
    logger.addHandler(logging.NullHandler())
    stub("astrbot")
    stub("astrbot.api", logger=logger)
    stub("astrbot.api.platform", Platform=object, PlatformMetadata=object,
         AstrBotMessage=object, AstrMessageEvent=object,
         register_platform_adapter=lambda *a, **kw: lambda cls: cls)
    stub("astrbot.api.message_components", Image=object, Plain=Plain, Record=object)
    stub("vchatgo")
    stub("vchatgo.sender")
    stub("vchatgo.config", DEFAULTS={}, effective_config=dict)
    stub("vchatgo.status", StatusBus=Mock)
    stub("vchatgo.obs", event=Mock(), preview=str, failure=Mock(), inc=Mock(),
         trace_id=lambda **kw: str(kw["message_id"]))
    stub("vchatgo.sender.uia_sender")
    stub("vchatgo.sender.postmsg_sender", ScreenBusy=ScreenBusy)
    stub("vchatgo.sender.uia_native", FORCE_FULLSCREEN=FORCE)
    load("vchatgo.sender.uia_lock")
    load("vchatgo.sender.wechat_controls")
    load("vchatgo.outbox")
    store = load("vchatgo.sender.fullscreen_outbox")
    adapter = load("vchatgo.adapter")
    # Use the real wxgate handler, but never register with an AstrBot host.
    def decorator(*args, **kwargs):
        return lambda fn: fn
    stub("astrbot.api.star", Context=object, Star=object, register=decorator)
    stub("astrbot.api.event", AstrMessageEvent=object,
         filter=NS(llm_tool=decorator, command=decorator, regex=decorator))
    stub("astrbot.core")
    stub("astrbot.core.platform")
    stub("astrbot.core.platform.message_type", MessageType=NS(FRIEND_MESSAGE="private"))
    stub("vchatgo.webapi", VchatGOWebAPI=object)
    sys.modules["vchatgo.status"].PLUGIN_VERSION = "offline"
    sys.modules["vchatgo.config"].seed_patch = Mock()
    stub("offline_plugin")
    for name, module in list(sys.modules.items()):
        if name == "vchatgo" or name.startswith("vchatgo."):
            sys.modules["offline_plugin." + name] = module
    spec = importlib.util.spec_from_file_location("offline_plugin.main", ROOT / "main.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    adapter._clear_send_failure = Mock()
    adapter._record_send_failure = Mock()
    adapter._keyboard_busy = lambda *_: False
    with patch.dict(sys.modules, {"ctypes": ModuleType("ctypes")}):
        window = load("vchatgo.sender.single_window")
    ctypes = ModuleType("ctypes")
    ctypes.windll = Mock()
    ctypes.wintypes = Mock()
    with patch.dict(sys.modules, {"ctypes": ctypes, "ctypes.wintypes": ctypes.wintypes}):
        postmsg = load("vchatgo.sender.postmsg_sender")
        healer = load("vchatgo.sender.tree_healer")
    sys.modules["vchatgo.sender.tree_healer"] = healer
    postmsg.ScreenBusy = ScreenBusy


def restrict_io(tmp):
    def guard(event, args):
        # Windows asyncio uses a loopback socketpair for its own wakeup pipe.
        if event in ("socket.bind", "socket.connect"):
            caller = sys._getframe(1)
            if (caller.f_globals.get("__name__") == "socket"
                    and caller.f_code.co_name == "_fallback_socketpair"
                    and args[1][0] in ("127.0.0.1", "::1")):
                return
        if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo",
                             "ctypes.dlopen", "subprocess.", "os.system", "os.startfile")):
            raise PermissionError(event)
        paths = ()
        if event == "open" and isinstance(args[0], (str, bytes)):
            if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                paths = args[:1]
        elif event in {"os.remove", "os.mkdir", "os.rmdir", "os.chmod", "os.utime"}:
            paths = args[:1]
        elif event == "os.rename":
            paths = args[:2]
        for path in paths:
            if not Path(os.fsdecode(path)).resolve().is_relative_to(tmp):
                raise PermissionError(f"outside test directory: {path}")
    sys.addaudithook(guard)


class TreeStabilityTests(unittest.TestCase):
    def setUp(self):
        self.heal = sys.modules["vchatgo.sender.tree_healer"]
        self.worker = self.heal.TreeHealer(lambda: 1)
        self.empty = dict(healthy=False, nodes=2, aids=0, sessions=0, **{"class": "Qt"})

    def test_recurring_loss_switches_to_demand_until_window_changes(self):
        with patch.object(self.heal, "tree_stats", return_value=self.empty), \
                patch.object(self.heal, "ensure_tree", return_value=True) as wake:
            for _ in range(12):
                self.worker._tick()
            self.assertEqual(wake.call_count, 2)
            self.assertTrue(self.worker.snapshot()["onDemand"])
            self.worker._hwnd_provider = lambda: 2
            self.worker._tick()
            self.assertEqual(wake.call_count, 3)
            self.assertFalse(self.worker.snapshot()["onDemand"])

    def test_stable_window_recovers_from_demand_mode(self):
        healthy = dict(self.empty, healthy=True)
        with patch.object(self.heal, "tree_stats",
                          side_effect=[self.empty] * 3 + [healthy] * 3 + [self.empty]), \
                patch.object(self.heal, "ensure_tree", return_value=True) as wake:
            for _ in range(7):
                self.worker._tick()
            self.assertEqual(wake.call_count, 3)
            self.assertFalse(self.worker.snapshot()["onDemand"])

    def test_shell_with_search_controls_is_not_healthy(self):
        root = NS(ClassName="Qt")
        ids = ["search_list", "search_item_one", "title"]
        auto = NS(ControlFromHandle=lambda h: root,
                  WalkControl=lambda *a, **kw: [(NS(AutomationId=i), 1) for i in ids])
        with patch.object(self.heal, "_uia", return_value=auto):
            self.assertFalse(self.heal.is_tree_healthy(1))
            ids.append("session_item_one")
            self.assertTrue(self.heal.is_tree_healthy(1))

    def test_cache_is_revalidated_and_only_empty_tree_is_woken(self):
        s = object.__new__(window.SingleWindowSender)
        s._uia_ready = True
        s._uia_ready_at = window.time.time()
        s._uia_hwnd = 1
        s.main_hwnd = lambda: 1
        s.windows = lambda: [1]
        s._d = Mock()
        nodes = []
        auto = NS(ControlFromHandle=lambda h: h,
                  WalkControl=lambda *a, **kw: [(node, 1) for node in nodes])
        def restore(*args, **kwargs):
            nodes.append(NS(AutomationId="chat_input_field"))
            return True
        with patch.dict(sys.modules, {"uiautomation": auto}), \
                patch.object(self.heal, "ensure_tree", side_effect=restore) as wake:
            self.assertIs(s._uia(), auto)
            wake.assert_called_once()
            s._uia_ready_at = 0
            self.assertIs(s._uia(), auto)
            wake.assert_called_once()

    def test_transient_failure_does_not_disable_retry(self):
        with patch.object(self.heal, "tree_stats", return_value=self.empty), \
                patch.object(self.heal, "ensure_tree", side_effect=[False, True]) as wake:
            self.worker._tick()
            self.worker._tick()
            self.assertEqual(self.worker.heal_count, 1)
            self.assertEqual(wake.call_count, 2)


class IsolationTests(unittest.TestCase):
    def test_external_io_is_blocked(self):
        # Synthetic audit events: never connect, spawn or touch any outside file.
        for event, args in [
            ("socket.connect", (None, ("127.0.0.1", 1))),
            ("subprocess.Popen", ()),
            ("ctypes.dlopen", ()),
            ("open", (str(ROOT / "sentinel"), "w", os.O_WRONLY)),
            ("os.rename", (str(sandbox / "a"), str(ROOT / "sentinel"))),
        ]:
            with self.subTest(event=event), self.assertRaises(PermissionError):
                sys.audit(event, *args)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = sandbox / self._testMethodName
        self.root.mkdir()
        self.bot, self.owner = Mock(), Mock()
        for sender in (self.bot, self.owner):
            for kind in ("text", "image", "file", "voice"):
                getattr(sender, "send_" + kind).return_value = True
        # Skip lifecycle hooks, platform registration and background workers.
        a = self.a = object.__new__(adapter.VchatGOAdapter)
        a.cfg = {"fullscreen_defer_enabled": True}
        a._outbox_store = store.OutboxStore(self.root / "queue.json", self.root / "media")
        a._outbox_items = []
        a._outbox_lock = asyncio.Lock()
        a._outbox_wake = asyncio.Event()
        a.bus = Mock()
        a._to_mp3 = lambda path: path
        a._remember_sent = Mock()
        a._notify_queue = AsyncMock()
        a._screen_state = lambda: {"busy": True, "reason": "offline"}
        a._owner_hwnd = lambda: 12
        a._owner_sender = Mock(return_value=(self.owner, ""))
        a._ensure_sender = Mock(return_value=self.bot)
        a._send_target = AsyncMock(return_value="target")
        a._voice_runtime = Mock(return_value=("fake-channel", None))

    def media(self, name, data=b"sample"):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return str(path)

    async def queue(self, text="", images=(), files=(), voices=()):
        return await self.a._queue_chat_message(
            contact="test", target="target", text=text, images=list(images),
            files=list(files), voices=list(voices), reason="offline")

    async def test_busy_session_normal_return_silent_queue(self):
        result = await self.a.send_by_session(NS(session_id="test"), NS(chain=[Plain("hello")]))
        self.assertIsNone(result)
        self.assertEqual(self.a._outbox_store.load()[0]["text"], "hello")
        self.a._notify_queue.assert_not_awaited()
        self.a._ensure_sender.assert_not_called()

    async def test_owner_task_receipt_and_order(self):
        result = await self.a.send_media("owner-contact", self.media("a.png"), "caption",
                                         account="owner", owner_wxid="owner-test")
        self.a._outbox_items = self.a._outbox_store.load()
        item, = self.a._outbox_items
        self.assertTrue(result["ok"] and result["deferred"] and result["busy"])
        self.assertEqual((result["id"], result["sent"]), (item["id"], []))
        self.assertEqual(await self.a._deliver_outbox(item), (True, ""))
        self.assertEqual(self.a._outbox_store.load()[0]["sent_parts"], ["image:0", "text"])
        self.a._owner_sender.assert_called_once_with("owner-test", 12)
        self.assertEqual([c[0] for c in self.owner.method_calls], ["send_image", "send_text"])
        self.a._ensure_sender.assert_not_called()

    async def test_dry_run_does_not_enqueue(self):
        for account in ("owner", "bot"):
            result = await self.a.send_media("test", text="sample", account=account, dry=True)
            self.assertEqual((result["dry"], result["account"]), (True, account))
        self.assertFalse(self.a._outbox_items)
        self.a._ensure_sender.assert_not_called()
        self.a._owner_sender.assert_not_called()

    async def test_original_names_collisions_and_cleanup(self):
        item = await self.queue(files=[self.media("one/资料.txt", b"a"),
                                       self.media("two/资料.txt", b"b")])
        paths = list(map(Path, item["files"]))
        self.assertEqual(paths[0].name, "资料.txt")
        self.assertEqual([p.read_bytes() for p in paths], [b"a", b"b"])
        self.a._notify_queue.assert_awaited_once()
        self.assertTrue((await self.a.deferred_drop(item["id"]))[0])
        self.assertFalse(any(p.exists() for p in paths))
        self.assertEqual(self.a._outbox_store.load(), [])

    async def test_approval_by_number_and_bulk(self):
        one = await self.queue("one")
        two = await self.queue("two")
        self.assertIsNone(self.a._outbox_pick({"busy": True}))
        self.assertTrue((await self.a.deferred_confirm("第2条"))[0])
        self.assertIs(self.a._outbox_pick({"busy": True}), two)
        self.assertEqual(one["status"], "pending")
        self.assertTrue((await self.a.deferred_confirm("all"))[0])
        self.assertTrue(all(i["approved"] for i in self.a._outbox_store.load()))

    async def test_task_image_failure_blocks_caption(self):
        self.a._screen_state = lambda: {"busy": False}
        self.bot.send_image.return_value = False
        r = await self.a.send_media("test", self.media("fail.png"), "caption")
        self.bot.send_text.assert_not_called()
        self.assertFalse(r["ok"])

    async def test_task_unconfirmed_enter(self):
        self.a._screen_state = lambda: {"busy": False}
        self.bot.send_image.return_value = None
        r = await self.a.send_media("test", self.media("fail.png"), "caption")
        self.assertTrue(r.get("unknown"))
        self.bot.send_text.assert_not_called()

    async def test_task_partial_reports_sent(self):
        self.a._screen_state = lambda: {"busy": False}
        self.bot.send_text.side_effect = TimeoutError()
        r = await self.a.send_media("test", self.media("ok.png"), "caption")
        self.assertTrue(r.get("unknown"))
        self.assertEqual(r["sent"], ["image"])

    async def test_unknown_task_not_reported_queued(self):
        await self.a.send_media("test", text="same")
        self.a._outbox_items[0].update(status="unknown", inflight_part="text")
        r = await self.a.send_media("test", text="same")
        self.assertFalse(r.get("ok"))
        self.assertTrue(r.get("unknown"))
        self.assertEqual(len(self.a._outbox_items), 1)


    async def test_outbox_statistics_follow_confirmed_parts(self):
        item = await self.queue("hello", [self.media("pic.png")], [self.media("doc.txt")])
        self.bot.send_file.side_effect = [False, True]
        self.assertFalse((await self.a._deliver_outbox(item))[0])
        self.assertEqual(self.a.bus.note_out.call_count, 2)
        item, = self.a._outbox_store.load()
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        calls = [c.args for c in self.a.bus.note_out.call_args_list]
        self.assertEqual(calls[:2], [("test", "hello"), ("test", "[图片]")])
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[2][1].startswith("[文件]"))

    async def test_statistics_error_cannot_trigger_resend(self):
        item = await self.queue("hello")
        self.a.bus.note_out.side_effect = RuntimeError("statistics unavailable")
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.a.bus.note_out.assert_called_once_with("test", "hello")
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.bot.send_text.assert_called_once()

    async def test_partial_retry_after_reload(self):
        item = await self.queue("text", [self.media("pic.png")], [self.media("doc.txt")])
        self.bot.send_file.side_effect = [False, True]
        self.assertFalse((await self.a._deliver_outbox(item))[0])
        self.a._outbox_items = self.a._outbox_store.load()
        item, = self.a._outbox_items
        self.assertEqual(item["sent_parts"], ["text", "image:0"])
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.assertEqual([c[0] for c in self.bot.method_calls],
                         ["send_text", "send_image", "send_file", "send_file"])

    async def test_force_reset_on_busy(self):
        item = await self.queue("text")
        def busy(*args):
            self.assertTrue(FORCE.get())
            raise ScreenBusy("busy")
        self.bot.send_text.side_effect = busy
        ok, err = await self.a._deliver_outbox(item, force=True)
        self.assertFalse(ok)
        self.assertIn("全屏", err)
        self.assertFalse(FORCE.get())
        self.assertFalse(item["sent_parts"])

    async def test_voice_runtime_and_result(self):
        item = await self.queue(voices=[self.media("voice.mp3")])
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.assertEqual(self.bot.send_voice.call_args.args[2], "fake-channel")
        self.assertEqual(item["sent_parts"], ["voice:0"])

    async def test_direct_text_stays_out_of_queue(self):
        self.a._screen_state = lambda: {"busy": False}
        result = await self.a.send_by_session(NS(session_id="test"), NS(chain=[Plain("hello")]))
        self.assertIsNone(result)
        self.bot.send_text.assert_called_once_with("target", "hello", None)
        self.assertFalse(self.a._outbox_items)

    async def dispatch_media(self, kind):
        component = type(kind, (), {})()
        self.a._screen_state = lambda: {"busy": False}
        self.a._resolve_image_file = AsyncMock(return_value=self.media("attachment.bin"))
        return await self.a.send_by_session(NS(session_id="test"), NS(chain=[component]))

    async def test_image_keyboard_busy_after_failure(self):
        self.bot.send_image.return_value = False
        with patch.object(adapter, "_keyboard_busy", return_value=True):
            await self.dispatch_media("Image")
        item, = self.a._outbox_store.load()
        self.assertEqual(len(item["images"]), 1)

    async def test_file_keyboard_busy_after_failure(self):
        self.bot.send_file.return_value = False
        with patch.object(adapter, "_keyboard_busy", return_value=True):
            await self.dispatch_media("File")
        item, = self.a._outbox_store.load()
        self.assertEqual(len(item["files"]), 1)

    async def test_idle_failure_does_not_enqueue(self):
        self.bot.send_image.return_value = self.bot.send_file.return_value = False
        for kind in ("Image", "File"):
            await self.dispatch_media(kind)
        self.assertFalse(self.a._outbox_items)

    async def test_long_voice_falls_back_to_file_on_direct_send(self):
        self.a.cfg["voice_enabled"] = True
        self.bot.send_voice.return_value = "voice_too_long"
        await self.dispatch_media("Record")
        self.bot.send_file.assert_called_once()
        self.bot.send_text.assert_not_called()

    async def test_voice_failure_raises_for_caller(self):
        self.a.cfg["voice_enabled"] = True
        self.bot.send_voice.return_value = False
        with self.assertRaisesRegex(RuntimeError, "WC_VOICE_SEND_FAIL"):
            await self.dispatch_media("Record")
        self.bot.send_text.assert_not_called()

    async def test_worker_wakeup_and_approved_send(self):
        await self.queue("approved")
        await self.a.deferred_confirm("all")
        self.a._stopping = False
        remove = self.a._outbox_remove

        async def finish(item_id):
            await remove(item_id)
            self.a._stopping = True

        self.a._outbox_remove = finish
        self.assertTrue(self.a._outbox_wake.is_set())
        self.bot.send_text.side_effect = lambda *_: FORCE.get()
        await asyncio.wait_for(self.a._outbox_loop(), timeout=3)
        self.bot.send_text.assert_called_once()
        self.assertEqual(self.a._outbox_store.load(), [])

    async def test_partial_copy_aborts_whole_message(self):
        first = self.media("first.png")
        last = self.media("last.txt")
        missing = str(self.root / "absent.txt")
        with self.assertRaisesRegex(RuntimeError, "MEDIA_COPY_FAILED"):
            await self.queue("body", images=[first], files=[last, missing])
        self.assertFalse(self.a._outbox_store.load())
        self.assertFalse(self.a._outbox_items)
        self.assertFalse(list((self.root / "media").glob("*")))
        self.a._notify_queue.assert_not_awaited()
        self.assertTrue(Path(first).is_file() and Path(last).is_file())

    async def test_lost_voice_during_copy(self):
        with self.assertRaisesRegex(RuntimeError, "MEDIA_COPY_FAILED"):
            await self.queue("text", voices=[str(self.root / "missing.mp3")])
        self.assertFalse(self.a._outbox_items)

    async def test_media_task_copy_error(self):
        with patch.object(store.shutil, "copy2", side_effect=OSError("no space")):
            result = await self.a.send_media("test", self.media("photo.png"), "caption")
        self.assertFalse(result["ok"])
        self.assertIn("MEDIA_COPY_FAILED", result["error"])
        self.assertFalse(self.a._outbox_items)
        self.assertFalse(list((self.root / "media").glob("*")))

    async def test_late_screen_busy_copy_error(self):
        self.a._screen_state = lambda: {"busy": False}
        self.bot.send_image.side_effect = ScreenBusy("busy")
        with patch.object(store.shutil, "copy2", side_effect=OSError("disk")):
            result = await self.a.send_media("test", self.media("late.png"), "caption")
        self.assertFalse(result["ok"])
        self.assertIn("MEDIA_COPY_FAILED", result["error"])
        self.assertFalse(self.a._outbox_items)
        self.bot.send_text.assert_not_called()

    async def test_corrupt_copy_rejected(self):
        def short_copy(src, dest):
            Path(dest).write_bytes(b"x")
        with patch.object(store.shutil, "copy2", side_effect=short_copy):
            with self.assertRaisesRegex(RuntimeError, "MEDIA_COPY_FAILED"):
                await self.queue(files=[self.media("report.txt")])
        self.assertFalse(self.a._outbox_items)

    async def test_media_missing_before_first_send(self):
        for field in ("images", "files", "voices"):
            with self.subTest(field=field):
                item = await self.queue(field, **{field: [self.media(field + ".bin")]})
                entry, = item[field]
                Path(entry["path"] if isinstance(entry, dict) else entry).unlink()
                ok, err = await self.a._deliver_outbox(item)
                self.assertFalse(ok)
                self.assertIn("MEDIA_MISSING", err)
                self.assertEqual(item["sent_parts"], [])
        self.assertEqual(self.bot.method_calls, [])

    async def test_missing_during_delivery_is_not_success(self):
        item = await self.queue("text", files=[self.media("doc.txt")])
        def remove_after_text(*_):
            Path(item["files"][0]).unlink()
            return True
        self.bot.send_text.side_effect = remove_after_text
        ok, err = await self.a._deliver_outbox(item)
        self.assertFalse(ok)
        self.assertIn("MEDIA_MISSING", err)
        self.assertEqual(item["sent_parts"], ["text"])
        self.bot.send_file.assert_not_called()

    async def test_missing_already_sent_media_does_not_block(self):
        item = await self.queue(images=[self.media("a.png")], files=[self.media("b.txt")])
        await self.a._outbox_mark_part(item, "image:0")
        Path(item["images"][0]).unlink()
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.bot.send_image.assert_not_called()
        self.bot.send_file.assert_called_once()

    async def test_distinct_voices_do_not_merge(self):
        one = await self.queue(voices=[self.media("one.mp3", b"one")])
        two = await self.queue(voices=[self.media("two.mp3", b"two")])
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(len(self.a._outbox_store.load()), 2)

    async def test_reused_voice_path_different_audio(self):
        one = await self.queue(voices=[self.media("temp.mp3", b"one")])
        two = await self.queue(voices=[self.media("temp.mp3", b"two")])
        self.assertNotEqual(one["id"], two["id"])

    async def test_same_voice_retry_keeps_original(self):
        source = self.media("a.mp3")
        one = await self.queue(voices=[source])
        two = await self.queue(voices=[source])
        self.assertEqual(one["id"], two["id"])
        self.assertTrue(Path(one["voices"][0]["path"]).is_file())
        self.assertEqual(len(list((self.root / "media").iterdir())), 1)

    async def test_task_account_boundaries(self):
        tasks = [await self.a.send_media("test", text="same", account=account, owner_wxid=wxid)
                 for account, wxid in (("bot", ""), ("owner", "a"), ("owner", "b"))]
        self.assertEqual(len({t["id"] for t in tasks}), 3)
        self.assertEqual(len(self.a._outbox_store.load()), 3)

    async def test_different_resolved_targets(self):
        first = await self.queue("same")
        second = await self.a._queue_chat_message(
            contact="test", target="elsewhere", text="same", images=[], files=[],
            voices=[], reason="offline")
        self.assertNotEqual(first["id"], second["id"])

    async def test_chat_and_task_are_independent(self):
        first = await self.queue("same")
        second = await self.a.send_media("test", text="same")
        self.assertNotEqual(first["id"], second["id"])


    async def test_worker_missing_media_fails_once_and_keeps_record(self):
        item = await self.queue("caption", files=[self.media("screen.pdf")])
        Path(item["files"][0]).unlink()
        self.a._screen_state = lambda: {"busy": False}
        self.a._stopping = False
        deliver = self.a._deliver_outbox

        async def once(*args, **kwargs):
            self.a._stopping = True
            return await deliver(*args, **kwargs)

        self.a._deliver_outbox = once
        await asyncio.wait_for(self.a._outbox_loop(), timeout=3)
        stored = self.a._outbox_store.load()
        self.assertEqual(len(stored), 1, "missing attachment must leave a failed task")
        failed, = stored
        self.assertEqual((failed["status"], failed["attempts"]), ("failed", 1))
        self.assertIn("MEDIA_MISSING", failed["last_error"])
        self.assertEqual(self.bot.method_calls, [])

    async def test_partial_chat_copy_error_avoids_whole_chain_retry(self):
        self.a._screen_state = lambda: {"busy": False}
        self.bot.send_image.side_effect = ScreenBusy("busy")
        self.a._resolve_image_file = AsyncMock(return_value=self.media("lost.png"))
        components = [Plain("sent"), type("Image", (), {})()]
        with patch.object(store.shutil, "copy2", side_effect=OSError("disk")), \
                patch.object(adapter, "_record_send_failure") as report:
            await self.a.send_by_session(NS(session_id="test"), NS(chain=components))
        self.bot.send_text.assert_called_once()
        report.assert_called_once()
        self.assertEqual(report.call_args.args[2], "WC_MEDIA_COPY_FAILED")
        self.assertFalse(self.a._outbox_items)

    async def test_same_target_two_accounts_same_attachment(self):
        self.a._send_target = AsyncMock(return_value="test")
        photo = self.media("photo.png")
        first = await self.a.send_media("test", photo, "caption", account="owner")
        other = await self.a.send_media("test", photo, "caption", account="bot")
        self.assertNotEqual(first["id"], other["id"])
        self.assertEqual([x["account"] for x in self.a._outbox_store.load()], ["owner", "bot"])

    async def test_unreadable_old_copy_never_swallows_new_file(self):
        src = self.media("photo.png")
        old = await self.queue(images=[src])
        Path(old["images"][0]).unlink()
        new = await self.queue(images=[src])
        self.assertNotEqual(old["id"], new["id"])
        self.assertTrue(Path(new["images"][0]).is_file())

    async def test_same_task_text_retry(self):
        a = await self.a.send_media("test", text="retry")
        b = await self.a.send_media("test", text="retry")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.a._outbox_store.load()), 1)

    async def test_busy_session_copy_error_reports_before_send(self):
        self.a._resolve_image_file = AsyncMock(return_value=str(self.root / "missing.png"))
        components = [Plain("caption"), type("Image", (), {})()]
        with self.assertRaisesRegex(RuntimeError, "MEDIA_COPY_FAILED"):
            await self.a.send_by_session(NS(session_id="test"), NS(chain=components))
        self.a._ensure_sender.assert_not_called()
        self.a.bus.update.assert_called_once()
        self.assertFalse(self.a._outbox_items)

    async def test_legacy_sending_never_replayed_on_restart(self):
        item = await self.queue("one")
        item.update(status="sending", approved=True)
        self.a._outbox_store.save([item])
        self.a._outbox_items = self.a._outbox_store.load()
        recovered, = self.a._outbox_items
        self.assertEqual(recovered["status"], "unknown")
        self.assertFalse(recovered["approved"])
        self.assertIsNone(self.a._outbox_pick({"busy": False}))

    async def test_safe_checkpoint_resumes_only_unsent(self):
        item = await self.queue("sent", files=[self.media("b.txt")])
        item.update(status="sending", sent_parts=["text"], inflight_part="", approved=True)
        self.a._outbox_store.save([item])
        self.a._outbox_items = self.a._outbox_store.load()
        recovered, = self.a._outbox_items
        self.assertEqual(recovered["status"], "pending")
        self.assertFalse(recovered["approved"])
        self.assertTrue((await self.a._deliver_outbox(recovered))[0])
        self.bot.send_text.assert_not_called()
        self.bot.send_file.assert_called_once()

    async def test_inflight_is_on_disk_before_call(self):
        item = await self.queue("one")
        evidence = []
        def capture(*args):
            evidence.append(self.a._outbox_store.load()[0])
            return True
        self.bot.send_text.side_effect = capture
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.assertEqual(evidence[0]["status"], "unknown")
        self.assertEqual(evidence[0]["inflight_part"], "text")
        self.assertEqual(item["sent_parts"], ["text"])
        self.assertFalse(item.get("inflight_part"))

    async def test_cancel_and_reapprove_cannot_touch_running_or_unknown(self):
        for status in ("sending", "unknown"):
            item = await self.queue(status)
            item.update(status=status, inflight_part="text")
            for action in (self.a.deferred_confirm, self.a.deferred_drop):
                for spec in ("all", item["id"], str(len(self.a._outbox_items))):
                    self.assertFalse((await action(spec))[0], (status, spec))
            self.assertIn(item, self.a._outbox_items)

    async def test_unknown_survives_ttl_and_list_shows_id(self):
        item = await self.queue("verify")
        item.update(status="unknown", inflight_part="text", created=1)
        await self.a._outbox_expire()
        self.assertIn(item, self.a._outbox_items)
        listing = await self.a.deferred_list()
        self.assertIn(item["id"], listing)
        self.assertIn("text", listing)

    async def test_timeout_stops_worker_without_retry(self):
        item = await self.queue("one")
        await self.a.deferred_confirm("all")
        self.a._stopping = False
        def timeout(*args):
            self.a._stopping = True
            raise TimeoutError("no acknowledgement")
        self.bot.send_text.side_effect = timeout
        await asyncio.wait_for(self.a._outbox_loop(), timeout=3)
        self.assertEqual(item["status"], "unknown")
        self.assertEqual(item["inflight_part"], "text")
        self.assertFalse(item["approved"])
        self.assertIsNone(self.a._outbox_pick({"busy": False}))
        self.bot.send_text.assert_called_once()

    async def test_confirmed_part_does_not_replay(self):
        item = await self.queue("one", files=[self.media("f.txt")])
        item.update(status="unknown", inflight_part="text", created=1)
        self.assertTrue((await self.a.deferred_resolve(item["id"], "sent"))[0])
        self.assertFalse((await self.a.deferred_resolve(item["id"], "sent"))[0])
        await self.a._outbox_expire()
        self.assertEqual(item["status"], "pending")
        self.assertIsNone(self.a._outbox_pick({"busy": True}))
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.bot.send_text.assert_not_called()
        self.bot.send_file.assert_called_once()

    async def test_retry_and_discard_by_exact_id_only(self):
        item = await self.queue("one")
        item.update(status="unknown", inflight_part="text", attempts=3, approved=True)
        for spec in ("all", "1", ""):
            self.assertFalse((await self.a.deferred_resolve(spec, "retry"))[0])
        self.assertTrue((await self.a.deferred_resolve(item["id"], "retry"))[0])
        self.assertFalse(item["approved"])
        self.assertEqual(item["attempts"], 0)
        item.update(status="unknown", inflight_part="text")
        self.assertTrue((await self.a.deferred_resolve(item["id"], "discard"))[0])
        self.assertFalse(self.a._outbox_store.load())

    async def test_voice_queue_omits_duplicate_text_and_uses_file_fallback(self):
        item = await self.queue("transcript", voices=[self.media("long.mp3")])
        self.bot.send_voice.return_value = "voice_too_long"
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.assertEqual([c[0] for c in self.bot.method_calls], ["send_voice", "send_file"])
        self.assertEqual(item["sent_parts"], ["voice:0"])

    async def test_failed_checkpoint_never_dispatches(self):
        item = await self.queue("one")
        with patch.object(self.a._outbox_store, "save", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                await self.a._deliver_outbox(item)
        self.bot.send_text.assert_not_called()

    async def test_failed_commit_after_submit_pauses_and_recovers_unknown(self):
        item = await self.queue("one")
        save = self.a._outbox_store.save
        def write(items):
            if items[0].get("sent_parts"):
                raise OSError("disk")
            save(items)
        with patch.object(self.a._outbox_store, "save", side_effect=write):
            with self.assertRaises(OSError):
                await self.a._deliver_outbox(item)
        self.assertEqual(self.a._outbox_store.load()[0]["status"], "unknown")
        self.assertTrue(self.a._outbox_storage_error)
        self.bot.send_text.assert_called_once()

    async def test_tool_selects_by_content_after_unknown(self):
        first = await self.queue("first")
        first.update(status="unknown", inflight_part="text")
        second = await self.queue("second")
        gate = object.__new__(plugin.VchatGOPlugin)
        gate._gate_owner_ok = Mock(return_value=(True, ""))
        with patch.object(adapter, "_CURRENT_ADAPTER", self.a):
            replies = [m async for m in gate.llm_wechat_outbox(Mock(), "drop", "second")]
        self.assertTrue(replies)
        self.assertEqual(self.a._outbox_items, [first])
        self.assertNotEqual(first["id"], second["id"])

    async def test_wxgate_review_only_owner_private_on_configured_platform(self):
        ad = self.a
        ad._owner_qq = lambda: "owner"
        item = await self.queue("one")
        item.update(status="unknown", inflight_part="text")
        gate = object.__new__(plugin.VchatGOPlugin)
        event = Mock()
        event.message_str = f"/wxgate resolve {item['id']} sent"
        event.plain_result.side_effect = str
        with patch.object(adapter, "_CURRENT_ADAPTER", ad):
            for sender, platform, kind in [
                    ("owner", ad._qq_platform_id(), "group"),
                    ("other", ad._qq_platform_id(), "private"),
                    ("owner", "wrong", "private"),
                    ("owner", ad._qq_platform_id(), "private")]:
                event.get_sender_id.return_value = sender
                event.get_message_type.return_value = kind
                event.get_platform_id.return_value = platform
                replies = [x async for x in gate.wxgate(event)]
                self.assertTrue(replies)
                allowed = (sender, platform, kind) == ("owner", ad._qq_platform_id(), "private")
                self.assertEqual(not ad._outbox_items, allowed)
        self.bot.send_text.assert_not_called()

    async def test_corrupt_queue_is_preserved_and_paused(self):
        path = self.a._outbox_store.path
        path.write_bytes(b"{bad")
        self.a._outbox_task = None
        self.a._start_outbox()
        self.assertTrue(self.a._outbox_storage_error)
        with self.assertRaises(OSError):
            await self.queue("later")
        self.assertEqual(path.read_bytes(), b"{bad")
        self.assertIsNone(self.a._outbox_task)

    async def test_unknown_legacy_cannot_guess_part(self):
        item = await self.queue("one")
        item.update(status="unknown", inflight_part="legacy")
        self.assertFalse((await self.a.deferred_resolve(item["id"], "sent"))[0])
        self.assertTrue((await self.a.deferred_resolve(item["id"], "discard"))[0])

    async def test_worker_handles_legacy_voice_path(self):
        item = await self.queue(voices=[self.media("voice.wav")])
        item["voices"] = [item["voices"][0]["path"]]
        self.assertTrue(await self.a.deferred_list())
        self.assertTrue((await self.a._deliver_outbox(item))[0])

    async def test_unacknowledged_sender_result_is_unknown(self):
        item = await self.queue("one")
        self.bot.send_text.return_value = None
        self.assertFalse((await self.a._deliver_outbox(item))[0])
        self.assertEqual(item["status"], "unknown")

    async def test_queued_unconfirmed_image_is_not_retried(self):
        item = await self.queue(images=[self.media("a.png")])
        sender = object.__new__(window.SingleWindowSender)
        sender._lock = threading.RLock()
        def ambiguous(*args):
            sender._image_maybe_sent = True
            return False
        sender.send_image = Mock(side_effect=ambiguous)
        self.a._ensure_sender.return_value = sender
        self.assertFalse((await self.a._deliver_outbox(item))[0])
        self.assertEqual(item["status"], "unknown")
        sender.send_image.assert_called_once()

    async def test_cold_single_failure_does_not_poison_next_two_jobs(self):
        sender = object.__new__(postmsg.PostMsgSender)
        sender.media_sender = Mock()
        sender.media_sender.send_text.side_effect = [False, True, True]
        sender._uia_until = 0
        sender._wcdb_root = sender._wcdb_account = "offline"
        for name in ("_hwnd", "_navigate", "_type", "_pause", "_key"):
            setattr(sender, name, Mock())
        self.a._ensure_sender.return_value = sender
        with patch.object(postmsg, "_wcdb_wal_stamp", return_value=1), \
                patch.object(postmsg, "time", NS(sleep=Mock())):
            self.assertFalse(sender.send_text("test", "first"))
            results = [(await self.a._deliver_outbox(await self.queue(t)))[0]
                       for t in ("second", "third")]
        self.assertEqual(results, [True, True])
        self.assertEqual(sender.media_sender.send_text.call_count, 3)
        self.assertEqual(sender._key.call_count, 1)

    async def test_queue_pre_enter_failure_never_uses_coordinates(self):
        sender = object.__new__(postmsg.PostMsgSender)
        sender.media_sender = Mock()
        sender.media_sender.send_text.return_value = False
        sender._uia_until = 0
        sender._hwnd = Mock(side_effect=AssertionError("unsafe coordinates"))
        sender._wcdb_root = sender._wcdb_account = ""
        self.assertIs(sender.send_queued("text", "test", "one", None), False)
        sender._hwnd.assert_not_called()

    async def test_direct_ambiguous_enter_never_switches_backend(self):
        sender = object.__new__(postmsg.PostMsgSender)
        inner = object.__new__(window.SingleWindowSender)
        inner._lock = threading.RLock()
        inner.send_text = Mock(side_effect=lambda *a, **kw: setattr(inner, "_text_maybe_sent", True) or False)
        sender.media_sender = inner
        sender._uia_until = 0
        sender._wcdb_root = sender._wcdb_account = ""
        sender._hwnd = Mock(side_effect=AssertionError("duplicate"))
        self.assertFalse(sender.send_text("test", "text"))
        sender._hwnd.assert_not_called()

    async def test_late_receipt_only_matches_fresh_bot_text(self):
        self.a.cfg["bot_wxid"] = "robot"
        self.bot.send_text.return_value = None
        row = dict(sender="robot", content="text", server_id="123", ts=int(adapter.time.time()) + 1, ltype=1)
        self.a.source = NS(fetch_history=AsyncMock(return_value=[row]))
        self.assertTrue((await self.a._deliver_outbox(await self.queue("text")))[0])
        self.bot.send_text.assert_called_once()
        for change in (dict(sender="other"), dict(ts=100), dict(server_id="0"),
                       dict(content="other"), dict(ltype=3)):
            self.a.source.fetch_history.return_value = [{**row, **change}]
            self.assertFalse(await self.a._text_receipt("test", "text", 100))

    async def test_unknown_notice_distinguishes_pending(self):
        item = await self.queue("one")
        item.update(status="unknown", inflight_part="text")
        await self.queue("two")
        self.a._owner_qq = lambda: "test"
        self.a._qq_platform_id = lambda: "qq"
        with patch.object(adapter, "_notify_qq", new=AsyncMock()) as notify:
            await adapter.VchatGOAdapter._notify_queue(self.a, "核对", force=True)
        text = notify.await_args.args[2]
        self.assertIn("【微信发送待核对】", text)
        self.assertIn("1 条待发", text)
        self.assertIn("1 条待核对", text)

    def test_empty_tree_reheals_before_reading_controls(self):
        s = object.__new__(window.SingleWindowSender)
        s._d = Mock()
        s._controls = Mock(side_effect=[(None, None), ("new", "messages")])
        healer = NS(ensure_tree=Mock(return_value=True))
        with patch.dict(sys.modules, {window.__package__ + ".tree_healer": healer}):
            self.assertEqual(s._controls_retry(1), ("new", "messages"))
        healer.ensure_tree.assert_called_once_with(1, tries=1)

    def test_changed_conversation_prevents_typing(self):
        s = object.__new__(window.SingleWindowSender)
        s._controls_retry = Mock(return_value=(Mock(), "messages"))
        s._label = Mock(return_value="other")
        self.assertEqual(s._text_controls(1, "test"), (None, None))

    def test_missing_pattern_before_typing_refreshes_tree(self):
        s = object.__new__(window.SingleWindowSender)
        stale, fresh = Mock(), Mock()
        stale.GetValuePattern.return_value = None
        s._controls_retry = Mock(side_effect=[(stale, "m"), (fresh, "m")])
        s._label = Mock(return_value="test")
        s._uia_ready = True
        with patch.object(window.time, "sleep"):
            self.assertEqual(s._text_controls(1, "test"), (fresh, "m"))
        self.assertFalse(s._uia_ready)

    async def test_history_outage_is_not_permission_to_send_again(self):
        self.a.cfg["bot_wxid"] = "robot"
        self.bot.send_text.return_value = None
        self.a.source = NS(fetch_history=AsyncMock(side_effect=TimeoutError()))
        item = await self.queue("test")
        await self.a._deliver_outbox(item)
        await self.a._deliver_outbox(item)
        self.bot.send_text.assert_called_once()
        self.assertEqual(item["status"], "unknown")
        self.assertNotIn("RuntimeError", item["last_error"])

    async def test_restart_only_announces_new_interruption(self):
        item = await self.queue("test")
        item.update(status="sending", inflight_part="text")
        store_ = self.a._outbox_store
        store_.save([item])
        recovered = store_.load()
        self.assertTrue(store_.interrupted)
        store_.save(recovered)
        self.assertEqual(store_.load()[0]["status"], "unknown")
        self.assertFalse(store_.interrupted)

    def test_reacquire_stale_input_before_enter(self):
        s = Mock()
        s._keep_window = True
        s._target.return_value = 1
        s._label.return_value = "test"
        s._render_children.return_value = []
        s._user32.IsIconic.return_value = False
        stale, fresh = Mock(), Mock()
        s._text_controls = lambda *a: window.SingleWindowSender._text_controls(s, *a)
        stale.GetValuePattern.side_effect = [Mock(), None]
        fresh.GetValuePattern.side_effect = [Mock(), NS(Value="hello"), NS(Value="")]
        s._controls_retry.side_effect = [(stale, "before"), (fresh, "before")]
        s._controls.return_value = (fresh, "after")
        s._tail.side_effect = lambda msgs: [msgs]
        with patch.object(window.time, "sleep"):
            self.assertTrue(window.SingleWindowSender._send_text_locked(s, "test", "hello"))
        s._type_posted.assert_called_once()
        self.assertEqual(s._user32.PostMessageW.call_count, 2)

    async def test_postmsg_ambiguous_text_only_changes_queue(self):
        item = await self.queue("text")
        sender = object.__new__(postmsg.PostMsgSender)
        sender.media_sender = None
        sender._wcdb_root = sender._wcdb_account = "offline"
        for name in ("_hwnd", "_navigate", "_type", "_pause", "_key"):
            setattr(sender, name, Mock())
        self.a._ensure_sender.return_value = sender
        with patch.object(postmsg, "_wcdb_wal_stamp", return_value=1), \
                patch.object(postmsg, "time", NS(sleep=Mock())):
            self.assertIs(sender.send_text("test", "direct"), False)
            self.assertFalse((await self.a._deliver_outbox(item))[0])
        self.assertEqual(item["status"], "unknown")
        self.assertEqual(sender._key.call_count, 2)

    async def test_screen_busy_does_not_consume_attempt(self):
        item = await self.queue("one")
        await self.a.deferred_confirm("all")
        self.a._stopping = False
        def busy(*args):
            self.a._stopping = True
            raise ScreenBusy("busy")
        self.bot.send_text.side_effect = busy
        await asyncio.wait_for(self.a._outbox_loop(), timeout=3)
        stored, = self.a._outbox_store.load()
        self.assertEqual(stored["attempts"], 0)
        self.assertEqual(stored["status"], "approved")
        self.assertFalse(stored.get("inflight_part"))

    async def test_cancelled_worker_during_sender_recovers_unknown(self):
        item = await self.queue("one")
        await self.a.deferred_confirm("all")
        self.a._stopping = False
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def send(*args):
            loop.call_soon_threadsafe(started.set)
            release.wait(3)
            return True
        self.bot.send_text.side_effect = send
        task = asyncio.create_task(self.a._outbox_loop())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertFalse((await self.a.deferred_drop(item["id"]))[0])
            task.cancel()
            await asyncio.wait_for(task, timeout=2)
        finally:
            release.set()
        recovered, = self.a._outbox_store.load()
        self.assertEqual(recovered["status"], "unknown")
        self.assertEqual(recovered["inflight_part"], "text")
        self.bot.send_text.assert_called_once()

    async def test_lost_wal_after_enter_is_uncertain(self):
        item = await self.queue("one")
        sender = object.__new__(postmsg.PostMsgSender)
        sender.media_sender = None
        sender._wcdb_root = sender._wcdb_account = "offline"
        for name in ("_hwnd", "_navigate", "_type", "_pause", "_key"):
            setattr(sender, name, Mock())
        self.a._ensure_sender.return_value = sender
        with patch.object(postmsg, "_wcdb_wal_stamp", side_effect=[123, 0]), \
                patch.object(postmsg, "time", NS(sleep=Mock())):
            await self.a._deliver_outbox(item)
        self.assertEqual(item["status"], "unknown")

    async def test_queued_media_through_postmsg_and_single(self):
        item = await self.queue(files=[self.media("report.pdf")])
        outer = object.__new__(postmsg.PostMsgSender)
        inner = object.__new__(window.SingleWindowSender)
        outer.media_sender = inner
        outer.media_clipboard_fallback = True
        outer.screen_classes = outer.screen_processes = []
        inner._lock = threading.RLock()
        def ambiguous(*args):
            inner._image_maybe_sent = True
            return False
        inner.send_file = Mock(side_effect=ambiguous)
        self.a._ensure_sender.return_value = outer
        native = sys.modules["vchatgo.sender.uia_native"]
        with patch.multiple(native, create=True, wait_not_fullscreen=Mock(return_value=True),
                            describe_screen_state=Mock(), screen_state=Mock()):
            await self.a._deliver_outbox(item)
        self.assertEqual(item["status"], "unknown")
        inner.send_file.assert_called_once()

    async def test_text_enter_never_triggers_second_backend(self):
        outer = object.__new__(postmsg.PostMsgSender)
        inner = object.__new__(window.SingleWindowSender)
        outer.media_sender = inner
        outer._uia_until = 0
        outer._wcdb_root = outer._wcdb_account = "offline"
        outer._hwnd = Mock(side_effect=AssertionError("unexpected fallback"))
        inner._lock = threading.RLock()
        def ambiguous(*args, **kwargs):
            inner._text_maybe_sent = True
            return False
        inner.send_text = Mock(side_effect=ambiguous)
        with patch.object(postmsg, "_wcdb_wal_stamp", return_value=1):
            self.assertIsNone(outer.send_queued("text", "test", "hello", None))
        inner.send_text.assert_called_once()
        outer._hwnd.assert_not_called()

    async def test_busy_text_does_not_fall_back(self):
        outer = object.__new__(postmsg.PostMsgSender)
        outer.media_sender = Mock()
        outer.media_sender.send_text.side_effect = ScreenBusy("busy")
        outer._uia_until = 0
        outer._wcdb_root = outer._wcdb_account = "offline"
        outer._hwnd = Mock(side_effect=AssertionError("unexpected fallback"))
        with self.assertRaises(ScreenBusy), patch.object(postmsg, "_wcdb_wal_stamp", return_value=1):
            outer.send_queued("text", "test", "hello", None)
        outer._hwnd.assert_not_called()

    async def test_run_and_terminate_share_shutdown(self):
        a = self.a
        a._watch_task = a._media_task = a._outbox_task = None
        a._drop_voice_runtime = Mock()
        a.source = NS(stop=AsyncMock())
        started, release = asyncio.Event(), asyncio.Event()

        async def stop():
            started.set()
            await release.wait()

        a.bus.stop = AsyncMock(side_effect=stop)
        task = a._status_task = asyncio.create_task(asyncio.Event().wait())
        first = asyncio.create_task(a.terminate())
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(a._shutdown())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        await a.terminate()
        a.bus.stop.assert_awaited_once()
        a.source.stop.assert_awaited_once()
        self.assertTrue(task.cancelled())
        self.assertIsNone(a._status_task)

    async def test_shutdown_drains_in_progress_save(self):
        item = await self.queue("one")
        save = self.a._outbox_store.save
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def slow_save(items):
            loop.call_soon_threadsafe(started.set)
            release.wait(3)
            save(items)
        with patch.object(self.a._outbox_store, "save", side_effect=slow_save):
            self.a._outbox_task = asyncio.create_task(
                self.a._outbox_set(item, status="sending", inflight_part="text"))
            await asyncio.wait_for(started.wait(), 2)
            try:
                stop = asyncio.create_task(self.a._stop_outbox())
                await asyncio.sleep(0)
                self.assertFalse(stop.done())
            finally:
                release.set()
            await asyncio.wait_for(stop, 2)
        self.assertEqual(self.a._outbox_store.load()[0]["status"], "unknown")
        self.assertIsNone(self.a._outbox_task)
        with self.assertRaises(OSError):
            await self.queue("new")

    async def test_invalid_created_never_overwrites_queue(self):
        item = await self.queue("one")
        item["created"] = "invalid"
        self.a._outbox_store.save([item])
        with self.assertRaises(ValueError):
            self.a._outbox_store.load()

    async def test_approval_and_drop_skip_unknown_in_mixed_queue(self):
        check = await self.queue("check")
        check.update(status="unknown", inflight_part="text")
        normal = await self.queue("normal")
        self.assertTrue((await self.a.deferred_confirm("all"))[0])
        self.assertEqual(normal["status"], "approved")
        self.assertTrue((await self.a.deferred_drop("all"))[0])
        self.assertEqual(self.a._outbox_store.load(), [check])

    async def test_legacy_bom_list_and_unknown_fields_survive(self):
        old = dict(id="wxg-20000101-000000-abcd", status="pending", target="test",
                   text="old", custom={"route": 1})
        self.a._outbox_store.path.write_text(json.dumps([old]), encoding="utf-8-sig")
        self.a._outbox_items = self.a._outbox_store.load()
        self.assertTrue((await self.a.deferred_confirm(old["id"]))[0])
        stored, = self.a._outbox_store.load()
        self.assertEqual(stored["custom"], old["custom"])
        self.assertEqual(stored["status"], "approved")

    async def test_unsupported_queue_version_kept_intact(self):
        path = self.a._outbox_store.path
        raw = b'{"version":999,"items":[]}'
        path.write_bytes(raw)
        with self.assertRaises(ValueError):
            self.a._outbox_store.load()
        self.assertEqual(path.read_bytes(), raw)

    async def test_incomplete_part_on_disk_is_never_approved(self):
        item = await self.queue("old")
        item.update(inflight_part="text", status="approved", approved=True)
        self.a._outbox_store.save([item])
        self.a._outbox_items = self.a._outbox_store.load()
        self.assertIsNone(self.a._outbox_pick({"busy": False}))
        self.assertEqual(self.a._outbox_items[0]["status"], "unknown")

    async def test_reload_after_final_commit_no_second_call(self):
        item = await self.queue("done")
        self.assertTrue((await self.a._deliver_outbox(item))[0])
        self.a._outbox_items = self.a._outbox_store.load()
        self.assertTrue((await self.a._deliver_outbox(self.a._outbox_items[0]))[0])
        self.bot.send_text.assert_called_once()

    async def test_pending_survives_restart(self):
        item = await self.queue("persist")
        self.assertEqual(self.a._outbox_store.load(), [item])
        self.assertEqual(self.a._outbox_pick({"busy": False}), item)


class OutboxRuleTests(unittest.TestCase):
    def test_selection_preserves_visible_numbers(self):
        items = [dict(id="a", status="unknown"), dict(id="b", status="pending")]
        self.assertEqual(adapter.outbox.select(items, "第1条"), [])
        self.assertEqual(adapter.outbox.select(items, "第2条"), [items[1]])
        self.assertEqual(adapter.outbox.select(items, "all"), [items[1]])

    def test_expiry_uses_last_resume(self):
        item = dict(status="pending", created=1, resumed_at=9)
        self.assertFalse(adapter.outbox.expired(item, now=10, ttl=1))
        self.assertTrue(adapter.outbox.expired(item, now=11, ttl=1))
        item["status"] = "unknown"
        self.assertFalse(adapter.outbox.expired(item, now=99, ttl=1))

    def test_retry_boundary(self):
        plan = adapter.outbox.retry_plan
        item = dict(attempts=3, approved=True)
        self.assertIsNone(plan(item, "failed"))
        busy = plan(item, "SCREEN_BUSY test")
        self.assertEqual((busy.delay, busy.attempts, busy.notify), (2, 2, False))
        self.assertIsNone(plan(dict(attempts=1), "MEDIA_MISSING file"))
        self.assertEqual(plan(dict(attempts=1), "failed").delay, 5)
        with self.assertRaises(ValueError):
            plan(dict(status="unknown"), "failed")

    def test_pick_at_deadline(self):
        item = dict(status="approved", retry_after=10)
        self.assertIsNone(adapter.outbox.pick([item], busy=True, now=9))
        self.assertIs(adapter.outbox.pick([item], busy=True, now=10), item)


class ClientContractTests(unittest.TestCase):
    def setUp(self):
        self.sender = object.__new__(window.SingleWindowSender)
        self.nodes = []
        self.auto = NS(ControlFromHandle=lambda h: h,
                       WalkControl=lambda root, maxDepth: ((c, 1) for c in self.nodes))
        self.sender._uia = lambda: self.auto
        self.sender._title = lambda hwnd: "fallback (7)"

    def test_session_rows_do_not_include_search_results(self):
        row = NS(AutomationId="session_item_team (12)")
        self.nodes = [NS(AutomationId="search_item_team"), object(), row]
        self.assertEqual(self.sender._session_rows(1), [(row, "team (12)")])
        self.assertEqual(self.sender._session_names(1), ["team"])

    def test_label_and_fallback(self):
        self.assertEqual(self.sender._label(1), "fallback")
        self.nodes = [object(), NS(AutomationId="chat.current_chat_name_label", Name="team (2)")]
        self.assertEqual(self.sender._label(1), "team")

    def test_controls_require_exact_ids_and_refresh(self):
        self.nodes = [NS(AutomationId="preview_chat_input_field"), object()]
        self.assertEqual(self.sender._controls(1), (None, None))
        inp, msgs = NS(AutomationId="chat_input_field"), NS(AutomationId="chat_message_list")
        self.nodes = [inp, msgs]
        self.assertEqual(self.sender._controls(1), (inp, msgs))
        self.nodes = []
        self.assertEqual(self.sender._controls(1), (None, None))

    def test_message_list_requires_type_and_name(self):
        msgs = NS(ControlTypeName="ListControl", Name="消息")
        self.nodes = [NS(ControlTypeName="ButtonControl", Name="消息"), msgs]
        self.assertEqual(self.sender._message_root(1), (1, msgs))

    def test_empty_root(self):
        self.assertEqual(self.sender._controls(None), (None, None))
        self.assertEqual(self.sender._session_rows(None), [])
        self.assertEqual(self.sender._message_root(None), (None, None))

    def test_search_overlay_is_not_ready(self):
        with patch.dict(sys.modules, {"uiautomation": self.auto}):
            self.nodes = [NS(AutomationId="search_list")]
            self.assertFalse(self.sender._has_real_uia_controls([1]))
            self.nodes.append(NS(AutomationId="chat_input_field"))
            self.assertTrue(self.sender._has_real_uia_controls([1]))


class SenderTests(unittest.TestCase):
    def test_file_dispatch(self):
        sender = Mock()
        sender._lock = threading.Lock()
        sender._coerce_viewable_image.return_value = ("converted.jpg", None)
        sender._send_image_locked.return_value = True
        for name in ("a.txt", "b.csv", "c.md", "d.json", "e.mp4", "f.pdf"):
            self.assertTrue(window.SingleWindowSender.send_file(sender, "test", name))
            sender._send_image_locked.assert_called_with("test", name)
        sender._coerce_viewable_image.assert_not_called()
        window.SingleWindowSender.send_file(sender, "test", "g.PNG")
        sender._send_image_locked.assert_called_with("test", "converted.jpg")

    def simulate_enter(self, value):
        path = sandbox / "draft.txt"
        path.write_bytes(b"draft")
        s, edit = Mock(), Mock()
        s._keep_window = False
        s._target.return_value = 123
        s._label.return_value = "test"
        s._render_children.return_value = []
        s._controls_retry.return_value = (edit, "before")
        s._controls.return_value = (edit, "after")
        s._tail.side_effect = lambda messages: messages
        s._clipboard_get_text.return_value = "saved"
        s._draft_count.return_value = 0
        s._uia_has_draft.return_value = True
        edit.GetValuePattern.return_value.Value = value
        clock = NS(time=count().__next__, sleep=lambda _: None)
        with patch.object(window, "time", clock):
            result = window.SingleWindowSender._send_image_locked(s, "test", str(path))
        edit.SendKeys.assert_any_call("{Enter}", waitTime=0.1)
        s._clipboard_set_text.assert_called_once_with("saved")
        return result

    def test_draft_still_present(self):
        self.assertFalse(self.simulate_enter("\ufffc"))

    def test_draft_cleared_and_list_changed(self):
        self.assertTrue(self.simulate_enter(""))


if __name__ == "__main__":
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit("Use: python -I -B -S tests/run_compat.py")
    with tempfile.TemporaryDirectory(prefix="vchatgo-offline-") as folder:
        sandbox = Path(folder).resolve()
        restrict_io(sandbox)
        offline_modules(sandbox)
        unittest.main(verbosity=2)
