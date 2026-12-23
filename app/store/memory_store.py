"""서버 메모리에 저장하는 저장소(STORAGE=memory).

노트북에서 바로 실행해 볼 수 있지만, Cloud Run에서는 문제가 생긴다.
- 새 리비전을 배포하거나 인스턴스가 꺼지면 저장한 것이 모두 사라진다.
- 인스턴스가 두 개 이상이면 요청마다 다른 인스턴스로 갈 수 있어 기억이 갈라진다.
그래서 여러 사람이 쓰기 전에는 STORAGE=supabase 로 바꾼다. 두 저장소는 같은 함수 이름을 쓴다.
"""
import itertools
import threading
from datetime import datetime, timezone

from app.store.base import DEFAULT_SETTINGS


def utcnow():
    return datetime.now(timezone.utc)


class MemoryStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.users = {}
        self.ledger = []  # 크레딧 원장. 사용자 데이터와 따로 두어 전체 삭제(delete_all)에도 남는다
        self.orders = {}  # 주문 번호 → 주문. 원장과 같은 이유로 따로 둔다

    def _user(self, uid):
        return self.users.setdefault(uid, {
            "character": None, "settings": dict(DEFAULT_SETTINGS), "messages": [],
            "summary": None, "memories": [], "reminders": []})

    # 캐릭터와 사용자 설정
    def get_character(self, uid):
        return self._user(uid)["character"]

    def save_character(self, uid, character):
        self._user(uid)["character"] = dict(character)

    def get_settings(self, uid):
        return dict(self._user(uid)["settings"])

    def save_settings(self, uid, settings):
        self._user(uid)["settings"].update(settings)

    # 대화
    def add_message(self, uid, role, content, meta=None):
        with self.lock:
            m = {"id": next(self.ids), "role": role, "content": content, "meta": meta or {}, "created_at": utcnow()}
            self._user(uid)["messages"].append(m)
        return m

    def recent_messages(self, uid, limit):
        return list(self._user(uid)["messages"][-limit:])

    def messages_after(self, uid, after_id):
        return [m for m in self._user(uid)["messages"] if m["id"] > (after_id or 0)]

    def get_message(self, uid, message_id):
        """이 사용자의 메시지 하나. 다른 사용자의 메시지면 None."""
        return next((m for m in self._user(uid)["messages"] if m["id"] == message_id), None)

    def get_summary(self, uid):
        return self._user(uid)["summary"]

    def save_summary(self, uid, text, covers_until):
        self._user(uid)["summary"] = {"text": text, "covers_until": covers_until}

    # 기억 메모
    def list_memories(self, uid):
        return [dict(m) for m in self._user(uid)["memories"]]

    def add_memory(self, uid, kind, text):
        with self.lock:
            m = {"id": next(self.ids), "kind": kind, "text": text, "created_at": utcnow(), "updated_at": utcnow()}
            self._user(uid)["memories"].append(m)
        return m

    def update_memory(self, uid, memory_id, text):
        for m in self._user(uid)["memories"]:
            if m["id"] == memory_id:
                m.update(text=text, updated_at=utcnow())

    def delete_memory(self, uid, memory_id):
        u = self._user(uid)
        u["memories"] = [m for m in u["memories"] if m["id"] != memory_id]

    def clear_memories(self, uid):
        self._user(uid)["memories"] = []

    # 약속
    def add_reminder(self, uid, text, due_at):
        with self.lock:
            r = {"id": next(self.ids), "text": text, "due_at": due_at.astimezone(timezone.utc),
                 "status": "pending", "delivered_at": None, "created_at": utcnow()}
            self._user(uid)["reminders"].append(r)
        return dict(r)

    def list_reminders(self, uid, status=None):
        items = [dict(r) for r in self._user(uid)["reminders"] if status in (None, r["status"])]
        return sorted(items, key=lambda r: r["due_at"])

    def cancel_reminder(self, uid, reminder_id):
        for r in self._user(uid)["reminders"]:
            if r["id"] == reminder_id and r["status"] == "pending":
                r["status"] = "cancelled"

    def claim_due_reminders(self, uid, now):
        """때가 된 약속을 '전달됨'으로 바꾸고, 이번에 바꾼 것만 돌려준다(같은 약속을 두 번 전하지 않게)."""
        claimed = []
        with self.lock:
            for r in self._user(uid)["reminders"]:
                if r["status"] == "pending" and r["due_at"] <= now:
                    r.update(status="delivered", delivered_at=utcnow())
                    claimed.append(dict(r))
        return claimed

    # 크레딧 원장(쌓기만 한다)
    def _balance(self, uid):
        return sum(r["delta"] for r in self.ledger if r["user_id"] == uid)

    def _add_ledger(self, uid, delta, reason, ref):
        if any(r["ref"] == ref for r in self.ledger):
            return False
        self.ledger.append({"user_id": uid, "delta": delta, "reason": reason, "ref": ref, "created_at": utcnow()})
        return True

    def credit_balance(self, uid):
        with self.lock:
            return self._balance(uid)

    def add_credits(self, uid, delta, reason, ref):
        """기록 한 줄을 쌓는다. 같은 참조가 이미 있으면 쌓지 않고 False."""
        with self.lock:
            return self._add_ledger(uid, delta, reason, ref)

    def spend_credits(self, uid, amount, reason, ref):
        """잔액 확인과 차감을 한 번에 한다. 남은 잔액을 돌려주고, 모자라면 None(아무것도 쌓지 않는다)."""
        with self.lock:
            left = self._balance(uid) - amount
            if left < 0:
                return None
            if not self._add_ledger(uid, -amount, reason, ref):
                raise ValueError("이미 쓴 참조입니다")
            return left

    def list_credits(self, uid, limit):
        """최근 기록. 새 것부터."""
        with self.lock:
            return [dict(r) for r in reversed(self.ledger) if r["user_id"] == uid][:limit]

    # 주문
    def create_order(self, uid, order_id, product_id, amount, credits):
        with self.lock:
            self.orders[order_id] = {"order_id": order_id, "user_id": uid, "product_id": product_id, "amount": amount,
                                     "credits": credits, "status": "pending", "payment_key": None, "approved_at": None,
                                     "created_at": utcnow()}

    def get_order(self, uid, order_id):
        """이 사용자의 주문 하나. 다른 사용자의 주문이면 None."""
        with self.lock:
            o = self.orders.get(order_id)
            return dict(o) if o and o["user_id"] == uid else None

    def fail_order(self, uid, order_id):
        """대기 상태일 때만 실패로 바꾼다. 완료된 주문은 그대로 둔다."""
        with self.lock:
            o = self.orders.get(order_id)
            if o and o["user_id"] == uid and o["status"] == "pending":
                o["status"] = "failed"

    def complete_order(self, uid, order_id, payment_key, approved_at):
        """승인이 확인된 주문을 완료로 바꾸고 크레딧을 쌓는다. 여러 번 불러도 한 번만 쌓인다. 잔액을 돌려준다."""
        with self.lock:
            o = self.orders[order_id]
            if o["user_id"] != uid:
                raise KeyError(order_id)
            if o["status"] != "done":
                o.update(status="done", payment_key=payment_key, approved_at=approved_at)
                self._add_ledger(uid, o["credits"], "purchase", f"order:{order_id}")
            return self._balance(uid)

    def delete_all(self, uid):
        """캐릭터, 설정, 대화, 기억, 약속을 지운다. 원장과 주문은 남긴다(지우면 무료 크레딧을 다시 받을 수 있고, 결제를 맞춰 볼 기준이 없어진다)."""
        self.users.pop(uid, None)
