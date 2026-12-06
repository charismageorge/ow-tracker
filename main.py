import sqlite3
import json
import os
from datetime import datetime, timedelta, timezone as dt_timezone
from contextlib import asynccontextmanager
from typing import Annotated, Literal
import subprocess


import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles  # 👈 新增引入


# 核心配置
APP_VERSION = "V2.9"  # 👈 统一版本号管理
DB_PATH = os.getenv("OW_DB_PATH", "ow_data.db")
CONFIG_PATH = os.getenv("OW_CONFIG_PATH", "config.json")
STATIC_DATA_DIR = os.getenv("OW_STATIC_DATA_DIR", "docs/data")
LOCAL_TZ = "America/Los_Angeles" # 强行锁定加州时间


# --- 英雄职业字典（用于一拆三） ---
ROLE_MAP = {
    "tank": ["dva", "doomfist", "junker-queen", "mauga", "orisa", "ramattra", "reinhardt", "roadhog", "sigma", "winston", "wrecking-ball", "zarya"],
    "damage": ["ashe", "bastion", "cassidy", "echo", "genji", "hanzo", "junkrat", "mei", "pharah", "reaper", "sojourn", "soldier-76", "sombra", "symmetra", "torbjorn", "tracer", "venture", "widowmaker"],
    "support": ["ana", "baptiste", "brigitte", "illari", "kiriko", "lifeweaver", "lucio", "mercy", "moira", "zenyatta"]
}


def get_role(hero_en):
    for role, heroes in ROLE_MAP.items():
        if hero_en in heroes: return role
    return "damage" # 默认防错


# 动态读取配置文件
def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"TEAM_MEMBERS": []}


scheduler = BackgroundScheduler(timezone=LOCAL_TZ)


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                battle_tag TEXT,
                timestamp DATETIME,
                raw_data TEXT
            )
        ''')
        conn.commit()


# --- 核心抓取逻辑 (带智能去重) ---
def fetch_and_save_all_sync():
    config = load_config()
    team_members = config.get("TEAM_MEMBERS", [])
    
    print(f"[{datetime.now()}] 🚀 开始执行全队数据抓取任务...")
    if not team_members:
        print("⚠️ 未在 config.json 中找到队伍名单。")
        return


    with httpx.Client(timeout=30.0) as client:
        for tag in team_members:
            try:
                formatted_tag = tag.replace("#", "-")
                sum_res = client.get(f"https://overfast-api.tekrop.fr/players/{formatted_tag}/summary")
                stat_res = client.get(f"https://overfast-api.tekrop.fr/players/{formatted_tag}/stats/summary")


                if sum_res.status_code == 200 and stat_res.status_code == 200:
                    summary_data = sum_res.json()
                    stats_data = stat_res.json()
                    
                    new_time = stats_data.get("general", {}).get("time_played", 0)


                    with sqlite3.connect(DB_PATH) as conn:
                        row = conn.execute("SELECT raw_data FROM snapshots WHERE battle_tag=? ORDER BY timestamp DESC LIMIT 1", (tag,)).fetchone()
                        
                        if row:
                            last_data = json.loads(row[0])
                            last_time = last_data.get("stats", {}).get("general", {}).get("time_played", 0)
                            if new_time == last_time:
                                print(f"⏩ {tag} 数据无变动，跳过入库。")
                                continue


                        payload = {"summary": summary_data, "stats": stats_data}
                        conn.execute(
                            "INSERT INTO snapshots (battle_tag, timestamp, raw_data) VALUES (?, ?, ?)",
                            (tag, datetime.now(dt_timezone.utc).isoformat(), json.dumps(payload))
                        )
                        conn.commit()
                    print(f"✅ {tag} 发现新数据！快照已保存。")
                else:
                    print(f"⚠️ {tag} 抓取失败，状态码: Summary {sum_res.status_code}")
            except Exception as e:
                print(f"❌ {tag} 抓取异常: {e}")


# --- V2.9 个人 PR 检测、历史归档与获奖统计 ---
def compute_player_metrics(overall: dict) -> dict:
    time_played = max(1, overall.get("time_played", 0))
    wins = overall.get("wins", 0)
    losses = overall.get("losses", 0)
    total_games = wins + losses
    win_rate = round((wins / total_games) * 100, 1) if total_games > 0 else 0.0
    kda = round((overall.get("elims", 0) + overall.get("assists", 0)) / max(1, overall.get("deaths", 0)), 2)
    dmg_10 = round((overall.get("damage", 0) / time_played) * 600, 0)
    heal_10 = round((overall.get("healing", 0) / time_played) * 600, 0)
    elims_10 = round((overall.get("elims", 0) / time_played) * 600, 1)
    return {
        "win_rate": win_rate,
        "kda": kda,
        "dmg_10": dmg_10,
        "heal_10": heal_10,
        "elims_10": elims_10,
    }


PR_METRIC_LABELS = {
    "win_rate": "胜率新高",
    "kda": "KDA 新高",
    "dmg_10": "场均伤害新高",
    "heal_10": "场均治疗新高",
    "elims_10": "场均消灭新高",
}


def detect_player_prs(
    team_data: list[dict],
    history_dir: str = "docs/data/history",
    current_date: str | None = None,
    min_time: int = 600,
) -> dict[str, list[dict]]:
    """对比历史归档，检测每位玩家本周刷新的个人最佳纪录（PR）。"""
    best_by_player: dict[str, dict[str, float]] = {}

    if os.path.isdir(history_dir):
        for fname in sorted(os.listdir(history_dir)):
            if not fname.endswith(".json"):
                continue
            date_key = fname[:-5]
            if current_date and date_key == current_date:
                continue
            fpath = os.path.join(history_dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    hist = json.load(f)
            except Exception:
                continue
            for p in hist.get("players", []):
                if not p.get("has_delta") or not p.get("overall"):
                    continue
                if p["overall"].get("time_played", 0) < min_time:
                    continue
                tag = p.get("battle_tag")
                if not tag:
                    continue
                m = compute_player_metrics(p["overall"])
                prev = best_by_player.setdefault(tag, {})
                for k, v in m.items():
                    if k not in prev or v > prev[k]:
                        prev[k] = v

    prs_by_player: dict[str, list[dict]] = {}
    for p in team_data:
        tag = p.get("battle_tag")
        if not tag:
            continue
        if not p.get("has_delta") or not p.get("overall") or p["overall"].get("time_played", 0) < min_time:
            prs_by_player[tag] = []
            continue
        prev_best = best_by_player.get(tag)
        if not prev_best:
            prs_by_player[tag] = []
            continue
        curr_metrics = compute_player_metrics(p["overall"])
        player_prs = []
        for k, label in PR_METRIC_LABELS.items():
            curr_val = curr_metrics[k]
            prev_val = prev_best.get(k, 0)
            if curr_val > prev_val and curr_val > 0:
                player_prs.append({
                    "metric": k,
                    "label": label,
                    "value": curr_val,
                    "previous_best": prev_val,
                })
        prs_by_player[tag] = player_prs

    return prs_by_player


def compute_award_history(history_dir: str = "docs/data/history") -> dict[str, dict]:
    """统计历史所有归档周报中每位玩家的获奖总次数及各奖项次数。"""
    counts: dict[str, dict] = {}
    if not os.path.isdir(history_dir):
        return counts

    for fname in sorted(os.listdir(history_dir)):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(history_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                report = json.load(f)
        except Exception:
            continue

        for award_name, val in report.get("awards", {}).items():
            winner = val.get("winner") if isinstance(val, dict) else val
            if not winner or winner.startswith("无"):
                continue
            entry = counts.setdefault(winner, {"total": 0, "awards": {}})
            entry["total"] += 1
            entry["awards"][award_name] = entry["awards"].get(award_name, 0) + 1

    return dict(sorted(counts.items(), key=lambda x: x[1]["total"], reverse=True))


def save_static_report(
    report_data: dict,
    data_dir: str = STATIC_DATA_DIR,
    report_date: str | None = None,
) -> dict:
    """导出 latest.json、按日期归档至 history/ 并更新 index.json 索引与历史获奖统计。"""
    report_date = report_date or datetime.now().strftime("%Y-%m-%d")
    history_dir = os.path.join(data_dir, "history")
    os.makedirs(history_dir, exist_ok=True)

    report_data["version"] = APP_VERSION
    report_data["generated_at"] = report_date

    # 结合历史归档计算个人 PR 突破
    prs_map = detect_player_prs(report_data.get("players", []), history_dir=history_dir, current_date=report_date)
    for p in report_data.get("players", []):
        p["prs"] = prs_map.get(p.get("battle_tag", ""), [])

    # 写入当日历史归档
    history_file = os.path.join(history_dir, f"{report_date}.json")
    with open(history_file, "w", encoding="utf-8") as f:
        json.dump(report_data, f, ensure_ascii=False, indent=2)

    # 重建历史索引与历史获奖榜
    reports_index = []
    for fname in sorted(os.listdir(history_dir), reverse=True):
        if not fname.endswith(".json"):
            continue
        d_str = fname[:-5]
        reports_index.append({
            "date": d_str,
            "file": f"history/{fname}",
        })

    award_history = compute_award_history(history_dir=history_dir)
    index_payload = {
        "latest": report_date,
        "version": APP_VERSION,
        "reports": reports_index,
        "award_history": award_history,
    }
    with open(os.path.join(data_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index_payload, f, ensure_ascii=False, indent=2)

    report_data["award_history"] = award_history
    with open(os.path.join(data_dir, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(report_data, f, ensure_ascii=False, indent=2)

    return index_payload


# --- 静态页面导出与 Git 自动推送引擎 ---
def export_and_push_static():
    print(f"[{datetime.now()}] 📦 开始打包生成静态周报...")
    report_data = get_team_report(days=7)
    save_static_report(report_data, data_dir=STATIC_DATA_DIR)
        
    print(f"[{datetime.now()}] 🚀 开始推送到 GitHub Pages...")
    
    config = load_config()
    gh_token = config.get("GITHUB_TOKEN")
    gh_repo = config.get("GITHUB_REPO")
    
    if not gh_token or not gh_repo:
        print("❌ 缺少 GITHUB_TOKEN 或 GITHUB_REPO 配置，取消自动推送。")
        return

    try:
        # 1. 解决 Docker 挂载目录的所有权安全拦截
        subprocess.run(["git", "config", "--global", "--add", "safe.directory", "/app"], check=True)
        
        # 2. 配置机器人的 Git 提交身份
        subprocess.run(["git", "config", "--global", "user.email", "bot@owtracker.com"], check=True)
        subprocess.run(["git", "config", "--global", "user.name", "OW Tracker Bot"], check=True)
        
        # 3. 绑定带 Token 的鉴权地址 (静默免密推送)
        remote_url = f"https://{gh_token}@github.com/{gh_repo}.git"
        subprocess.run(["git", "remote", "set-url", "origin", remote_url], check=True)
        
        # 4. 暂存 docs 文件夹
        subprocess.run(["git", "add", "docs/"], check=True)
        
        # 5. 检查变动，无变动直接跳过
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
        if not status.stdout.strip():
            print("⏩ 本周数据无变化，跳过 GitHub 推送。")
            return
            
        # 6. 提交并推送至主分支
        subprocess.run(["git", "commit", "-m", f"docs: auto generate daily report {datetime.now().strftime('%Y-%m-%d')} ({APP_VERSION})"], check=True)
        subprocess.run(["git", "push", "origin", "main"], check=True)
        print("✅ 静态网页数据已成功更新至 GitHub！")
        
    except subprocess.CalledProcessError as e:
        print(f"❌ Git 命令执行失败 (退出码 {e.returncode}): {e}")
    except Exception as e:
        print(f"❌ 未知错误: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # 确保文件夹存在，防止挂载报错
    os.makedirs("docs/data", exist_ok=True)
    
    scheduler.add_job(fetch_and_save_all_sync, 'cron', hour=4, minute=0)
    scheduler.add_job(export_and_push_static, 'cron', hour=4, minute=5)
    scheduler.start()
    yield
    scheduler.shutdown()


app = FastAPI(title=f"OW Tracker {APP_VERSION}", lifespan=lifespan)


# 👈 核心修正：挂载数据目录供前端拉取
app.mount("/data", StaticFiles(directory="docs/data"), name="data")

@app.get("/")
def root():
    return FileResponse("docs/index.html")


@app.post("/api/snapshot/team/all")
def manual_snapshot():
    fetch_and_save_all_sync()
    return {"status": "success", "message": "已尝试抓取，无变动数据将被自动过滤"}


# --- Delta 分析引擎 ---
def calc_delta(b, a):
    time_b = b.get("time_played", 0); time_a = a.get("time_played", 0) if a else 0
    d_time = time_b - time_a
    if d_time <= 0: return None


    wins_b = b.get("games_won", 0); wins_a = a.get("games_won", 0) if a else 0
    loss_b = b.get("games_lost", 0); loss_a = a.get("games_lost", 0) if a else 0
    tot_b = b.get("total", {}); tot_a = a.get("total", {}) if a else {}
    
    def d(key): return max(0, tot_b.get(key, 0) - tot_a.get(key, 0))


    return {
        "time_played": d_time,
        "wins": max(0, wins_b - wins_a),
        "losses": max(0, loss_b - loss_a),
        "elims": d("eliminations"),
        "assists": d("assists"),
        "deaths": d("deaths"),
        "damage": d("damage"),
        "healing": d("healing")
    }


# --- 英雄胜率与排序 ---
def calc_hero_win_rate(hero_stat: dict) -> float:
    wins = hero_stat.get("wins", 0)
    losses = hero_stat.get("losses", 0)
    total_games = wins + losses
    if total_games <= 0:
        return 0.0
    return wins / total_games


def sort_hero_deltas(hero_deltas: list[dict], sort_by: str = "time_played") -> list[dict]:
    if sort_by == "time_played":
        return sorted(hero_deltas, key=lambda x: x.get("time_played", 0), reverse=True)
    if sort_by == "win_rate":
        return sorted(
            hero_deltas,
            key=lambda x: (
                calc_hero_win_rate(x),
                x.get("wins", 0),
                x.get("time_played", 0),
            ),
            reverse=True,
        )
    raise ValueError(f"Unsupported sort_by: {sort_by}")


# --- V2.9 评选引擎：返回第一名、第二名、差距与“惊天优势”判定 ---
def compute_award_v2(player_deltas: dict, metric_fn, reverse: bool = False, min_time: int = 600) -> dict:
    candidates = {
        t: metric_fn(t, d)
        for t, d in player_deltas.items()
        if d.get("time_played", 0) >= min_time
    }
    if not candidates:
        return {
            "winner": "无（未满足出场时长）",
            "winner_value": 0,
            "runner_up": None,
            "runner_up_value": None,
            "diff": 0,
            "is_crushing": False,
        }

    sorted_candidates = sorted(candidates.items(), key=lambda x: x[1], reverse=reverse)
    winner_tag, winner_val = sorted_candidates[0]

    if len(sorted_candidates) == 1:
        return {
            "winner": winner_tag,
            "winner_value": round(winner_val, 2),
            "runner_up": None,
            "runner_up_value": None,
            "diff": 0,
            "is_crushing": False,
        }

    runner_tag, runner_val = sorted_candidates[1]
    diff = abs(winner_val - runner_val)

    is_crushing = False
    if runner_val > 0 and (diff / runner_val) > 0.3:
        is_crushing = True
    elif runner_val == 0 and winner_val > 0:
        is_crushing = True

    return {
        "winner": winner_tag,
        "winner_value": round(winner_val, 2),
        "runner_up": runner_tag,
        "runner_up_value": round(runner_val, 2),
        "diff": round(diff, 2),
        "is_crushing": is_crushing,
    }


@app.get("/api/report/{days}")
def get_team_report(
    days: int = 7,
    sort_by: Annotated[
        Literal["time_played", "win_rate"],
        Query(description="英雄列表排序方式：time_played（按游玩时长）或 win_rate（按胜率）"),
    ] = "time_played",
):
    target_time = (datetime.now(dt_timezone.utc) - timedelta(days=days)).isoformat()
    team_data = []
    player_deltas = {}
    
    config = load_config()
    team_members = config.get("TEAM_MEMBERS", [])


    with sqlite3.connect(DB_PATH) as conn:
        for tag in team_members:
            row_b = conn.execute("SELECT id, raw_data, timestamp FROM snapshots WHERE battle_tag=? ORDER BY timestamp DESC LIMIT 1", (tag,)).fetchone()
            row_a = conn.execute("SELECT id, raw_data, timestamp FROM snapshots WHERE battle_tag=? AND timestamp <= ? ORDER BY timestamp DESC LIMIT 1", (tag, target_time)).fetchone()
            
            if not row_a:
                row_a = conn.execute("SELECT id, raw_data, timestamp FROM snapshots WHERE battle_tag=? ORDER BY timestamp ASC LIMIT 1", (tag,)).fetchone()


            if not row_b: continue
            
            data_b = json.loads(row_b[1])
            summary = data_b.get("summary", {})
            
            if not row_a or row_a[0] == row_b[0]:
                team_data.append({"battle_tag": tag, "summary": summary, "has_delta": False})
                continue
                
            data_a = json.loads(row_a[1])
            stats_b = data_b.get("stats", {})
            stats_a = data_a.get("stats", {})


            gen_b = stats_b.get("general", {}); gen_a = stats_a.get("general", {})
            overall_delta = calc_delta(gen_b, gen_a)


            if not overall_delta:
                team_data.append({"battle_tag": tag, "summary": summary, "has_delta": False})
                continue


            heroes_b = stats_b.get("heroes", {}); heroes_a = stats_a.get("heroes", {})
            hero_deltas = []


            role_stats = {
                "tank": {"time_played":0, "elims":0, "deaths":0, "damage":0, "healing":0, "assists":0},
                "damage": {"time_played":0, "elims":0, "deaths":0, "damage":0, "healing":0, "assists":0},
                "support": {"time_played":0, "elims":0, "deaths":0, "damage":0, "healing":0, "assists":0}
            }
            
            hero_mapping = config.get("HERO_MAPPING", {})
            
            for h_name, h_data_b in heroes_b.items():
                h_data_a = heroes_a.get(h_name)
                hd = calc_delta(h_data_b, h_data_a)
                if hd:
                    role = get_role(h_name)
                    
                    for k in role_stats[role].keys():
                        role_stats[role][k] += hd.get(k, 0)


                    cn_name = hero_mapping.get(h_name, h_name.capitalize())
                    hd["hero"] = cn_name
                    hd["hero_en"] = h_name 
                    hd["role"] = role      
                    hd["win_rate"] = round(calc_hero_win_rate(hd), 4)
                    hero_deltas.append(hd)
                    
            hero_deltas = sort_hero_deltas(hero_deltas, sort_by=sort_by)
            
            player_deltas[tag] = overall_delta
            
            vods = config.get("VODS", {}).get(tag, [])


            team_data.append({
                "battle_tag": tag,
                "summary": summary,
                "has_delta": True,
                "overall": overall_delta,
                "role_stats": role_stats,
                "heroes": hero_deltas,
                "vods": vods 
            })


    # V2.9 颁发大王（含第一名、第二名、差距与“惊天优势”判定）
    awards = {}
    if player_deltas:
        heroes_by_tag = {p["battle_tag"]: p.get("heroes", []) for p in team_data if p.get("has_delta")}

        def get_hero_pool_size(tag: str) -> int:
            return sum(1 for h in heroes_by_tag.get(tag, []) if h.get("time_played", 0) >= 1200)

        def get_one_trick_ratio(tag: str) -> float:
            heroes = heroes_by_tag.get(tag, [])
            total_t = sum(h.get("time_played", 0) for h in heroes)
            if total_t <= 0:
                return 0.0
            return max(h.get("time_played", 0) for h in heroes) / total_t

        awards["狗运小子（最佳胜率）"] = compute_award_v2(
            player_deltas, lambda t, d: d["wins"] / max(1, d["wins"] + d["losses"]), reverse=True
        )
        awards["确实是会保活大王"] = compute_award_v2(
            player_deltas, lambda t, d: (d["deaths"] / max(1, d["time_played"])) * 600, reverse=False
        )
        awards["最爱回家大王"] = compute_award_v2(
            player_deltas, lambda t, d: (d["deaths"] / max(1, d["time_played"])) * 600, reverse=True
        )
        awards["本周小天使"] = compute_award_v2(
            player_deltas, lambda t, d: (d["healing"] / max(1, d["time_played"])) * 600, reverse=True
        )
        awards["伤害确实是打满了大王"] = compute_award_v2(
            player_deltas, lambda t, d: (d["damage"] / max(1, d["time_played"])) * 600, reverse=True
        )
        awards["真正的团队核心奉献之神"] = compute_award_v2(
            player_deltas, lambda t, d: ((d["elims"] + d["assists"]) / max(1, d["time_played"])) * 600, reverse=True
        )
        awards["传奇刮痧大王"] = compute_award_v2(
            player_deltas, lambda t, d: d["damage"] / max(1, d["elims"]), reverse=True
        )
        awards["人头狗"] = compute_award_v2(
            player_deltas, lambda t, d: d["damage"] / max(1, d["elims"]), reverse=False
        )
        awards["真·杀意很大"] = compute_award_v2(
            player_deltas, lambda t, d: (d["elims"] / max(1, d["time_played"])) * 600, reverse=True
        )
        awards["可能真的要等ELO了"] = compute_award_v2(
            player_deltas, lambda t, d: d["losses"], reverse=True
        )
        awards["应该就没在上班"] = compute_award_v2(
            player_deltas, lambda t, d: d["time_played"], reverse=True, min_time=0
        )
        # V2.9 新增奖项
        awards["英雄池深似大海奖"] = compute_award_v2(
            player_deltas, lambda t, d: get_hero_pool_size(t), reverse=True
        )
        awards["绝活哥（最专一）"] = compute_award_v2(
            player_deltas, lambda t, d: get_one_trick_ratio(t), reverse=True
        )

    history_dir = os.path.join(STATIC_DATA_DIR, "history")
    prs_map = detect_player_prs(team_data, history_dir=history_dir)
    for p in team_data:
        p["prs"] = prs_map.get(p.get("battle_tag", ""), [])

    return {
        "version": APP_VERSION,
        "period": days,
        "sort_by": sort_by,
        "players": team_data,
        "awards": awards,
    }


@app.get("/api/history")
def get_report_history():
    index_path = os.path.join(STATIC_DATA_DIR, "index.json")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"latest": None, "version": APP_VERSION, "reports": [], "award_history": {}}


# --- 趋势 API ---
@app.get("/api/trend/{battle_tag}")
def get_player_trend(battle_tag: str, days: int = 14):
    target_time = (datetime.now(dt_timezone.utc) - timedelta(days=days)).isoformat()
    trends = []
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT timestamp, raw_data FROM snapshots WHERE battle_tag=? AND timestamp >= ? ORDER BY timestamp ASC", (battle_tag, target_time)).fetchall()
        
    for i in range(1, len(rows)):
        prev_time, prev_raw = rows[i-1]
        curr_time, curr_raw = rows[i]
        
        prev_data = json.loads(prev_raw).get("stats", {}).get("general", {})
        curr_data = json.loads(curr_raw).get("stats", {}).get("general", {})
        
        delta = calc_delta(curr_data, prev_data)
        if delta and delta["time_played"] > 60:
            date_str = curr_time[5:10] + " " + curr_time[11:16]
            
            elims = delta["elims"]
            assists = delta["assists"]
            deaths = max(1, delta["deaths"])
            time_played = delta["time_played"]
            
            kda = (elims + assists) / deaths
            deaths_10 = (delta["deaths"] / time_played) * 600
            dmg_10 = (delta["damage"] / time_played) * 600
            heal_10 = (delta["healing"] / time_played) * 600
            
            trends.append({
                "date": date_str,
                "kda": round(kda, 2),
                "deaths_10": round(deaths_10, 1),
                "dmg_10": round(dmg_10, 0),
                "heal_10": round(heal_10, 0)
            })
    return trends
