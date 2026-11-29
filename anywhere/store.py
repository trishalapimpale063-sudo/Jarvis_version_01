"""One atomic state record per laptop, shared by Firestore and local tests."""
from copy import deepcopy
from hashlib import sha256
from hmac import compare_digest
from threading import RLock


def digest(secret):
    return sha256(secret.encode("utf-8")).hexdigest()


def matches(secret, hashed):
    return compare_digest(digest(secret), hashed or "")


class MemoryStore:
    """For tests and loopback development."""

    def __init__(self):
        self.records = {}
        self.lock = RLock()

    def change(self, key, update):
        with self.lock:
            before = self.records.get(key)
            state = deepcopy(before) if before is not None else {}
            answer = update(state)
            if state != before and state:
                self.records[key] = state
            return deepcopy(answer)

    def owned(self, uid):
        with self.lock:
            return [(key, deepcopy(record)) for key, record in self.records.items()
                    if record.get("owner") == uid][:30]


class FirestoreStore:
    def __init__(self, client):
        self.client = client
        self.collection = client.collection("jarvis_anywhere_devices")

    def change(self, key, update):
        from google.cloud import firestore

        ref = self.collection.document(key)

        @firestore.transactional
        def apply(transaction):
            snapshot = ref.get(transaction=transaction)
            before = snapshot.to_dict() if snapshot.exists else {}
            state = deepcopy(before)
            answer = update(state)
            if state != before:
                transaction.set(ref, state)
            return answer

        return apply(self.client.transaction())

    def owned(self, uid):
        from google.cloud.firestore_v1.base_query import FieldFilter

        query = self.collection.where(filter=FieldFilter("owner", "==", uid)).limit(30)
        return [(snapshot.id, snapshot.to_dict()) for snapshot in query.stream()]
