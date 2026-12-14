"""The Payloads tab's folder read: each .bin / .elf with its size and a picture of the same name, never a file from
outside the folder; and the two WebSocket commands that serve it."""
import base64
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_issue1_connection import load_integration  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24


class Connection:
    def __init__(self):
        self.results, self.errors = [], []

    def send_result(self, *args):
        self.results.append(args)

    def send_error(self, *args):
        self.errors.append(args)


class PayloadFilesTests(unittest.TestCase):
    def setUp(self):
        self.integration, _flow = load_integration()
        self.pf = self.integration.payload_files
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "payloads")
        os.mkdir(self.dir)

    def put(self, name, body=b"x"):
        Path(self.dir, name).write_bytes(body)

    def test_payloads_by_name_with_size_and_no_picture(self):
        self.put("ftp.bin", b"1234")
        self.put("app.elf", b"12")
        self.put("notes.txt")
        self.put("linux.bin")  # hidden, as before
        os.mkdir(os.path.join(self.dir, "sub.bin"))
        self.assertEqual(self.pf.list_payloads(self.dir), [
            {"name": "app.elf", "size": 2, "picture": None},
            {"name": "ftp.bin", "size": 4, "picture": None},
        ])

    def test_missing_folder_is_created(self):
        folder = os.path.join(self.tmp.name, "new")
        self.assertEqual(self.pf.list_payloads(folder), [])
        self.assertTrue(os.path.isdir(folder))

    def test_picture_of_the_same_name_any_case(self):
        self.put("Linux-1gb.bin")
        self.put("linux-1GB.PNG", PNG)
        self.put("ftp.bin")
        self.put("ftp.txt")
        items = {i["name"]: i for i in self.pf.list_payloads(self.dir)}
        self.assertIsNotNone(items["Linux-1gb.bin"]["picture"])
        self.assertIsNone(items["ftp.bin"]["picture"])
        got = self.pf.read_picture(self.dir, "Linux-1gb.bin")
        self.assertEqual(got["version"], items["Linux-1gb.bin"]["picture"])
        self.assertEqual(got["url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertIsNone(self.pf.read_picture(self.dir, "ftp.bin"))

    def test_png_wins_over_jpg_and_webp_and_types_match(self):
        self.put("a.bin")
        self.put("a.webp", b"W")
        self.put("a.jpg", b"J")
        self.assertTrue(self.pf.read_picture(self.dir, "a.bin")["url"].startswith("data:image/jpeg;base64,"))
        self.put("a.png", PNG)
        self.assertTrue(self.pf.read_picture(self.dir, "a.bin")["url"].startswith("data:image/png;base64,"))
        self.put("b.elf")
        self.put("b.webp", b"W")
        self.assertTrue(self.pf.read_picture(self.dir, "b.elf")["url"].startswith("data:image/webp;base64,"))

    def test_bin_and_elf_of_one_name_share_the_picture(self):
        self.put("ftp.bin")
        self.put("ftp.elf")
        self.put("ftp.png", PNG)
        self.assertEqual({i["name"]: bool(i["picture"]) for i in self.pf.list_payloads(self.dir)},
                         {"ftp.bin": True, "ftp.elf": True})

    def test_version_changes_when_the_picture_does(self):
        self.put("a.bin")
        self.put("a.png", PNG)
        before = self.pf.list_payloads(self.dir)[0]["picture"]
        self.put("a.png", PNG + b"more")
        self.assertNotEqual(self.pf.list_payloads(self.dir)[0]["picture"], before)
        os.remove(os.path.join(self.dir, "a.png"))
        self.assertIsNone(self.pf.list_payloads(self.dir)[0]["picture"])

    def test_nothing_from_outside_the_folder(self):
        secret = Path(self.tmp.name, "secrets.yaml")
        secret.write_text("api_password: hunter2")
        self.put("a.bin")
        os.symlink(secret, os.path.join(self.dir, "a.png"))      # picture link leading out
        os.symlink(secret, os.path.join(self.dir, "out.bin"))    # payload link leading out
        os.symlink(os.path.join(self.dir, "a.bin"), os.path.join(self.dir, "same.bin"))  # link inside: fine
        items = self.pf.list_payloads(self.dir)
        self.assertEqual([i["name"] for i in items], ["a.bin", "same.bin"])
        self.assertIsNone(items[0]["picture"])
        self.assertIsNone(self.pf.read_picture(self.dir, "a.bin"))
        self.assertIsNone(self.pf.read_picture(self.dir, "out.bin"))

    def test_only_a_listed_payload_by_bare_name(self):
        self.put("a.bin")
        self.put("a.png", PNG)
        Path(self.tmp.name, "b.png").write_bytes(PNG)
        for name in ("a.png", "../b.bin", "b.bin", os.path.join(self.dir, "a.bin"), "", "A.BIN"):
            self.assertIsNone(self.pf.read_picture(self.dir, name), name)

    def test_oversized_picture_is_skipped(self):
        self.put("a.bin")
        self.put("a.png", b"\0" * (self.pf.PICTURE_MAX_BYTES + 1))
        self.put("a.jpg", b"J")
        self.assertTrue(self.pf.read_picture(self.dir, "a.bin")["url"].startswith("data:image/jpeg;"))
        os.remove(os.path.join(self.dir, "a.jpg"))
        self.assertIsNone(self.pf.list_payloads(self.dir)[0]["picture"])
        self.assertIsNone(self.pf.read_picture(self.dir, "a.bin"))


class PayloadWebSocketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.integration, _flow = load_integration()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "a.bin").write_bytes(b"1234")
        Path(self.tmp.name, "a.png").write_bytes(PNG)
        Path(self.tmp.name, "b.elf").write_bytes(b"12")
        patcher = patch.object(self.integration, "PAYLOAD_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

        async def executor(fn, *args):
            return fn(*args)
        self.hass = SimpleNamespace(async_add_executor_job=executor)

    async def test_list_gives_items_and_the_names_for_an_older_panel(self):
        conn = Connection()
        await self.integration.ws_list_payloads(self.hass, conn, {"id": 3, "type": "ps4_goldhen/list_payloads"})
        (msg_id, result), = conn.results
        self.assertEqual(msg_id, 3)
        self.assertEqual(result["payloads"], ["a.bin", "b.elf"])
        self.assertEqual([(i["name"], i["size"], bool(i["picture"])) for i in result["items"]],
                         [("a.bin", 4, True), ("b.elf", 2, False)])
        self.assertEqual(result["payload_dir"], self.tmp.name)

    async def test_picture_or_not_found(self):
        conn = Connection()
        await self.integration.ws_payload_picture(self.hass, conn, {"id": 4, "payload": "a.bin"})
        (msg_id, result), = conn.results
        self.assertEqual((msg_id, result["payload"]), (4, "a.bin"))
        self.assertTrue(result["url"].startswith("data:image/png;base64,"))
        self.assertTrue(result["version"])
        for name in ("b.elf", "a.png", "../a.bin"):
            await self.integration.ws_payload_picture(self.hass, conn, {"id": 5, "payload": name})
        self.assertEqual([e[1] for e in conn.errors], ["not_found"] * 3)
        self.assertEqual(len(conn.results), 1)

    def test_both_commands_are_admin_only(self):
        source = (Path(__file__).resolve().parents[1] / "custom_components/ps4_goldhen/__init__.py").read_text()
        for name in ("ws_list_payloads", "ws_payload_picture"):
            head = source[:source.index(f"async def {name}(")].rsplit("@websocket_api.websocket_command", 1)[1]
            self.assertIn("@websocket_api.require_admin", head, name)


if __name__ == "__main__":
    unittest.main()
