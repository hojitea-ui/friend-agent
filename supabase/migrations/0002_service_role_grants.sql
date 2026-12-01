-- 서버(secret key = service_role)에만 테이블 읽기·쓰기 권한을 준다.
--
-- 최근 Supabase 새 프로젝트는 SQL로 만든 테이블에 어떤 역할에도 권한을 자동으로 주지 않는다.
-- 그러면 서버가 secret key로 요청해도 403(permission denied)을 받는다(2026-12-01 확인).
-- 0001_init.sql 다음에 실행한다. 권한이 이미 있는 프로젝트에서 다시 실행해도 문제없다.
--
-- anon, authenticated(브라우저 쪽 역할)에는 권한을 주지 않는다. RLS 정책도 만들지 않는다.
-- 브라우저는 데이터를 서버 API로만 읽고 쓴다(AGENTS.md).

grant select, insert, update, delete on all tables in schema public to service_role;
grant usage, select on all sequences in schema public to service_role;
