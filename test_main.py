import os
import tempfile
import unittest
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from fastapi.testclient import TestClient

# 强制设置测试用的环境变量
os.environ["OW_DB_PATH"] = "test_ow_data.db"
os.environ["OW_CONFIG_PATH"] = "test_config.json"

# 先创建测试配置，再导入 app 避免加载到错误的配置
TEST_CONFIG = {
    "TEAM_MEMBERS": [
        "源氏神#1234",
        "保活大王#5678",
        "盾牌猛击#9999",
        "爱心天使#8888"
    ],
    "HERO_MAPPING": {
        "reinhardt": "莱因哈特",
        "genji": "源氏",
        "ana": "安娜"
    }
}

with open("test_config.json", "w", encoding="utf-8") as f:
    json.dump(TEST_CONFIG, f, ensure_ascii=False, indent=2)

# 现在引入并初始化生成测试数据库
from generate_mock_data import generate_mock_db
generate_mock_db("test_ow_data.db")

import main
from main import app, calc_hero_win_rate, get_team_report, sort_hero_deltas

class TestOWTracker(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def tearDown(self):
        pass

    @classmethod
    def tearDownClass(cls):
        # 跑完测试清理测试生成的临时文件
        for file in ["test_ow_data.db", "test_config.json"]:
            if os.path.exists(file):
                os.remove(file)

    def test_root_endpoint(self):
        """测试根路由是否正确返回 HTML 页面"""
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers.get("content-type", ""))

    def test_report_api(self):
        """测试战报 API 核心计算逻辑和'大王'颁奖逻辑"""
        response = self.client.get("/api/report/7")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        
        # 验证返回结构
        self.assertIn("period", data)
        self.assertIn("players", data)
        self.assertIn("awards", data)
        
        # 验证玩家数据是否完整，排除 or 包含 delta 的情况
        players = data["players"]
        self.assertEqual(len(players), 4) # 4个模拟玩家
        
        for p in players:
            self.assertTrue(p["has_delta"])
            self.assertIn("overall", p)
            self.assertIn("role_stats", p)
            self.assertIn("heroes", p)
        
        # 验证具体的“大王”颁发
        awards = data["awards"]
        # 保活大王死亡率极低且胜率高达80%，应该获得这两个奖
        self.assertEqual(awards.get("确实是会保活大王"), "保活大王#5678")
        self.assertEqual(awards.get("狗运小子（最佳胜率）"), "保活大王#5678")
        
        # 盾牌猛击 1 胜 7 负，1 个消灭 30 阵亡 30000 伤害，应该获得最爱回家大王、传奇刮痧大王与可能要等ELO
        self.assertEqual(awards.get("最爱回家大王"), "源氏神#1234") # 源氏神阵亡/10min 比例最高
        self.assertEqual(awards.get("传奇刮痧大王"), "盾牌猛击#9999")
        self.assertEqual(awards.get("可能真的要等ELO了"), "盾牌猛击#9999")
        
        # 源氏神伤害超高，且击杀最多
        self.assertEqual(awards.get("伤害确实是打满了大王"), "源氏神#1234")
        self.assertEqual(awards.get("真·杀意很大"), "源氏神#1234")
        
        # 爱心天使时长最长，治疗最高，助攻最高
        self.assertEqual(awards.get("应该就没在上班"), "爱心天使#8888")
        self.assertEqual(awards.get("本周小天使"), "爱心天使#8888")
        self.assertEqual(awards.get("真正的团队核心奉献之神"), "爱心天使#8888")

    def test_trend_api(self):
        """测试历史趋势趋势接口"""
        response = self.client.get("/api/trend/源氏神%231234?days=14")
        self.assertEqual(response.status_code, 200)
        trends = response.json()
        self.assertIsInstance(trends, list)
        self.assertGreater(len(trends), 0)
        
        # 检查趋势项内容
        trend_item = trends[0]
        self.assertIn("date", trend_item)
        self.assertIn("kda", trend_item)
        self.assertIn("deaths_10", trend_item)
        self.assertIn("dmg_10", trend_item)
        self.assertIn("heal_10", trend_item)


class TestHeroWinRateSorting(unittest.TestCase):
    """测试英雄胜率计算与按胜率排序功能"""

    def test_calc_hero_win_rate(self):
        self.assertAlmostEqual(calc_hero_win_rate({"wins": 3, "losses": 1}), 0.75)
        self.assertAlmostEqual(calc_hero_win_rate({"wins": 4, "losses": 0}), 1.0)
        self.assertAlmostEqual(calc_hero_win_rate({"wins": 0, "losses": 5}), 0.0)
        self.assertAlmostEqual(calc_hero_win_rate({"wins": 0, "losses": 0}), 0.0)
        self.assertAlmostEqual(calc_hero_win_rate({}), 0.0)

    def test_sort_hero_deltas_by_time_played(self):
        heroes = [
            {"hero_en": "ana", "time_played": 600, "wins": 4, "losses": 1},
            {"hero_en": "genji", "time_played": 2400, "wins": 2, "losses": 6},
            {"hero_en": "reinhardt", "time_played": 1200, "wins": 3, "losses": 3},
        ]
        result = sort_hero_deltas(heroes, sort_by="time_played")
        self.assertEqual([h["hero_en"] for h in result], ["genji", "reinhardt", "ana"])
        # 确认不会原地修改输入列表
        self.assertEqual([h["hero_en"] for h in heroes], ["ana", "genji", "reinhardt"])

    def test_sort_hero_deltas_by_win_rate_and_tie_breakers(self):
        heroes = [
            {"hero_en": "genji", "time_played": 2400, "wins": 2, "losses": 6},      # 25%
            {"hero_en": "ana", "time_played": 600, "wins": 4, "losses": 1},         # 80%
            {"hero_en": "kiriko", "time_played": 900, "wins": 1, "losses": 1},      # 50%, 1W
            {"hero_en": "reinhardt", "time_played": 1200, "wins": 3, "losses": 3},  # 50%, 3W
            {"hero_en": "mercy", "time_played": 1500, "wins": 0, "losses": 0},      # 0% (无胜负场)
            {"hero_en": "tracer", "time_played": 300, "wins": 0, "losses": 0},      # 0% (无胜负场，时长更短)
        ]
        result = sort_hero_deltas(heroes, sort_by="win_rate")
        self.assertEqual(
            [h["hero_en"] for h in result],
            ["ana", "reinhardt", "kiriko", "genji", "mercy", "tracer"],
        )

    def test_sort_hero_deltas_invalid_sort_by(self):
        with self.assertRaises(ValueError):
            sort_hero_deltas([], sort_by="invalid_field")

    def test_report_api_sort_by_win_rate(self):
        """端到端测试 /api/report/{days}?sort_by=win_rate 与默认排序"""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "sort_test.db")
            cfg_path = os.path.join(tmpdir, "sort_config.json")

            cfg = {
                "TEAM_MEMBERS": ["测试玩家#0001"],
                "HERO_MAPPING": {
                    "genji": "源氏",
                    "reinhardt": "莱因哈特",
                    "ana": "安娜",
                },
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)

            now = datetime.now(timezone.utc)
            snap_old = {
                "summary": {"username": "测试玩家", "avatar": ""},
                "stats": {
                    "general": {
                        "time_played": 1000,
                        "games_won": 5,
                        "games_lost": 5,
                        "total": {"eliminations": 10, "assists": 5, "deaths": 5, "damage": 1000, "healing": 1000},
                    },
                    "heroes": {
                        "genji": {"time_played": 500, "games_won": 2, "games_lost": 2, "total": {}},
                        "reinhardt": {"time_played": 300, "games_won": 2, "games_lost": 2, "total": {}},
                        "ana": {"time_played": 200, "games_won": 1, "games_lost": 1, "total": {}},
                    },
                },
            }
            # 增量: genji(时长2400, 1W-3L -> 25%), reinhardt(时长1200, 2W-2L -> 50%), ana(时长600, 4W-1L -> 80%)
            snap_new = {
                "summary": {"username": "测试玩家", "avatar": ""},
                "stats": {
                    "general": {
                        "time_played": 5200,
                        "games_won": 12,
                        "games_lost": 11,
                        "total": {"eliminations": 100, "assists": 50, "deaths": 30, "damage": 50000, "healing": 20000},
                    },
                    "heroes": {
                        "genji": {"time_played": 2900, "games_won": 3, "games_lost": 5, "total": {}},
                        "reinhardt": {"time_played": 1500, "games_won": 4, "games_lost": 4, "total": {}},
                        "ana": {"time_played": 800, "games_won": 5, "games_lost": 2, "total": {}},
                    },
                },
            }

            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "CREATE TABLE snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, battle_tag TEXT, timestamp DATETIME, raw_data TEXT)"
                )
                conn.execute(
                    "INSERT INTO snapshots (battle_tag, timestamp, raw_data) VALUES (?, ?, ?)",
                    ("测试玩家#0001", (now - timedelta(days=8)).isoformat(), json.dumps(snap_old)),
                )
                conn.execute(
                    "INSERT INTO snapshots (battle_tag, timestamp, raw_data) VALUES (?, ?, ?)",
                    ("测试玩家#0001", now.isoformat(), json.dumps(snap_new)),
                )
                conn.commit()

            with patch.object(main, "DB_PATH", db_path), patch.object(main, "CONFIG_PATH", cfg_path):
                # 直接 Python 调用默认参数（兼容 export.py）
                direct_report = get_team_report(days=7)
                self.assertEqual(direct_report["sort_by"], "time_played")
                direct_heroes = direct_report["players"][0]["heroes"]
                self.assertEqual([h["hero_en"] for h in direct_heroes], ["genji", "reinhardt", "ana"])

                client = TestClient(app)

                # 按胜率排序 API
                res_wr = client.get("/api/report/7?sort_by=win_rate")
                self.assertEqual(res_wr.status_code, 200)
                data_wr = res_wr.json()
                self.assertEqual(data_wr["sort_by"], "win_rate")
                heroes_wr = data_wr["players"][0]["heroes"]
                self.assertEqual([h["hero_en"] for h in heroes_wr], ["ana", "reinhardt", "genji"])
                self.assertAlmostEqual(heroes_wr[0]["win_rate"], 0.8)
                self.assertAlmostEqual(heroes_wr[1]["win_rate"], 0.5)
                self.assertAlmostEqual(heroes_wr[2]["win_rate"], 0.25)

                # 按游玩时长排序 API
                res_tp = client.get("/api/report/7?sort_by=time_played")
                self.assertEqual(res_tp.status_code, 200)
                heroes_tp = res_tp.json()["players"][0]["heroes"]
                self.assertEqual([h["hero_en"] for h in heroes_tp], ["genji", "reinhardt", "ana"])

                # 非法排序参数返回 422
                res_bad = client.get("/api/report/7?sort_by=unknown")
                self.assertEqual(res_bad.status_code, 422)

if __name__ == "__main__":
    unittest.main()
