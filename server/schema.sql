-- Run once in the Supabase SQL editor (project zpgkekwrrzmhvtxoihqs).
-- New tables, so the old ambulances / traffic_lights tables are left alone.

create table if not exists ambulances_v3 (
  id         text primary key,
  name       text,
  vehicle    text,
  approved   boolean not null default false,
  lat        double precision,
  lng        double precision,
  last_seen  timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists traffic_lights_v3 (
  id         text primary key,
  name       text,
  lat        double precision,
  lng        double precision,
  radius_m   real not null default 50,
  created_at timestamptz not null default now()
);

-- The server uses the service-role key, which bypasses RLS.
-- Enabling RLS with no policies keeps the public anon key out.
alter table ambulances_v3 enable row level security;
alter table traffic_lights_v3 enable row level security;
