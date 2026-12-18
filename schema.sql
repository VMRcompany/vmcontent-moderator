-- VMContent backend schema (Supabase / PostgreSQL).
-- One channel per Google account: profiles.id = auth.users.id.
-- Video files live in Backblaze B2 (pending/... until the bot approves, then public/...).

create extension if not exists pgcrypto;

-- ───────────────────────── tables ─────────────────────────

create table if not exists public.profiles (
  id                uuid primary key references auth.users(id) on delete cascade,
  username          text not null unique,
  display_name      text not null,
  verified          boolean not null default false,
  banned            boolean not null default false,
  strikes           int     not null default 0,
  subscribers_count int     not null default 0,
  videos_count      int     not null default 0,
  accepted_rules_at timestamptz not null,
  created_at        timestamptz not null default now(),
  constraint username_format check (username ~ '^[a-z0-9_]{3,24}$'),
  constraint display_name_len check (char_length(btrim(display_name)) between 2 and 32)
);
create index if not exists profiles_display_name_idx on public.profiles (lower(display_name));

create table if not exists public.reserved_usernames (
  username text primary key
);

create table if not exists public.videos (
  id             uuid primary key default gen_random_uuid(),
  author_id      uuid not null references public.profiles(id) on delete cascade,
  mod_source     text not null default 'modrinth',
  mod_id         text not null,
  mod_slug       text,
  mod_title      text not null,
  mod_icon       text,
  description    text not null default '' check (char_length(description) <= 2000),
  storage_key    text not null,
  thumb_key      text,
  size_bytes     bigint,
  duration_sec   int,
  width          int,
  height         int,
  status         text not null default 'pending'
                 check (status in ('pending','approved','rejected','hidden')),
  reject_reason  text,
  likes_count    int not null default 0,
  comments_count int not null default 0,
  reports_count  int not null default 0,
  created_at     timestamptz not null default now(),
  checked_at     timestamptz
);
create index if not exists videos_feed_idx   on public.videos(status, created_at desc);
create index if not exists videos_author_idx on public.videos(author_id, created_at desc);
create index if not exists videos_mod_idx    on public.videos(mod_id, created_at desc);
create index if not exists videos_mod_title_idx on public.videos(lower(mod_title));

create table if not exists public.likes (
  user_id    uuid not null references public.profiles(id) on delete cascade,
  video_id   uuid not null references public.videos(id)   on delete cascade,
  created_at timestamptz not null default now(),
  primary key (user_id, video_id)
);

create table if not exists public.subscriptions (
  subscriber_id uuid not null references public.profiles(id) on delete cascade,
  channel_id    uuid not null references public.profiles(id) on delete cascade,
  created_at    timestamptz not null default now(),
  primary key (subscriber_id, channel_id),
  constraint no_self_subscribe check (subscriber_id <> channel_id)
);
create index if not exists subscriptions_channel_idx on public.subscriptions(channel_id);

create table if not exists public.comments (
  id         uuid primary key default gen_random_uuid(),
  video_id   uuid not null references public.videos(id)   on delete cascade,
  author_id  uuid not null references public.profiles(id) on delete cascade,
  body       text not null check (char_length(body) between 1 and 300),
  created_at timestamptz not null default now()
);
create index if not exists comments_video_idx on public.comments(video_id, created_at desc);

create table if not exists public.reports (
  user_id    uuid not null references public.profiles(id) on delete cascade,
  video_id   uuid not null references public.videos(id)   on delete cascade,
  reason     text not null default '' check (char_length(reason) <= 100),
  created_at timestamptz not null default now(),
  primary key (user_id, video_id)
);

-- Files the bot must delete from B2 (filled when videos/channels are deleted).
create table if not exists public.storage_trash (
  key        text primary key,
  created_at timestamptz not null default now()
);

-- mode: 'any' — root anywhere in a word, 'start' — word starts with it, 'exact' — whole word
create table if not exists public.banned_words (
  word   text primary key,
  mode   text not null default 'any' check (mode in ('any','start','exact')),
  reason text not null default 'Нецензурная лексика'
);

-- Words that contain a banned root but are fine. A token is skipped when it starts with one of these.
create table if not exists public.allowed_words (
  word text primary key
);

-- ───────────────────────── text filter ─────────────────────────

create or replace function public.vm_normalize_token(t text)
returns text language sql immutable as $$
  select regexp_replace(
           regexp_replace(
             translate(lower(coalesce(t, '')),
                       'aeopcyxkmtbhё03@$6',
                       'аеорсухкмтвнеозасб'),
             '[^а-яa-z]', '', 'g'),
         '(.)\1+', '\1', 'g');
$$;

create or replace function public.vm_token_reason(tok text)
returns text language plpgsql stable as $$
declare
  w record;
begin
  if tok is null or char_length(tok) < 2 then
    return null;
  end if;
  if exists (select 1 from public.allowed_words a
              where tok like public.vm_normalize_token(a.word) || '%') then
    return null;
  end if;
  for w in select public.vm_normalize_token(word) as word, mode, reason from public.banned_words loop
    if (w.mode = 'any'   and position(w.word in tok) > 0)
    or (w.mode = 'start' and tok like w.word || '%')
    or (w.mode = 'exact' and tok = w.word) then
      return w.reason;
    end if;
  end loop;
  return null;
end $$;

-- Human-readable rejection reason, or NULL when the text is clean.
create or replace function public.vm_check_text(t text)
returns text language plpgsql stable security definer set search_path = public as $$
declare
  raw     text := lower(coalesce(t, ''));
  parts   text[];
  p       text;
  tok     text;
  glued   text := '';
  reason  text;
begin
  if raw = '' then
    return null;
  end if;

  if raw ~ '(https?://|www\.|t\.me/|discord\.gg|\m[a-z0-9-]+\.(ru|com|net|org|gg|me|io|su|xyz|рф)\M)' then
    return 'Ссылки на сторонние сайты запрещены';
  end if;
  if raw ~ '(телеграм|телега|tg канал|тг канал|discord|дискорд|whatsapp|ватсап|номер телефона|\+7\s?\d{3})' then
    return 'Контакты и мессенджеры запрещены';
  end if;

  parts := regexp_split_to_array(raw, '[\s_]+');
  foreach p in array parts loop
    if p ~ '[а-яёa-z]\*+[а-яёa-z]' then
      return 'Нецензурная лексика';
    end if;
    tok := public.vm_normalize_token(p);
    -- "х у й" style: glue consecutive one-letter tokens and check them together
    if char_length(tok) = 1 then
      glued := glued || tok;
      continue;
    end if;
    if char_length(glued) > 1 then
      reason := public.vm_token_reason(glued);
      if reason is not null then return reason; end if;
    end if;
    glued := '';
    reason := public.vm_token_reason(tok);
    if reason is not null then return reason; end if;
  end loop;
  if char_length(glued) > 1 then
    return public.vm_token_reason(glued);
  end if;
  return null;
end $$;

-- ───────────────────────── triggers ─────────────────────────

create or replace function public.vm_is_banned(uid uuid)
returns boolean language sql stable security definer set search_path = public as $$
  select coalesce((select banned from public.profiles where id = uid), false);
$$;

create or replace function public.vm_profiles_guard()
returns trigger language plpgsql security definer set search_path = public as $$
declare reason text;
begin
  new.username := lower(btrim(new.username));
  new.display_name := btrim(new.display_name);
  if tg_op = 'INSERT' or new.username is distinct from old.username then
    if exists (select 1 from public.reserved_usernames r where r.username = new.username) then
      raise exception 'VM_REJECT:%', 'Этот username зарезервирован' using errcode = 'P0001';
    end if;
    if exists (select 1 from public.profiles p where p.username = new.username and p.id <> new.id) then
      raise exception 'VM_REJECT:%', 'Этот username уже занят' using errcode = 'P0001';
    end if;
  end if;
  reason := coalesce(public.vm_check_text(new.username), public.vm_check_text(new.display_name));
  if reason is not null then
    raise exception 'VM_REJECT:%', reason using errcode = 'P0001';
  end if;
  if tg_op = 'INSERT' then
    new.verified := false;
    new.banned := false;
    new.strikes := 0;
    new.subscribers_count := 0;
    new.videos_count := 0;
    new.created_at := now();
  end if;
  return new;
end $$;
drop trigger if exists profiles_guard on public.profiles;
create trigger profiles_guard before insert or update on public.profiles
  for each row execute function public.vm_profiles_guard();

create or replace function public.vm_videos_guard()
returns trigger language plpgsql security definer set search_path = public as $$
declare reason text;
begin
  if public.vm_is_banned(new.author_id) then
    raise exception 'VM_REJECT:%', 'Канал заблокирован за нарушения' using errcode = 'P0001';
  end if;
  if new.storage_key not like 'pending/' || new.author_id::text || '/%' then
    raise exception 'VM_REJECT:%', 'Файл загружен неправильно, попробуйте ещё раз' using errcode = 'P0001';
  end if;
  reason := coalesce(public.vm_check_text(new.description), public.vm_check_text(new.mod_title));
  if reason is not null then
    raise exception 'VM_REJECT:%', reason using errcode = 'P0001';
  end if;
  new.status := 'pending';
  new.reject_reason := null;
  new.likes_count := 0;
  new.comments_count := 0;
  new.reports_count := 0;
  new.thumb_key := null;
  new.checked_at := null;
  new.created_at := now();
  return new;
end $$;
drop trigger if exists videos_guard on public.videos;
create trigger videos_guard before insert on public.videos
  for each row execute function public.vm_videos_guard();

-- Keeps profiles.videos_count in sync and queues files of deleted videos for removal from B2.
create or replace function public.vm_videos_after()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  if tg_op = 'DELETE' then
    insert into public.storage_trash(key) values (old.storage_key) on conflict do nothing;
    if old.thumb_key is not null then
      insert into public.storage_trash(key) values (old.thumb_key) on conflict do nothing;
    end if;
    if old.status = 'approved' then
      update public.profiles set videos_count = greatest(videos_count - 1, 0) where id = old.author_id;
    end if;
    return old;
  end if;
  if tg_op = 'UPDATE' and new.status is distinct from old.status then
    if new.status = 'approved' then
      update public.profiles set videos_count = videos_count + 1 where id = new.author_id;
    elsif old.status = 'approved' then
      update public.profiles set videos_count = greatest(videos_count - 1, 0) where id = new.author_id;
    end if;
  end if;
  return new;
end $$;
drop trigger if exists videos_after on public.videos;
create trigger videos_after after update or delete on public.videos
  for each row execute function public.vm_videos_after();

create or replace function public.vm_comments_guard()
returns trigger language plpgsql security definer set search_path = public as $$
declare reason text;
begin
  if public.vm_is_banned(new.author_id) then
    raise exception 'VM_REJECT:%', 'Канал заблокирован за нарушения' using errcode = 'P0001';
  end if;
  reason := public.vm_check_text(new.body);
  if reason is not null then
    raise exception 'VM_REJECT:%', reason using errcode = 'P0001';
  end if;
  new.created_at := now();
  return new;
end $$;
drop trigger if exists comments_guard on public.comments;
create trigger comments_guard before insert on public.comments
  for each row execute function public.vm_comments_guard();

create or replace function public.vm_counters()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  if tg_table_name = 'likes' then
    if tg_op = 'INSERT' then
      update public.videos set likes_count = likes_count + 1 where id = new.video_id;
    else
      update public.videos set likes_count = greatest(likes_count - 1, 0) where id = old.video_id;
    end if;
  elsif tg_table_name = 'comments' then
    if tg_op = 'INSERT' then
      update public.videos set comments_count = comments_count + 1 where id = new.video_id;
    else
      update public.videos set comments_count = greatest(comments_count - 1, 0) where id = old.video_id;
    end if;
  elsif tg_table_name = 'subscriptions' then
    if tg_op = 'INSERT' then
      update public.profiles set subscribers_count = subscribers_count + 1 where id = new.channel_id;
    else
      update public.profiles set subscribers_count = greatest(subscribers_count - 1, 0) where id = old.channel_id;
    end if;
  elsif tg_table_name = 'reports' and tg_op = 'INSERT' then
    -- 5 reports hide the video until it is reviewed by hand
    update public.videos
       set reports_count = reports_count + 1,
           status = case when reports_count + 1 >= 5 and status = 'approved' then 'hidden' else status end
     where id = new.video_id;
  end if;
  return null;
end $$;
drop trigger if exists likes_counter on public.likes;
create trigger likes_counter after insert or delete on public.likes
  for each row execute function public.vm_counters();
drop trigger if exists comments_counter on public.comments;
create trigger comments_counter after insert or delete on public.comments
  for each row execute function public.vm_counters();
drop trigger if exists subscriptions_counter on public.subscriptions;
create trigger subscriptions_counter after insert or delete on public.subscriptions
  for each row execute function public.vm_counters();
drop trigger if exists reports_counter on public.reports;
create trigger reports_counter after insert on public.reports
  for each row execute function public.vm_counters();

-- ───────────────────────── RPC ─────────────────────────

-- NULL = free, otherwise the reason it can't be used.
create or replace function public.vm_username_problem(name text)
returns text language plpgsql stable security definer set search_path = public as $$
declare n text := lower(btrim(coalesce(name, '')));
begin
  if n !~ '^[a-z0-9_]{3,24}$' then
    return '3–24 символа: латинские буквы, цифры и _';
  end if;
  if exists (select 1 from public.reserved_usernames r where r.username = n) then
    return 'Этот username зарезервирован';
  end if;
  if exists (select 1 from public.profiles p where p.username = n and p.id <> coalesce(auth.uid(), '00000000-0000-0000-0000-000000000000'::uuid)) then
    return 'Этот username уже занят';
  end if;
  return public.vm_check_text(n);
end $$;

-- Deletes the caller's channel with all videos, likes, comments and subscriptions.
-- The Google account stays; a new channel can be created later.
create or replace function public.delete_my_channel()
returns void language plpgsql security definer set search_path = public as $$
begin
  if auth.uid() is null then
    raise exception 'not signed in';
  end if;
  delete from public.profiles where id = auth.uid();
end $$;

-- Used by the moderation bot after a rejection: 3 strikes ban the channel.
create or replace function public.vm_add_strike(uid uuid)
returns void language sql security definer set search_path = public as $$
  update public.profiles
     set strikes = strikes + 1,
         banned  = banned or strikes + 1 >= 3
   where id = uid;
$$;

revoke all on function public.vm_add_strike(uuid) from public, anon, authenticated;
revoke all on function public.delete_my_channel() from public, anon;
grant execute on function public.delete_my_channel() to authenticated;
grant execute on function public.vm_check_text(text) to anon, authenticated;
grant execute on function public.vm_username_problem(text) to anon, authenticated;

-- ───────────────────────── RLS ─────────────────────────

alter table public.profiles           enable row level security;
alter table public.reserved_usernames enable row level security;
alter table public.videos             enable row level security;
alter table public.likes              enable row level security;
alter table public.subscriptions      enable row level security;
alter table public.comments           enable row level security;
alter table public.reports            enable row level security;
alter table public.storage_trash      enable row level security;
alter table public.banned_words       enable row level security;
alter table public.allowed_words      enable row level security;

drop policy if exists profiles_read   on public.profiles;
drop policy if exists profiles_insert on public.profiles;
drop policy if exists profiles_update on public.profiles;
create policy profiles_read   on public.profiles for select using (true);
create policy profiles_insert on public.profiles for insert to authenticated
  with check (id = auth.uid());
create policy profiles_update on public.profiles for update to authenticated
  using (id = auth.uid()) with check (id = auth.uid());
revoke insert, update on public.profiles from authenticated, anon;
grant  insert (id, username, display_name, accepted_rules_at) on public.profiles to authenticated;
grant  update (username, display_name) on public.profiles to authenticated;

drop policy if exists videos_read   on public.videos;
drop policy if exists videos_insert on public.videos;
drop policy if exists videos_delete on public.videos;
create policy videos_read on public.videos for select
  using (status = 'approved' or author_id = auth.uid());
create policy videos_insert on public.videos for insert to authenticated
  with check (author_id = auth.uid());
create policy videos_delete on public.videos for delete to authenticated
  using (author_id = auth.uid());
revoke update on public.videos from authenticated, anon;

drop policy if exists likes_read   on public.likes;
drop policy if exists likes_insert on public.likes;
drop policy if exists likes_delete on public.likes;
create policy likes_read   on public.likes for select to authenticated using (user_id = auth.uid());
create policy likes_insert on public.likes for insert to authenticated
  with check (user_id = auth.uid());
create policy likes_delete on public.likes for delete to authenticated
  using (user_id = auth.uid());

drop policy if exists subs_read   on public.subscriptions;
drop policy if exists subs_insert on public.subscriptions;
drop policy if exists subs_delete on public.subscriptions;
create policy subs_read   on public.subscriptions for select to authenticated using (subscriber_id = auth.uid());
create policy subs_insert on public.subscriptions for insert to authenticated
  with check (subscriber_id = auth.uid());
create policy subs_delete on public.subscriptions for delete to authenticated
  using (subscriber_id = auth.uid());

drop policy if exists comments_read   on public.comments;
drop policy if exists comments_insert on public.comments;
drop policy if exists comments_delete on public.comments;
create policy comments_read on public.comments for select
  using (exists (select 1 from public.videos v where v.id = video_id and v.status = 'approved'));
create policy comments_insert on public.comments for insert to authenticated
  with check (author_id = auth.uid()
              and exists (select 1 from public.videos v where v.id = video_id and v.status = 'approved'));
create policy comments_delete on public.comments for delete to authenticated
  using (author_id = auth.uid());
revoke update on public.comments from authenticated, anon;

drop policy if exists reports_insert on public.reports;
create policy reports_insert on public.reports for insert to authenticated
  with check (user_id = auth.uid());

-- reserved_usernames, storage_trash, banned_words, allowed_words: no policies → service role only.

insert into public.reserved_usernames (username) values
  ('admin'), ('administrator'), ('moderator'), ('support'), ('vmcraft'), ('vmcontent'),
  ('official'), ('vmcraft_support'), ('vmcraft_team'), ('vmcraftofficial'), ('vmcraft_admin'),
  ('root'), ('system'), ('null'), ('undefined')
on conflict do nothing;
