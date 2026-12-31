"""Focused tests for QQPilot parsing, classification, and helper discovery."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_qqpilot_plugin_tests"
if PACKAGE not in sys.modules:
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = package


def _load(name: str):
    full_name = f"{PACKAGE}.{name}"
    spec = importlib.util.spec_from_file_location(full_name, ROOT / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


protocol = _load("protocol")
conversation_store = _load("conversation_store")
helpers = _load("helpers")


def _message(
    username: str,
    content: str,
    timestamp: str = "2026-01-01 10:00",
    images: tuple[str, ...] = (),
):
    fingerprint = protocol.message_fingerprint(timestamp, username, content, images)
    return protocol.InboundMessage(
        timestamp_text=timestamp,
        username=username,
        content=content,
        timestamp_seconds=protocol.parse_timestamp(timestamp),
        images=list(images),
        fingerprint=fingerprint,
        user_id=protocol.stable_user_id(username),
    )


class ProtocolTests(unittest.TestCase):
    def test_parses_wrapped_chat_text_and_attaches_images_to_last_entry(self):
        body = {
            "model": "astrbot",
            "messages": [
                {"role": "system", "content": "prompt"},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "[time]\n11-09 20:19:59 \n\n [username] \n Alice \n\n "
                                "[content] \n first\n"
                                "[time] 2026-11-09 20:20:10 [username] Bob "
                                "[content] second"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AAAA"},
                        },
                    ],
                },
                {"role": "assistant", "content": "ignored"},
            ],
        }
        parsed = protocol.parse_chat_request(
            body, now=datetime(2026, 11, 9, 20, 30)
        )
        self.assertEqual(parsed.model, "astrbot")
        self.assertEqual([item.username for item in parsed.messages], ["Alice", "Bob"])
        self.assertEqual(parsed.messages[0].content, "first")
        self.assertEqual(parsed.messages[0].images, [])
        self.assertEqual(
            parsed.messages[1].images, ["data:image/png;base64,AAAA"]
        )
        self.assertEqual(parsed.messages[1].timestamp_text, "2026-11-09 20:20:10")

    def test_duplicate_history_entries_are_deduplicated(self):
        entry = (
            "[time] 2026-01-01 10:00 [username] Alice [content] hello"
        )
        body = {
            "model": "m",
            "messages": [
                {"role": "user", "content": entry},
                {"role": "user", "content": entry},
            ],
        }
        parsed = protocol.parse_chat_request(body)
        self.assertEqual(len(parsed.messages), 1)

    def test_completion_contains_all_attachment_fields(self):
        completion = protocol.build_completion(
            "m",
            "hello",
            images=["data:image/png;base64,AAAA"],
            audios=["data:audio/wav;base64,BBBB"],
            files=["data:application/pdf;base64,CCCC"],
        )
        message = completion["choices"][0]["message"]
        self.assertTrue(
            message["images"][0]["image_url"]["url"].startswith(
                "data:image/png;base64"
            )
        )
        self.assertTrue(
            message["audios"][0]["audio_url"]["url"].startswith(
                "data:audio/wav;base64"
            )
        )
        self.assertTrue(
            message["files"][0]["file_url"]["url"].startswith(
                "data:application/pdf"
            )
        )
        chunks = protocol.build_stream_chunks(completion)
        self.assertIn("files", chunks[1]["choices"][0]["delta"])
        self.assertTrue(protocol.encode_sse(chunks).endswith(b"data: [DONE]\n\n"))


class ConversationStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = conversation_store.ConversationStore(
            Path(self.tempdir.name) / "qqpilot.sqlite3"
        )
        self.store.initialize()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_chat_name_with_member_count_identifies_group_and_is_stable(self):
        first = self.store.resolve(
            [_message("Alice", "hello")],
            chat_name="AIGC魔法课堂—1 (53)",
        )
        second = self.store.resolve(
            [_message("Alice", "hello again")],
            chat_name="AIGC魔法课堂—1 (54)",
        )
        self.assertEqual(first.kind, "group")
        self.assertEqual(first.title, "AIGC魔法课堂—1")
        self.assertEqual(first.conversation_id, second.conversation_id)
        self.assertTrue(first.conversation_id.startswith("qqpilot_group_"))

    def test_chat_name_without_count_uses_participants_for_kind(self):
        private = self.store.resolve(
            [_message("Alice", "hi")], chat_name="Alice"
        )
        group = self.store.resolve(
            [_message("Alice", "hi"), _message("Bob", "hello")],
            chat_name="Friends",
        )
        self.assertEqual(private.kind, "private")
        self.assertEqual(group.kind, "group")

    def test_missing_chat_name_falls_back_to_history_classification(self):
        private = self.store.resolve([_message("Alice", "hi")])
        group = self.store.resolve(
            [_message("Alice", "hi"), _message("Bob", "hello")]
        )
        self.assertEqual(private.kind, "private")
        self.assertEqual(group.kind, "group")
        self.assertTrue(group.title)

    def test_global_dedupe_survives_chat_identity_change(self):
        message = _message("Alice", "hello")
        first = self.store.resolve([message], chat_name="Group A (2)")
        self.store.record_messages(first.conversation_id, [message])
        second = self.store.resolve([message], chat_name="Group B (2)")
        self.assertNotEqual(first.conversation_id, second.conversation_id)
        self.assertIn(
            message.fingerprint,
            self.store.known_fingerprints_global([message.fingerprint]),
        )


class HelperTests(unittest.TestCase):
    def test_finds_scripts_from_qqpilots_linux_next_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "get_chat_name.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (scripts / "UploadFiles.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(
                helpers.find_helper(root, "get_chat_name"),
                scripts / "get_chat_name.sh",
            )
            self.assertEqual(
                helpers.find_helper(root, "upload_files"),
                scripts / "UploadFiles.sh",
            )

    def test_finds_windows_dlc_programs_in_data_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "get_chat_name.exe").write_bytes(b"")
            (root / "UploadFiles.exe").write_bytes(b"")
            self.assertEqual(
                helpers.find_helper(root, "get_chat_name"),
                (root / "get_chat_name.exe").resolve(),
            )
            self.assertEqual(
                helpers.find_helper(root, "upload_files"),
                (root / "UploadFiles.exe").resolve(),
            )

    def test_normalizes_noisy_ocr_and_json_output(self):
        self.assertEqual(
            helpers.normalize_chat_name("\n 第一行 \n 第二行"), "第一行"
        )
        self.assertEqual(
            helpers._extract_linux_chat_name('noise\n{"name": "群名", "api": "cc"}'),
            "群名",
        )
        self.assertEqual(
            conversation_store.split_chat_name("Group（12）"), ("Group", 12)
        )

    def test_upload_without_helper_is_reported_as_unavailable(self):
        runner = helpers.HelperRunner("")
        ok, detail = asyncio.run(runner.upload_files(["missing.txt"]))
        self.assertFalse(ok)
        self.assertTrue(detail)


class _FakeHelperRunner(helpers.HelperRunner):
    def __init__(self, responses, writer=None):
        super().__init__("")
        self.responses = list(responses)
        self.calls = []
        self.writer = writer

    async def _run(self, path, args):
        self.calls.append(list(args))
        if self.writer is not None:
            self.writer(args)
        return self.responses.pop(0) if self.responses else None


class WindowsChatNameTests(unittest.IsolatedAsyncioTestCase):
    V1_HELP = (
        "get_chat_name :截图后使用OCR读取聊天名称\n"
        "选项:\n  -l, --language <语言>\n  -o, --output <文件>\n"
    )
    V2_HELP = "截图后读取指定位置的群聊名称。\n"

    async def test_v2_is_detected_from_help_and_read_from_stdout(self):
        runner = _FakeHelperRunner(
            [(0, self.V2_HELP, ""), (0, "测试群 (53)\n", "")]
        )
        runner.get_chat_name_path = Path("get_chat_name.exe")
        name = await runner.get_chat_name()
        self.assertEqual(name, "测试群 (53)")
        self.assertEqual(runner.calls, [["-h"], []])

    async def test_v1_output_file_is_read_with_language_option(self):
        def write_output(args):
            if "-o" in args:
                Path(args[-1]).write_text("Windows OCR 群名", encoding="utf-8")

        runner = _FakeHelperRunner(
            [(0, self.V1_HELP, ""), (0, "", "")], writer=write_output
        )
        runner.get_chat_name_path = Path("get_chat_name.exe")
        name = await runner.get_chat_name()
        self.assertEqual(name, "Windows OCR 群名")
        self.assertEqual(runner.calls[0], ["-h"])
        self.assertEqual(runner.calls[1][:2], ["-l", "zh-Hans-CN"])
        self.assertEqual(runner.calls[1][2], "-o")

    async def test_failed_first_attempt_retries_without_arguments(self):
        runner = _FakeHelperRunner(
            [
                (0, self.V1_HELP, ""),
                (2, "", "语言包不可用"),
                (0, "回退后的名称", ""),
            ]
        )
        runner.get_chat_name_path = Path("get_chat_name.exe")
        name = await runner.get_chat_name()
        self.assertEqual(name, "回退后的名称")
        self.assertEqual(runner.calls[0], ["-h"])
        self.assertEqual(runner.calls[2], [])

    def test_config_generation_message_is_not_a_chat_name(self):
        self.assertEqual(helpers.normalize_chat_name("不存在配置文件，自动生成。"), "")


class WebSocketProtocolTests(unittest.TestCase):
    PNG_BASE64 = "iVBORw0KGgo="

    def _push(self):
        return {
            "operation": "NewMessage",
            "chatName": "测试群 (53)",
            "messages": [
                {
                    "time": "2026-07-12T10:54:54.1300132+08:00",
                    "name": "Alice",
                    "realName": "alice",
                    "content": "你好",
                    "ownByMySelf": False,
                    "image": [self.PNG_BASE64],
                },
                {
                    "time": "2026-07-12T10:55:00+08:00",
                    "name": "我",
                    "realName": "me",
                    "content": "自己发的",
                    "ownByMySelf": True,
                },
            ],
        }

    def test_parses_new_message_push(self):
        push = protocol.parse_new_message(self._push())
        self.assertEqual(push.chat_name, "测试群 (53)")
        self.assertEqual(len(push.messages), 2)

        first = push.messages[0]
        self.assertEqual(first.username, "Alice")
        self.assertEqual(first.user_id, protocol.stable_user_id("alice"))
        self.assertEqual(first.content, "你好")
        self.assertFalse(first.own_by_self)
        self.assertEqual(first.images, [f"data:image/png;base64,{self.PNG_BASE64}"])

        self.assertTrue(push.messages[1].own_by_self)

    def test_repeated_pushes_keep_stable_fingerprints(self):
        first = protocol.parse_new_message(self._push())
        second = protocol.parse_new_message(self._push())
        self.assertEqual(
            [message.fingerprint for message in first.messages],
            [message.fingerprint for message in second.messages],
        )

    def test_store_suppresses_a_repeated_push(self):
        with tempfile.TemporaryDirectory() as directory:
            store = conversation_store.ConversationStore(
                Path(directory) / "qqpilot.sqlite3"
            )
            store.initialize()
            message = protocol.parse_new_message(self._push()).messages[0]
            conversation = store.resolve([message], chat_name="测试群 (53)")
            store.record_messages(conversation.conversation_id, [message])

            again = protocol.parse_new_message(self._push()).messages[0]
            self.assertIn(
                again.fingerprint,
                store.known_fingerprints_global([again.fingerprint]),
            )

    def test_build_ws_messages_splits_text_and_attaches_media(self):
        messages = protocol.build_ws_messages(
            ["你好", "再见"],
            ["data:image/png;base64,AAAA"],
            ["data:audio/wav;base64,BBBB"],
            ["data:application/pdf;base64,CCCC"],
        )
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["content"], "你好")
        self.assertEqual(messages[1]["content"], "再见")
        self.assertEqual(messages[0]["image"], ["data:image/png;base64,AAAA"])
        self.assertEqual(messages[0]["audios"], ["data:audio/wav;base64,BBBB"])
        self.assertEqual(messages[0]["files"], ["data:application/pdf;base64,CCCC"])

        self.assertEqual(protocol.build_ws_messages([], [], [], []), [])
        only_image = protocol.build_ws_messages([], ["data:image/png;base64,AAAA"])
        self.assertEqual(only_image[0]["content"], "")
        self.assertEqual(only_image[0]["image"], ["data:image/png;base64,AAAA"])


class WebSocketRequestTests(unittest.TestCase):
    def test_request_carries_the_authorization_field(self):
        payload = protocol.build_ws_request(
            "SendMessage",
            "secret",
            identifier="测试群",
            messages=[{"content": "你好"}],
        )
        self.assertEqual(payload["operation"], "SendMessage")
        self.assertEqual(payload["authorization"], "secret")
        self.assertEqual(payload["identifier"], "测试群")

    def test_request_without_a_key_has_no_authorization_field(self):
        self.assertNotIn("authorization", protocol.build_ws_request("GetChatNames"))
        self.assertNotIn(
            "authorization", protocol.build_ws_request("GetChatNames", "   ")
        )


if __name__ == "__main__":
    unittest.main()
