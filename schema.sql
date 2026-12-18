-- VMContent backend schema (Supabase / PostgreSQL).
-- Applied once to a fresh project; safe to re-run thanks to IF NOT EXISTS / OR REPLACE.

create extension if not exists pgcrypto;

-- ───────────────────────── tables ─────────────────────────

create table if not exists public.profiles (
  id          uuid primary key references auth.users(id) on delete cascade,
  nickname    text unique,
  avatar_url  text,
  banned      boolean not null default false,
  strikes     int     not null default 0,
  created_at  timestamptz not null default now(),
  constraint nickname_format check (
    nickname is null or (char_length(nickname) between 3 and 20
                         and nickname ~ '^[A-Za-zА-Яа-яЁё0-9_]+$'))
);

create table if not exists public.videos (
  id             uuid primary key default gen_random_uuid(),
  author_id      uuid not null references public.profiles(id) on delete cascade,
  mod_source     text not null default 'modrinth',
  mod_id         text not null,
  mod_slug       text,
  mod_title      text not null,
  mod_icon       text,
  description    text not null default '' check (char_length(description) <= 500),
  video_path     text not null,
  thumb_path     text,
  duration_sec   int,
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
create index if not exists videos_mod_idx    on public.videos(mod_id);

create table if not exists public.likes (
  user_id    uuid not null references public.profiles(id) on delete cascade,
  video_id   uuid not null references public.videos(id)   on delete cascade,
  created_at timestamptz not null default now(),
  primary key (user_id, video_id)
);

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

-- mode: 'any'   — root anywhere inside a word
--       'start' — word starts with the root
--       'exact' — whole word equals the root
create table if not exists public.banned_words (
  word   text primary key,
  mode   text not null default 'any' check (mode in ('any','start','exact')),
  reason text not null default 'Нецензурная лексика'
);

-- Words that contain a banned root but are fine ("застрахуй", "мандарин"...).
-- A token is skipped when it starts with any of these.
create table if not exists public.allowed_words (
  word text primary key
);

-- ───────────────────────── text filter ─────────────────────────

-- Lowercase, map look-alike latin letters and digits to cyrillic, ё→е,
-- drop separators inside a word ("х*й", "х.у.й"), squeeze repeats ("бляяя").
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

-- Returns a human-readable rejection reason, or NULL when the text is clean.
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

  parts := regexp_split_to_array(raw, '\s+');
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
  if new.nickname is not null and (tg_op = 'INSERT' or new.nickname is distinct from old.nickname) then
    reason := public.vm_check_text(new.nickname);
    if reason is not null then
      raise exception 'VM_REJECT:%', reason using errcode = 'P0001';
    end if;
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
    raise exception 'VM_REJECT:%', 'Аккаунт заблокирован за нарушения' using errcode = 'P0001';
  end if;
  reason := public.vm_check_text(new.description);
  if reason is null then
    reason := public.vm_check_text(new.mod_title);
  end if;
  if reason is not null then
    raise exception 'VM_REJECT:%', reason using errcode = 'P0001';
  end if;
  new.status := 'pending';
  new.reject_reason := null;
  new.likes_count := 0;
  new.comments_count := 0;
  new.reports_count := 0;
  new.thumb_path := null;
  new.checked_at := null;
  new.created_at := now();
  return new;
end $$;
drop trigger if exists videos_guard on public.videos;
create trigger videos_guard before insert on public.videos
  for each row execute function public.vm_videos_guard();

create or replace function public.vm_comments_guard()
returns trigger language plpgsql security definer set search_path = public as $$
declare reason text;
begin
  if public.vm_is_banned(new.author_id) then
    raise exception 'VM_REJECT:%', 'Аккаунт заблокирован за нарушения' using errcode = 'P0001';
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
drop trigger if exists reports_counter on public.reports;
create trigger reports_counter after insert on public.reports
  for each row execute function public.vm_counters();

-- ───────────────────────── RPC ─────────────────────────

create or replace function public.delete_my_account()
returns void language plpgsql security definer set search_path = public, auth as $$
begin
  if auth.uid() is null then
    raise exception 'not signed in';
  end if;
  delete from auth.users where id = auth.uid();
end $$;

-- Used by the moderation bot after a rejection: 3 strikes ban the author.
create or replace function public.vm_add_strike(uid uuid)
returns void language sql security definer set search_path = public as $$
  update public.profiles
     set strikes = strikes + 1,
         banned  = banned or strikes + 1 >= 3
   where id = uid;
$$;

revoke all on function public.vm_add_strike(uuid) from public, anon, authenticated;
revoke all on function public.delete_my_account() from public, anon;
grant execute on function public.delete_my_account() to authenticated;
grant execute on function public.vm_check_text(text) to anon, authenticated;

-- ───────────────────────── RLS ─────────────────────────

alter table public.profiles      enable row level security;
alter table public.videos        enable row level security;
alter table public.likes         enable row level security;
alter table public.comments      enable row level security;
alter table public.reports       enable row level security;
alter table public.banned_words  enable row level security;
alter table public.allowed_words enable row level security;

drop policy if exists profiles_read   on public.profiles;
drop policy if exists profiles_insert on public.profiles;
drop policy if exists profiles_update on public.profiles;
create policy profiles_read   on public.profiles for select using (true);
create policy profiles_insert on public.profiles for insert to authenticated
  with check (id = auth.uid());
create policy profiles_update on public.profiles for update to authenticated
  using (id = auth.uid()) with check (id = auth.uid());
revoke update on public.profiles from authenticated, anon;
grant  update (nickname, avatar_url) on public.profiles to authenticated;
revoke insert on public.profiles from authenticated, anon;
grant  insert (id, nickname, avatar_url) on public.profiles to authenticated;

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
create policy likes_read   on public.likes for select using (true);
create policy likes_insert on public.likes for insert to authenticated
  with check (user_id = auth.uid());
create policy likes_delete on public.likes for delete to authenticated
  using (user_id = auth.uid());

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

-- banned_words / allowed_words: no policies → only the service role (bot) can read them.

-- ───────────────────────── storage ─────────────────────────

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('videos', 'videos', true, 52428800,
        array['video/mp4','video/quicktime','video/webm','video/3gpp'])
on conflict (id) do update
  set public = excluded.public,
      file_size_limit = excluded.file_size_limit,
      allowed_mime_types = excluded.allowed_mime_types;

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('thumbs', 'thumbs', true, 2097152, array['image/jpeg','image/png','image/webp'])
on conflict (id) do nothing;

drop policy if exists vm_videos_upload on storage.objects;
drop policy if exists vm_videos_delete on storage.objects;
create policy vm_videos_upload on storage.objects for insert to authenticated
  with check (bucket_id = 'videos'
              and (storage.foldername(name))[1] = auth.uid()::text
              and not public.vm_is_banned(auth.uid()));
create policy vm_videos_delete on storage.objects for delete to authenticated
  using (bucket_id = 'videos' and (storage.foldername(name))[1] = auth.uid()::text);
