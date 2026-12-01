import json
import unittest

from stream import HyperliquidStream, parse_all_dexs, parse_mids, parse_spot

ADDR = "0x" + "a" * 40


def _all_dexs_message(addr: str, main_value: str, szi: str) -> str:
    return json.dumps(
        {
            "channel": "allDexsClearinghouseState",
            "data": {
                "user": addr,
                "clearinghouseStates": [
                    [
                        "",
                        {
                            "marginSummary": {"accountValue": main_value},
                            "assetPositions": [
                                {
                                    "position": {
                                        "coin": "ETH",
                                        "szi": szi,
                                        "entryPx": "2000",
                                        "positionValue": "4000",
                                        "unrealizedPnl": "0",
                                    }
                                }
                            ],
                        },
                    ],
                    ["xyz", {"marginSummary": {"accountValue": "50"}, "assetPositions": []}],
                ],
            },
        }
    )


class StreamParsingTests(unittest.TestCase):
    def test_parse_all_dexs_splits_positions_and_perp_values(self):
        positions, perp = parse_all_dexs(
            {
                "clearinghouseStates": [
                    [
                        "",
                        {
                            "marginSummary": {"accountValue": "1000.5"},
                            "assetPositions": [
                                {
                                    "position": {
                                        "coin": "ETH",
                                        "szi": "-2",
                                        "entryPx": "2000",
                                        "positionValue": "4000",
                                        "unrealizedPnl": "10",
                                    }
                                }
                            ],
                        },
                    ],
                    ["xyz", {"marginSummary": {"accountValue": "50"}}],
                ]
            }
        )
        self.assertEqual(perp, {"": 1000.5, "xyz": 50.0})
        self.assertAlmostEqual(positions["ETH"]["szi"], -2.0)
        self.assertAlmostEqual(positions["ETH"]["notional"], 4000.0)

    def test_parse_spot_and_mids(self):
        self.assertEqual(
            parse_spot({"spotState": {"balances": [{"coin": "USDC", "total": "500"}]}}),
            [{"coin": "USDC", "total": "500"}],
        )
        self.assertEqual(
            parse_mids({"mids": {"BTC": "60000", "HYPE": "68.9", "bad": "x"}}),
            {"BTC": 60000.0, "HYPE": 68.9},
        )


class StreamCacheTests(unittest.TestCase):
    def setUp(self):
        self.stream = HyperliquidStream("wss://example.invalid/ws")
        self.stream.set_accounts([ADDR])

    def test_messages_populate_snapshots(self):
        self.stream._handle(_all_dexs_message(ADDR, "1000", "-2"))
        self.stream._handle(
            json.dumps(
                {
                    "channel": "spotState",
                    "data": {
                        "user": ADDR,
                        "spotState": {"balances": [{"coin": "USDC", "total": "500"}]},
                    },
                }
            )
        )
        self.stream._handle(
            json.dumps({"channel": "allMids", "data": {"mids": {"BTC": "60000"}}})
        )

        self.assertAlmostEqual(self.stream.positions(ADDR)["ETH"]["szi"], -2.0)
        self.assertEqual(self.stream.perp_by_dex(ADDR), {"": 1000.0, "xyz": 50.0})
        self.assertEqual(
            self.stream.spot_balances(ADDR), [{"coin": "USDC", "total": "500"}]
        )
        mids, mids_ts = self.stream.mids()
        self.assertEqual(mids["BTC"], 60000.0)
        self.assertGreater(mids_ts, 0)

    def test_removed_account_drops_cached_state(self):
        self.stream._handle(_all_dexs_message(ADDR, "1000", "-2"))
        self.assertIsNotNone(self.stream.positions(ADDR))
        self.stream.set_accounts([])
        self.assertIsNone(self.stream.positions(ADDR))
        self.assertIsNone(self.stream.perp_by_dex(ADDR))
        self.assertIsNone(self.stream.spot_balances(ADDR))


if __name__ == "__main__":
    unittest.main()
