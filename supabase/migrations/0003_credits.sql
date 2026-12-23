-- 크레딧 원장. 0002_service_role_grants.sql 다음에 실행한다. 다시 실행해도 문제없다.
--
-- 크레딧이 늘고 준 기록을 한 줄씩 쌓기만 한다. 잔액은 그 사용자의 delta 를 모두 더한 값이다.
-- 잘못 차감했으면 그 줄을 고치거나 지우지 않고, 되돌리는 줄(+1)을 새로 쌓는다.

create table if not exists public.credit_ledger (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  delta integer not null check (delta <> 0),  -- 늘면 +, 줄면 -
  reason text not null,                        -- signup, chat, refund
  ref text not null unique,                    -- 무엇 때문인지. 유일해서 같은 일로 두 번 쌓이지 않는다(예: signup:사용자ID)
  created_at timestamptz not null default now()
);
create index if not exists credit_ledger_user_id_idx on public.credit_ledger (user_id, id);

alter table public.credit_ledger enable row level security;

-- 서버(service_role)는 읽기와 추가만 한다. 수정과 삭제 권한은 주지 않는다.
-- 브라우저 쪽 역할(anon, authenticated)에는 아무 권한도 주지 않고, RLS 정책도 만들지 않는다.
revoke all on public.credit_ledger from anon, authenticated, service_role;
grant select, insert on public.credit_ledger to service_role;

-- 잔액. 줄 수가 많아도 데이터베이스가 더하므로 서버가 기록을 모두 받아 오지 않아도 된다.
create or replace function public.credit_balance(p_user_id uuid)
returns integer
language sql stable
set search_path = ''
as $$
  select coalesce(sum(delta), 0)::integer from public.credit_ledger where user_id = p_user_id;
$$;

-- 잔액 확인과 차감을 한 번에 한다. 성공하면 남은 잔액, 모자라면 null(아무것도 쌓지 않는다).
-- 같은 사용자의 요청은 잠금으로 한 줄로 세운다. 동시에 여러 개를 보내도 잔액보다 많이 쓰지 못한다.
create or replace function public.spend_credits(p_user_id uuid, p_amount integer, p_reason text, p_ref text)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  v_balance integer;
begin
  if p_amount is null or p_amount <= 0 then
    raise exception 'p_amount must be positive';
  end if;
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('credits:' || p_user_id::text, 0));
  v_balance := public.credit_balance(p_user_id);
  if v_balance < p_amount then
    return null;
  end if;
  insert into public.credit_ledger (user_id, delta, reason, ref) values (p_user_id, -p_amount, p_reason, p_ref);
  return v_balance - p_amount;
end;
$$;

-- 함수는 기본으로 누구나 부를 수 있게 만들어지므로 권한을 거두고 서버에만 준다.
revoke all on function public.credit_balance(uuid) from public, anon, authenticated;
revoke all on function public.spend_credits(uuid, integer, text, text) from public, anon, authenticated;
grant execute on function public.credit_balance(uuid) to service_role;
grant execute on function public.spend_credits(uuid, integer, text, text) to service_role;
