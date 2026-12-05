-- Device notifications (Web Push). Safe to run more than once.
-- Run this in the Supabase SQL editor, then set VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_SUBJECT on the server
-- (generate the keys with: python scripts/generate_vapid_keys.py).
create table if not exists push_subscriptions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references profiles(id) on delete cascade,
  endpoint text not null unique,
  p256dh text not null,
  auth text not null,
  user_agent text,
  created_at timestamptz not null default now(),
  last_success_at timestamptz
);
create index if not exists push_subscriptions_user_idx on push_subscriptions(user_id);
-- Private: only the server (service role) reads this table, so RLS is on with no policies.
alter table push_subscriptions enable row level security;

notify pgrst, 'reload schema';
