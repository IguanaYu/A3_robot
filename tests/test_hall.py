"""Check the hall routing without sending to the display computers."""
import unittest
from unittest.mock import patch

import hall_test as hall
from screens import Catalog


class HallRoutingTests(unittest.TestCase):
    def test_direct_send_and_record_use_the_same_device(self):
        with patch.object(hall.socket, "socket") as socket, patch.object(hall, "record") as record, \
                patch("builtins.print"):
            sock = socket.return_value.__enter__.return_value
            for number, (name, ip, port) in hall.SCREENS.items():
                with self.subTest(screen=name):
                    hall.command([str(number), "2"])
                    sock.connect.assert_called_with((ip, port))
                    sock.send.assert_called_with(hall.frame(2))
                    record.assert_called_with("直连", number, 2)
            self.assertEqual(sock.send.call_count, 7)

    def test_old_number_cannot_redirect_a_verified_page(self):
        old = dict(number=4, name="公司介绍", ip="10.7.101.245", port=19059,
                   page=6, title="公司简介", method="直连", status="正确")
        homepage = dict(old, number=1, name="首页", ip="10.7.101.246")
        self.assertEqual(hall.approved([old, homepage]), {(1, 6): "公司简介"})
        self.assertEqual(hall.approved([old, dict(old, number=1, status="异常")]), {})

    def test_future_screen_keeps_its_own_port_through_sync_and_retest(self):
        row = dict(number=7, name="未来展望", ip="10.7.101.247", port=18959,
                   page=2, title="测试页", method="直连", status="正确")
        self.assertEqual(hall.approved([dict(row, port=19059)]), {})
        catalog = {"screens": [], "mode": "manual"}
        with patch.object(hall, "readings", return_value=[row]), patch("builtins.input", return_value="y"), \
                patch.object(hall, "api", return_value=catalog) as api, patch("builtins.print"):
            hall.sync()
            api.assert_called_with("/save", catalog)
            screen, = Catalog.model_validate(catalog).screens
            self.assertEqual((screen.alias, screen.port), ("7号屏", 18959))
            api.side_effect = [catalog, {"state": "sent"}]
            hall.test_workbench(7, 2)
            api.assert_called_with("/trial", screen.pages[0].binding(screen).model_dump())
            catalog["screens"][0]["port"] = 19059
            with self.assertRaises(ValueError):
                hall.match_screen(catalog, 7)
