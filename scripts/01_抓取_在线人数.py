#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 Steam 游戏当前在线人数，直接写入 Supabase。

两个接口配合：
  1) GetMostPlayedGames 一次返回当前最热门的 100 个 appid（含周排名、当日峰值）
  2) GetNumberOfCurrentPlayers 逐个取当前在线人数（用户指定的接口）

游戏名单不写死，跟着热门榜走；游戏名一次解析后存进 steam_games 维度表，
之后每轮只补新出现的 appid（通常 0~3 个）。

环境变量：SUPABASE_URL / SUPABASE_SERVICE_KEY
用法：
    python scripts/01_抓取_在线人数.py
    python scripts/01_抓取_在线人数.py --dry-run
    python scripts/01_抓取_在线人数.py --limit 20     # 只取前 20 名（调试用）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

CHARTS = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/"
COUNT = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid={}"
DETAILS = "https://store.steampowered.com/api/appdetails?appids={}&filters=basic"

TABLE = "steam_players"
GAMES = "steam_games"
RETENTION_DAYS = 15
MAX_NAME_LOOKUPS = 10          # 每轮最多补解析这么多个游戏名
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"

SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")


def get_json(url: str, retries: int = 3, timeout: int = 20) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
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


def resolve_name(appid: int) -> str:
    try:
        d = get_json(DETAILS.format(appid))
        info = (d or {}).get(str(appid)) or {}
        return ((info.get("data") or {}).get("name") or "").strip()
    except Exception:  # noqa: BLE001
        return ""



def canon_hash(rows) -> str:
    """与接续端一致的规范化哈希：时间字段不参与（数据库会改写其文本形式）。"""
    import hashlib
    parts = []
    for r in rows:
        d = {k: v for k, v in dict(r).items() if k not in ("captured_at", "t")}
        parts.append(json.dumps(d, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")))
    parts.sort()
    return hashlib.sha256(("[" + ",".join(parts) + "]").encode("utf-8")).hexdigest()


def save_checksum(source: str, batch: str, rows: list) -> None:
    """把这一批的校验和记到云端，供本机接续时核对是否被篡改。

    批次键统一截到秒（去掉 Z / +00:00），否则数据库返回的时区写法对不上，
    本机查不到校验和就会静默跳过比对。
    """
    batch = str(batch)[:19]
    try:
        sb("ingest_checksums?on_conflict=source,batch", "POST",
           [{"source": source, "batch": batch, "rows": len(rows),
             "sha256": canon_hash(rows)}],
           {"Prefer": "resolution=merge-duplicates,return=minimal"})
        print(f"  校验和已记：{source}/{batch}（{len(rows)} 行）")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 记校验和失败：{exc}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=100, help="只取前 N 名")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    captured_at = now.strftime("%Y-%m-%dT%H:00:00Z")

    charts = get_json(CHARTS)
    ranks = (charts.get("response") or {}).get("ranks") or []
    if not ranks:
        raise SystemExit("热门榜为空")
    ranks = ranks[: args.limit]
    print(f"热门榜 {len(ranks)} 个游戏 @ {captured_at}")

    known: dict[int, str] = {}
    if SB_URL and SB_KEY:
        try:
            _, games = sb(f"{GAMES}?select=appid,name")
            known = {int(g["appid"]): g.get("name") or "" for g in (games or [])}
        except Exception as exc:  # noqa: BLE001
            print(f"  ! 读游戏名缓存失败：{exc}", file=sys.stderr)

    rows: list[dict] = []
    missing = 0
    for r in ranks:
        appid = int(r.get("appid") or 0)
        if not appid:
            continue
        try:
            d = get_json(COUNT.format(appid))
            count = int((d.get("response") or {}).get("player_count") or 0)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! appid {appid} 取在线数失败：{exc}", file=sys.stderr)
            continue
        name = known.get(appid, "")
        if not name:
            missing += 1
        rows.append({
            "captured_at": captured_at,
            "appid": appid,
            "name": name,
            "rank": int(r.get("rank") or 0),
            "player_count": count,
            "peak_in_game": int(r.get("peak_in_game") or 0),
        })
        time.sleep(0.05)

    print(f"取到 {len(rows)} 个游戏的在线人数，其中 {missing} 个缺名字")
    for row in sorted(rows, key=lambda x: -x["player_count"])[:5]:
        print(f"  {row['name'] or row['appid']}: {row['player_count']:,}")

    if args.dry_run:
        print("dry-run，不写库")
        return 0
    if not SB_URL or not SB_KEY:
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    # 补解析缺名的游戏（限量，避免给商店接口压力）
    new_games = []
    for row in rows:
        if row["name"] or len(new_games) >= MAX_NAME_LOOKUPS:
            continue
        name = resolve_name(row["appid"])
        if name:
            row["name"] = name
            new_games.append({"appid": row["appid"], "name": name,
                              "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
            time.sleep(0.3)
    if new_games:
        st, _ = sb(f"{GAMES}?on_conflict=appid", "POST", new_games,
                   {"Prefer": "resolution=merge-duplicates,return=minimal"})
        print(f"补了 {len(new_games)} 个游戏名：HTTP {st}")

    st, _ = sb(f"{TABLE}?on_conflict=captured_at,appid", "POST", rows,
               {"Prefer": "resolution=merge-duplicates,return=minimal"})
    print(f"写入 {TABLE}: HTTP {st}（{len(rows)} 行）")
    save_checksum("steam", captured_at, rows)

    cutoff = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st2, _ = sb(f"{TABLE}?captured_at=lt.{cutoff}", "DELETE", None,
                {"Prefer": "return=minimal"})
    print(f"清理 {cutoff} 之前：HTTP {st2}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
