#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Steam 游戏档案：每小时更新一次游戏档案。

口径：
  * GetMostPlayedGames 是日 rollup，rollup_date 是权威日期；
  * GetNumberOfCurrentPlayers 是抓取时刻的当前在线；
  * 每小时跑一次：先看 rollup_date 是否变化，再更新 100 个当前在线。

档案一行一个 appid：
  first_seen_date / last_seen_date / days_on_chart
  best_rank / max_peak_in_game / max_player_count
  last_rank / last_peak_in_game / last_rollup_date
  last_player_count / last_player_at / is_current

不保留小时历史、不保留日榜历史；旧 steam_players 表不再写入。

环境变量：SUPABASE_URL / SUPABASE_SERVICE_KEY
用法：
  python scripts/02_抓取_游戏档案.py
  python scripts/02_抓取_游戏档案.py --dry-run
  python scripts/02_抓取_游戏档案.py --dry-run --skip-players
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

CHARTS = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/"
COUNT = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid={}"
DETAILS = "https://store.steampowered.com/api/appdetails?appids={}&filters=basic"

TABLE = "steam_game_profile"
NAMES = "steam_games"          # 旧名字缓存，只读；新名字写档案
MAX_NAME_LOOKUPS = 10
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"

SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_json(url: str, retries: int = 3, timeout: int = 20) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if 400 <= exc.code < 500 and exc.code != 429:
                break
            time.sleep(1.5 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"请求失败 {url}: {last}")


def sb(path: str, method: str = "GET", payload=None, extra: dict | None = None):
    url = f"{SB_URL}/rest/v1/{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}",
               "Content-Type": "application/json"}
    headers.update(extra or {})
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            return resp.status, (json.loads(body) if body.strip() else None)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Supabase {exc.code}: {detail[:400]}") from exc


def rollup_date(ts) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat()


def read_profiles() -> dict[int, dict]:
    _st, rows = sb(f"{TABLE}?select=*")
    return {int(r["appid"]): r for r in (rows or [])}


def read_name_cache() -> dict[int, str]:
    try:
        _st, rows = sb(f"{NAMES}?select=appid,name")
        return {int(r["appid"]): (r.get("name") or "") for r in (rows or [])}
    except Exception:  # noqa: BLE001
        return {}


def resolve_name(appid: int) -> str:
    try:
        d = get_json(DETAILS.format(appid))
        info = (d or {}).get(str(appid)) or {}
        return ((info.get("data") or {}).get("name") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def build_row(appid: int, old: dict, rollup: str, rank: int, peak: int,
              now: str, name: str) -> dict:
    old_first = str(old.get("first_seen_date") or "")[:10]
    old_last = str(old.get("last_seen_date") or "")[:10]
    old_rollup = str(old.get("last_rollup_date") or "")[:10]
    days = int(old.get("days_on_chart") or 0)
    if old_rollup != rollup and (not old_rollup or rollup > old_rollup):
        days += 1
    best = int(old.get("best_rank") or 0)
    best = min(best, rank) if best else rank
    max_peak = max(int(old.get("max_peak_in_game") or 0), peak)
    return {
        "appid": appid,
        "name": old.get("name") or name or "",
        "first_seen_date": min(old_first, rollup) if old_first else rollup,
        "last_seen_date": max(old_last, rollup) if old_last else rollup,
        "days_on_chart": days,
        "best_rank": best,
        "max_peak_in_game": max_peak,
        "max_player_count": old.get("max_player_count"),
        "last_player_count": old.get("last_player_count"),
        "last_player_at": old.get("last_player_at"),
        "last_rank": rank,
        "last_peak_in_game": peak,
        "last_rollup_date": rollup,
        "is_current": True,
        "updated_at": now,
    }


def upsert(rows: list[dict]) -> None:
    for i in range(0, len(rows), 200):
        sb(f"{TABLE}?on_conflict=appid", "POST", rows[i:i + 200],
           {"Prefer": "resolution=merge-duplicates,return=minimal"})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-players", action="store_true",
                    help="只处理日榜，不逐个取当前在线（调试用）")
    args = ap.parse_args()

    if not args.dry_run and (not SB_URL or not SB_KEY):
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    now = utcnow()
    charts = get_json(CHARTS)
    resp = charts.get("response") or {}
    if not resp.get("rollup_date"):
        raise SystemExit("GetMostPlayedGames 没有 rollup_date")
    rollup = rollup_date(resp["rollup_date"])
    ranks = resp.get("ranks") or []
    if not ranks:
        raise SystemExit("日榜为空")

    print(f"日榜 rollup_date={rollup}，{len(ranks)} 个游戏")

    profiles = {} if args.dry_run else read_profiles()
    names = read_name_cache()
    changed: dict[int, dict] = {}
    chart_ids: set[int] = set()

    for r in ranks:
        appid = int(r.get("appid") or 0)
        if not appid:
            continue
        rank = int(r.get("rank") or 0)
        peak = int(r.get("peak_in_game") or 0)
        old = profiles.get(appid) or {}
        name = names.get(appid, "")
        changed[appid] = build_row(appid, old, rollup, rank, peak, now, name)
        chart_ids.add(appid)

    # 不在新日榜的档案：is_current 置 false
    for appid, old in profiles.items():
        if appid in chart_ids:
            continue
        if old.get("is_current"):
            row = dict(old)
            row["is_current"] = False
            row["updated_at"] = now
            changed[appid] = row

    # 缺名补解析（限量）
    missing = [a for a in chart_ids if not changed[a].get("name")]
    resolved = 0
    for appid in missing[:MAX_NAME_LOOKUPS]:
        name = resolve_name(appid)
        if name:
            changed[appid]["name"] = name
            names[appid] = name
            resolved += 1
        time.sleep(0.3)

    # 当前在线
    ok = fail = 0
    if not args.skip_players:
        for appid in chart_ids:
            try:
                d = get_json(COUNT.format(appid))
                res = d.get("response") or {}
                if int(res.get("result") or 0) != 1:
                    fail += 1
                    print(f"  ! appid {appid} 无统计 result={res.get('result')}")
                    continue
                count = int(res.get("player_count") or 0)
            except Exception as exc:  # noqa: BLE001
                fail += 1
                print(f"  ! appid {appid} 取在线失败：{exc}")
                continue
            row = changed.get(appid)
            if row is None:
                continue
            row["last_player_count"] = count
            row["last_player_at"] = now
            row["max_player_count"] = max(int(row.get("max_player_count") or 0), count)
            ok += 1
            time.sleep(0.05)

    print(f"日榜 {len(chart_ids)} 个；当前在线成功 {ok}，失败 {fail}；补名 {resolved}")

    if args.dry_run:
        print("dry-run，不写库")
        sample = next(iter(changed.values()), {})
        print(json.dumps(sample, ensure_ascii=False)[:500])
        return 0

    upsert(list(changed.values()))
    print(f"写入 {TABLE}：{len(changed)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
