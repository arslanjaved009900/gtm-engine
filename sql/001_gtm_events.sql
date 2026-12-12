-- Event log for the GTM engine. Apply in the Supabase SQL editor or as a migration.
create table if not exists public.gtm_events (
  id         bigint generated always as identity primary key,
  ts         timestamptz not null,
  client     text not null,
  campaign   text,
  type       text not null,
  actor      text not null default '',
  data       jsonb not null default '{}'::jsonb,
  inserted_at timestamptz not null default now()
);

create index if not exists gtm_events_client_ts on public.gtm_events (client, ts desc);
create index if not exists gtm_events_type on public.gtm_events (type);

-- Only the service role (server-side engine) writes; nobody reads through the anon key.
alter table public.gtm_events enable row level security;
