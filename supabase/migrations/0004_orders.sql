-- 크레딧 주문. 0003_credits.sql 다음에 실행한다. 다시 실행해도 문제없다.
--
-- 결제를 시작하기 전에 주문을 대기(pending)로 저장한다. 승인할 때 비교할 기준 금액이 여기에 있다.
-- 토스페이먼츠가 승인한 뒤에만 complete_order 로 완료(done)로 바꾸고, 같은 트랜잭션에서 원장에 크레딧을 쌓는다.

create table if not exists public.orders (
  order_id text primary key,                   -- 추측할 수 없는 무작위 값. 토스페이먼츠의 orderId 이자 멱등키
  user_id uuid not null references auth.users (id) on delete cascade,
  product_id text not null,
  amount integer not null check (amount > 0),  -- 원
  credits integer not null check (credits > 0),
  status text not null default 'pending' check (status in ('pending', 'done', 'failed')),
  payment_key text unique,                     -- 승인된 결제의 키. 결제 조회와 취소에 쓴다
  approved_at timestamptz,                     -- 토스페이먼츠가 승인한 시각
  created_at timestamptz not null default now()
);
create index if not exists orders_user_id_idx on public.orders (user_id, created_at);

alter table public.orders enable row level security;

-- 서버(service_role)는 읽기와 추가를 하고, 상태와 승인 정보만 고칠 수 있다. 금액과 크레딧 수는 고칠 수 없고 삭제도 못 한다.
-- 브라우저 쪽 역할에는 아무 권한도 주지 않고, RLS 정책도 만들지 않는다.
revoke all on public.orders from anon, authenticated, service_role;
grant select, insert on public.orders to service_role;
grant update (status, payment_key, approved_at) on public.orders to service_role;

-- 승인이 확인된 주문을 완료로 바꾸고 크레딧을 쌓는다. 둘 다 되거나 둘 다 안 된다. 지급한 뒤의 잔액을 돌려준다.
-- 여러 번 불러도 한 번만 쌓인다(이미 완료면 건너뛰고, 원장의 참조 order:주문번호 도 유일하다).
create or replace function public.complete_order(p_order_id text, p_user_id uuid, p_payment_key text, p_approved_at timestamptz)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  v_order public.orders;
begin
  select * into v_order from public.orders where order_id = p_order_id and user_id = p_user_id for update;
  if not found then
    raise exception 'order not found';
  end if;
  if v_order.status <> 'done' then
    update public.orders set status = 'done', payment_key = p_payment_key, approved_at = p_approved_at
      where order_id = p_order_id;
    insert into public.credit_ledger (user_id, delta, reason, ref)
      values (p_user_id, v_order.credits, 'purchase', 'order:' || p_order_id)
      on conflict (ref) do nothing;
  end if;
  return public.credit_balance(p_user_id);
end;
$$;

revoke all on function public.complete_order(text, uuid, text, timestamptz) from public, anon, authenticated;
grant execute on function public.complete_order(text, uuid, text, timestamptz) to service_role;
