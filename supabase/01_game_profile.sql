-- Steam 游戏档案 · 建表 + pg_cron 每小时触发
--
-- 口径：
--   GetMostPlayedGames 是日 rollup（rollup_date，权威日期）；
--   GetNumberOfCurrentPlayers 是抓取时刻的当前在线。
--   每小时跑一次：先看 rollup_date 是否变化，再更新 100 个当前在线。
--
-- 旧 steam_players 表保留作历史，不再写入；本脚本不删它。
--
-- 前置：Vault 里建 fine-grained PAT（对 fhyu349/steam-players 开 Actions: write）：
--   select vault.create_secret('<TOKEN>', 'steam_players_token',
--          'fine-grained PAT: Actions write on fhyu349/steam-players');
-- 已有同名 secret 时改用 vault.update_secret。

create extension if not exists pg_cron;
create extension if not exists pg_net;

create table if not exists public.steam_game_profile (
  appid              integer primary key,
  name               text,
  first_seen_date    date,
  last_seen_date     date,
  days_on_chart      integer default 0,
  best_rank          integer,
  max_peak_in_game   bigint,
  max_player_count   bigint,
  last_player_count  bigint,
  last_player_at     timestamptz,
  last_rank          integer,
  last_peak_in_game  bigint,
  last_rollup_date   date,
  is_current         boolean default false,
  updated_at         timestamptz default now()
);

create index if not exists steam_game_profile_current_idx
  on public.steam_game_profile (is_current, appid);
create index if not exists steam_game_profile_last_seen_idx
  on public.steam_game_profile (last_seen_date desc);

alter table public.steam_game_profile enable row level security;

drop policy if exists "anon read steam_game_profile" on public.steam_game_profile;
create policy "anon read steam_game_profile" on public.steam_game_profile
  for select to anon using (true);

grant select on public.steam_game_profile to anon;
grant usage on schema public to service_role;
grant select, insert, update, delete on public.steam_game_profile to service_role;

-- ---------------------------------------------------------------- 触发

create or replace function public.steam_profile_dispatch()
returns bigint
language plpgsql
security definer
as $$
declare
  rid bigint;
  token text;
begin
  select decrypted_secret into token
  from vault.decrypted_secrets
  where name = 'steam_players_token';

  if token is null or token = '' then
    raise exception '缺少 vault secret: steam_players_token';
  end if;

  select net.http_post(
    url := 'https://api.github.com/repos/fhyu349/steam-players/actions/workflows/hourly.yml/dispatches',
    body := jsonb_build_object('ref', 'main'),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || token,
      'Accept', 'application/vnd.github+json',
      'Content-Type', 'application/json',
      'User-Agent', 'supabase-pg-cron'
    ),
    timeout_milliseconds := 20000
  ) into rid;

  return rid;
end $$;

do $$
begin
  perform cron.unschedule(jobname)
  from cron.job
  where jobname in ('steam-profile-hourly', 'steam-players-hourly');
exception when others then
  null;
end $$;

-- :20 触发，避开整点；抓取脚本本身幂等
select cron.schedule('steam-profile-hourly', '20 * * * *',
                     $$select public.steam_profile_dispatch();$$);

revoke execute on function public.steam_profile_dispatch() from public, anon, authenticated;
grant execute on function public.steam_profile_dispatch() to service_role;

-- 验证：
-- select public.steam_profile_dispatch();
-- select id, status_code, left(content,300) from net._http_response order by id desc limit 1;
