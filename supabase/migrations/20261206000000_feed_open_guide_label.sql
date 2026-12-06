-- Test phase (06.12.2026): everyone sees every post and every profile.
-- The visibility settings stay stored; set feed_open.open = false to go back
-- to the per-post / per-profile visibility.
create table if not exists public.feed_open (id int primary key default 1 check (id=1), open boolean not null default true);
insert into public.feed_open(id,open) values (1,true) on conflict (id) do update set open=true;
alter table public.feed_open enable row level security;
drop policy if exists feed_open_read on public.feed_open;
create policy feed_open_read on public.feed_open for select using (true);

CREATE OR REPLACE FUNCTION public.report_author_visible(author uuid)
 RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'public', 'pg_temp'
AS $function$
DECLARE vis TEXT;
BEGIN
  IF COALESCE((SELECT open FROM feed_open WHERE id = 1), false) THEN RETURN TRUE; END IF;
  SELECT COALESCE(visibility, 'all') INTO vis FROM profiles WHERE id = author;
  IF vis IS NULL OR vis = 'all' THEN RETURN TRUE; END IF;
  IF auth.uid() IS NULL THEN RETURN FALSE; END IF;
  IF auth.uid() = author THEN RETURN TRUE; END IF;
  IF vis = 'friends' THEN
    RETURN EXISTS (SELECT 1 FROM follows WHERE follower_id = auth.uid() AND following_id = author)
       AND EXISTS (SELECT 1 FROM follows WHERE follower_id = author AND following_id = auth.uid());
  END IF;
  RETURN FALSE;
END;
$function$;

CREATE OR REPLACE FUNCTION public.report_post_visible(author uuid, vis text)
 RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO 'public', 'pg_temp'
AS $function$
BEGIN
  IF COALESCE((SELECT open FROM feed_open WHERE id = 1), false) THEN RETURN TRUE; END IF;
  IF vis IS NULL OR vis = 'all' THEN RETURN TRUE; END IF;
  IF auth.uid() IS NULL THEN RETURN FALSE; END IF;
  IF auth.uid() = author THEN RETURN TRUE; END IF;
  IF vis = 'followers' THEN
    RETURN EXISTS (SELECT 1 FROM follows WHERE follower_id = auth.uid() AND following_id = author);
  END IF;
  IF vis = 'friends' THEN
    RETURN EXISTS (SELECT 1 FROM follows WHERE follower_id = auth.uid() AND following_id = author)
       AND EXISTS (SELECT 1 FROM follows WHERE follower_id = author AND following_id = auth.uid());
  END IF;
  RETURN FALSE;
END;
$function$;

-- profile label: Bergführer:in, Tourenleiter:in SAC 1 / 2 (self-declared)
alter table public.profiles add column if not exists guide_label text
  check (guide_label is null or guide_label in ('bergfuehrer','sac1','sac2','skilehrer'));
