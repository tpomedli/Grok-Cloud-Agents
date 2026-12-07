"""SQLite-backed message bus. Bots talk ONLY through this and the shared db.

Topics: bus.analyst, bus.brain, bus.risk, bus.executor, bus.push (any 'bus.<x>' string works).
Delivery is at-least-once, per-consumer: a message stays visible to a consumer until that
consumer acks it. Ack by one consumer never hides it from another.

    import bus
    mid = bus.publish("bus.analyst", {"mint": "..."}, sender="scanner")
    for m in bus.consume("bus.analyst", consumer="analyst"):      # unacked by 'analyst'
        handle(m["payload"]); bus.ack(m["id"], "analyst")
    # or track position yourself:  bus.consume(topic, "analyst", since_id=last_id, include_acked=True)
"""
import json
import db

TOPICS = ("bus.analyst", "bus.brain", "bus.risk", "bus.executor", "bus.push")


def publish(topic, payload, sender, conn=None):
    """Append a message. Returns its id."""
    own = conn is None
    conn = conn or db.connect()
    try:
        cur = conn.execute("INSERT INTO bus(topic,sender,payload,ts) VALUES(?,?,?,?)",
                           (topic, sender, db.jdump(payload), db.now_iso()))
        return cur.lastrowid
    finally:
        if own:
            conn.close()


def _row(r):
    return {"id": r["id"], "topic": r["topic"], "sender": r["sender"],
            "payload": json.loads(r["payload"]), "ts": r["ts"], "acked_by": json.loads(r["acked_by"])}


def consume(topic, consumer, since_id=0, limit=100, include_acked=False, conn=None):
    """Messages on `topic` with id > since_id, oldest first.
    By default only those `consumer` has NOT acked. Does not ack."""
    own = conn is None
    conn = conn or db.connect()
    try:
        sql = "SELECT * FROM bus WHERE topic=? AND id>?"
        args = [topic, since_id]
        if not include_acked:
            sql += " AND acked_by NOT LIKE ?"
            args.append('%' + json.dumps(consumer) + '%')
        rows = conn.execute(sql + " ORDER BY id LIMIT ?", args + [limit]).fetchall()
        out = [_row(r) for r in rows]
        return out
    finally:
        if own:
            conn.close()


def ack(msg_id, consumer, conn=None):
    """Mark message acked by `consumer` (idempotent). Returns False if no such message."""
    own = conn is None
    conn = conn or db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT acked_by FROM bus WHERE id=?", (msg_id,)).fetchone()
        if r is None:
            conn.execute("ROLLBACK")
            return False
        lst = json.loads(r["acked_by"])
        if consumer not in lst:
            lst.append(consumer)
            conn.execute("UPDATE bus SET acked_by=? WHERE id=?", (json.dumps(lst), msg_id))
        conn.execute("COMMIT")
        return True
    finally:
        if own:
            conn.close()


def push(kind, message, sender, payload=None, conn=None):
    """Notify the human: publishes to bus.push AND writes the pushes log. Returns bus id."""
    own = conn is None
    conn = conn or db.connect()
    try:
        body = {"kind": kind, "message": message, "data": payload or {}}
        bid = publish("bus.push", body, sender, conn=conn)
        conn.execute("INSERT INTO pushes(ts,sender,kind,message,payload,bus_id) VALUES(?,?,?,?,?,?)",
                     (db.now_iso(), sender, kind, message, db.jdump(payload or {}), bid))
        return bid
    finally:
        if own:
            conn.close()
