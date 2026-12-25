import unittest
from main import (
    extract_say_payload,
    format_position,
    is_sensitive_chat_command,
    match_bot,
    parse_yb_command,
    sort_bots_for_display,
    verify_bearer_secret,
)


class TestYayambAstrBotHelpers(unittest.TestCase):
    def test_parse_yb_command_aliases(self):
        self.assertEqual(parse_yb_command("/yb list"), ["list"])
        self.assertEqual(parse_yb_command("/yamb bind 123456"), ["bind", "123456"])
        self.assertEqual(parse_yb_command("/yayamb start wddbot"), ["start", "wddbot"])
        self.assertEqual(parse_yb_command("/yb"), [])
        self.assertEqual(parse_yb_command("other cmd"), [])

    def test_extract_say_payload(self):
        self.assertEqual(
            extract_say_payload("/yb say wddbot /tsl menu"),
            ("wddbot", "/tsl menu"),
        )
        self.assertEqual(
            extract_say_payload("/yayamb chat BotA hello world 123"),
            ("BotA", "hello world 123"),
        )
        self.assertIsNone(extract_say_payload("/yb say onlybot"))

    def test_sensitive_command_filter(self):
        self.assertTrue(is_sensitive_chat_command("/login mypass"))
        self.assertTrue(is_sensitive_chat_command("/msg Alice secret"))
        self.assertTrue(is_sensitive_chat_command("/w Bob hi"))
        self.assertFalse(is_sensitive_chat_command("/tsl menu"))
        self.assertFalse(is_sensitive_chat_command("hello everyone"))

    def test_verify_bearer_secret(self):
        self.assertTrue(verify_bearer_secret("", ""))
        self.assertTrue(verify_bearer_secret("Bearer abc123", "abc123"))
        self.assertFalse(verify_bearer_secret("Bearer wrong", "abc123"))
        self.assertFalse(verify_bearer_secret("Basic abc123", "abc123"))

    def test_match_bot(self):
        bots = [
            {"id": "1111-aaaa", "mcUsername": "wddbot", "name": "仓库号"},
            {"id": "2222-bbbb", "mcUsername": "Raver_tao_", "name": "主号"},
        ]
        bot, err = match_bot(bots, "wddbot")
        self.assertIsNone(err)
        self.assertEqual(bot["id"], "1111-aaaa")

        bot2, err2 = match_bot(bots, "主号")
        self.assertIsNone(err2)
        self.assertEqual(bot2["id"], "2222-bbbb")

        bot3, err3 = match_bot(bots, "nonexistent")
        self.assertIsNone(bot3)
        self.assertIn("未找到", err3)

    def test_sort_and_format_position(self):
        bots = [
            {"id": "1", "mcUsername": "Beta", "state": {"status": "offline"}, "canManage": True},
            {"id": "2", "mcUsername": "Zeta", "state": {"status": "online"}, "canManage": True},
            {"id": "3", "mcUsername": "Alpha", "state": {"status": "online"}, "canManage": True},
        ]
        ordered = sort_bots_for_display(bots)
        self.assertEqual([b["mcUsername"] for b in ordered], ["Alpha", "Zeta", "Beta"])
        self.assertEqual(format_position({"x": 12.6, "y": 64.1, "z": -88.9}), "(13, 64, -89)")
        self.assertEqual(format_position(None), "")


if __name__ == "__main__":
    unittest.main()
