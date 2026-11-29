# Steam 在线人数 · 采集

每小时由 GitHub Actions 抓一次 Steam 热门游戏的当前在线人数，
**数据直接写进 Supabase**（不落仓库）。仓库只存代码。

## 数据源

```
# 当前最热门的 100 个 appid（含周排名、当日峰值）
https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/

# 单个游戏当前在线人数（逐个取）
https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid=<appid>
```

游戏名单跟着热门榜走，不写死；游戏名用商店接口补解析，结果缓存在 `steam_games` 表。

## 目录

```
scripts/01_抓取_在线人数.py     抓取 + 写 Supabase + 清理
.github/workflows/hourly.yml   每小时的定时任务
```

## 数据存在哪

| 表 | 内容 | 保留 |
| --- | --- | --- |
| `steam_players` | 每个游戏每小时的在线人数 | 15 天 |
| `steam_games` | appid → 游戏名（维度表） | 长期 |

`steam_players` 字段：

| 列 | 含义 |
| --- | --- |
| `captured_at` | 抓取时刻（整点，timestamptz） |
| `appid` | Steam AppID |
| `name` | 游戏名（可能为空，后续补） |
| `rank` | 当前热门榜名次 |
| `player_count` | **当前在线人数** |
| `peak_in_game` | 当日峰值 |

主键 `(captured_at, appid)`。

## 密钥

仓库 Settings → Secrets：`SUPABASE_URL`、`SUPABASE_SERVICE_KEY`。

## 本地运行

```bash
python scripts/01_抓取_在线人数.py
python scripts/01_抓取_在线人数.py --limit 20      # 只取前 20 名
python scripts/01_抓取_在线人数.py --dry-run
```

零依赖，只用标准库。

本机由 `61129 数据集中心` 从 Supabase 接续入库。
