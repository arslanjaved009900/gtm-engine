-- Installed in the shared YuRocket (clay-clone) Supabase project; every object is
-- named gtm_engine / gtmengine_* so it cannot clash with that app.
-- Dashboard back end: API keys kept encrypted in Supabase Vault, plus editable settings.
-- Tables live in a schema the REST API does not expose. The dashboard and the worker reach
-- them only through the functions below, and each call must carry a token whose SHA-256
-- hash is stored in gtm_engine.app_tokens ('dashboard' may write keys but never read them
-- back; only 'worker' may read the decrypted values).

create schema if not exists gtm_engine;
revoke all on schema gtm_engine from public, anon, authenticated;

create table gtm_engine.app_tokens (
  role text primary key check (role in ('dashboard', 'worker')),
  token_hash text not null,
  created_at timestamptz not null default now()
);

create table gtm_engine.api_keys (
  name text primary key,
  secret_id uuid not null,
  last4 text not null,
  updated_at timestamptz not null default now()
);

create table gtm_engine.settings (
  key text primary key,
  value text not null,
  updated_at timestamptz not null default now()
);

create or replace function gtm_engine.require(p_token text, p_role text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if p_token is null or not exists (
    select 1 from gtm_engine.app_tokens
    where role = p_role and token_hash = encode(extensions.digest(p_token, 'sha256'), 'hex')
  ) then
    raise exception 'not allowed' using errcode = '42501';
  end if;
end $$;

create or replace function public.gtmengine_list_keys(p_token text)
returns table (name text, last4 text, updated_at timestamptz)
language plpgsql security definer set search_path = '' as $$
begin
  perform gtm_engine.require(p_token, 'dashboard');
  return query select k.name, k.last4, k.updated_at from gtm_engine.api_keys k order by k.name;
end $$;

create or replace function public.gtmengine_set_key(p_token text, p_name text, p_value text)
returns void language plpgsql security definer set search_path = '' as $$
declare v_id uuid; v_value text := btrim(p_value);
begin
  perform gtm_engine.require(p_token, 'dashboard');
  if p_name !~ '^(ANTHROPIC|APOLLO|INSTANTLY|TREG)_API_KEY(_[A-Z0-9_]{1,40})?$' then
    raise exception 'unknown key name %', p_name using errcode = '22023';
  end if;
  if length(v_value) < 8 or length(v_value) > 500 or v_value ~ '\s' then
    raise exception 'that does not look like an API key' using errcode = '22023';
  end if;
  select secret_id into v_id from gtm_engine.api_keys where name = p_name;
  if v_id is null then
    v_id := vault.create_secret(v_value, 'gtm_engine_' || p_name, 'gtm-engine API key');
    insert into gtm_engine.api_keys (name, secret_id, last4) values (p_name, v_id, right(v_value, 4));
  else
    perform vault.update_secret(v_id, v_value);
    update gtm_engine.api_keys set last4 = right(v_value, 4), updated_at = now() where name = p_name;
  end if;
end $$;

create or replace function public.gtmengine_delete_key(p_token text, p_name text)
returns void language plpgsql security definer set search_path = '' as $$
declare v_id uuid;
begin
  perform gtm_engine.require(p_token, 'dashboard');
  delete from gtm_engine.api_keys where name = p_name returning secret_id into v_id;
  if v_id is not null then
    delete from vault.secrets where id = v_id;
  end if;
end $$;

create or replace function public.gtmengine_get_settings(p_token text)
returns table (key text, value text, updated_at timestamptz)
language plpgsql security definer set search_path = '' as $$
begin
  if exists (select 1 from gtm_engine.app_tokens t
             where t.token_hash = encode(extensions.digest(coalesce(p_token, ''), 'sha256'), 'hex')) then
    return query select s.key, s.value, s.updated_at from gtm_engine.settings s order by s.key;
  else
    raise exception 'not allowed' using errcode = '42501';
  end if;
end $$;

create or replace function public.gtmengine_set_setting(p_token text, p_key text, p_value text)
returns void language plpgsql security definer set search_path = '' as $$
declare v numeric;
begin
  perform gtm_engine.require(p_token, 'dashboard');
  if p_key in ('GTM_TREG_MAX_COST_PER_1000', 'GTM_TREG_MAX_PER_LEAD') then
    begin v := p_value::numeric; exception when others then
      raise exception 'enter a number' using errcode = '22023'; end;
    if v <= 0 or v > 1000 then raise exception 'must be between 0 and 1000' using errcode = '22023'; end if;
  elsif p_key = 'GTM_ENRICHERS' then
    if p_value !~ '^(apollo|treg)(,(apollo|treg))?$' then
      raise exception 'use apollo, treg or both' using errcode = '22023';
    end if;
  else
    raise exception 'unknown setting %', p_key using errcode = '22023';
  end if;
  insert into gtm_engine.settings (key, value) values (p_key, p_value)
  on conflict (key) do update set value = excluded.value, updated_at = now();
end $$;

-- Only the worker (the machine that runs the engine) can read the decrypted keys.
create or replace function public.gtmengine_worker_secrets(p_token text)
returns table (name text, value text)
language plpgsql security definer set search_path = '' as $$
begin
  perform gtm_engine.require(p_token, 'worker');
  return query select k.name, d.decrypted_secret
               from gtm_engine.api_keys k join vault.decrypted_secrets d on d.id = k.secret_id;
end $$;

revoke all on function gtm_engine.require(text, text) from public, anon, authenticated;
revoke all on function public.gtmengine_list_keys(text), public.gtmengine_set_key(text, text, text),
  public.gtmengine_delete_key(text, text), public.gtmengine_get_settings(text), public.gtmengine_set_setting(text, text, text),
  public.gtmengine_worker_secrets(text) from public;
grant execute on function public.gtmengine_list_keys(text), public.gtmengine_set_key(text, text, text),
  public.gtmengine_delete_key(text, text), public.gtmengine_get_settings(text), public.gtmengine_set_setting(text, text, text),
  public.gtmengine_worker_secrets(text) to anon, authenticated;
