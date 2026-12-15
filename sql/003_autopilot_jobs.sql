-- Phase 3: the GTM Engine page and the hourly autopilot queue every engine step, not only the
-- first four. Widens the allowed job commands; nothing else changes.
alter table gtm_engine.jobs drop constraint if exists jobs_command_check;
alter table gtm_engine.jobs add constraint jobs_command_check check (command = any (array[
  'intake', 'general_icp', 'campaign_icp', 'write',
  'plan', 'build_list', 'qualify', 'research', 'launch', 'activate', 'guard', 'autopilot'
]::text[]));
