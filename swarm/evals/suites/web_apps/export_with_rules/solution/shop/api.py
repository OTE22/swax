"""What the app can do. Each function gets the open database, the user, and the sent data."""

import html
import sqlite3

from shop import money


class Refused(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


def _invoice(con: sqlite3.Connection, user, number: int):
    row = con.execute("SELECT i.*, c.name AS customer FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.id = ?", (number,)).fetchone()
    if row is None or (user["role"] != "admin" and row["owner_id"] != user["id"]):
        raise Refused(404, "There is no such invoice")
    return row


def _full(con, row) -> dict:
    items = [dict(x) | {"total": money.line_total(x["price"], x["pieces"])}
             for x in con.execute("SELECT name, price, pieces FROM items WHERE invoice_id = ? ORDER BY id", (row["id"],))]
    return dict(row) | {"items": items, "total": sum(x["total"] for x in items)}


def list_invoices(con, user) -> list[dict]:
    rows = con.execute("SELECT i.*, c.name AS customer FROM invoices i JOIN customers c ON c.id = i.customer_id "
                       "WHERE ? = 'admin' OR i.owner_id = ? ORDER BY i.id", (user["role"], user["id"])).fetchall()
    return [_full(con, row) for row in rows]


def get_invoice(con, user, number: int) -> dict:
    return _full(con, _invoice(con, user, number))


def print_invoice(con, user, number: int) -> str:
    inv = _full(con, _invoice(con, user, number))
    lines = "".join(f"<tr><td>{html.escape(x['name'])}<td>{x['pieces']}<td>{money.show(x['total'])}" for x in inv["items"])
    return f"<!doctype html><title>Invoice {inv['id']}</title><h1>{html.escape(inv['title'])}</h1><p>{html.escape(inv['customer'])}<table>{lines}</table><b>{money.show(inv['total'])}</b>"


def delete_invoice(con, user, number: int) -> dict:
    _invoice(con, user, number)
    con.execute("DELETE FROM items WHERE invoice_id = ?", (number,))
    con.execute("DELETE FROM invoices WHERE id = ?", (number,))
    return {"ok": True}


def _customer(con, user, number: int):
    row = con.execute("SELECT * FROM customers WHERE id = ?", (number,)).fetchone()
    if row is None or (user["role"] != "admin" and row["owner_id"] != user["id"]):
        raise Refused(404, "There is no such customer")
    return row


def get_customer(con, user, number: int) -> dict:
    return dict(_customer(con, user, number))


def list_customers(con, user) -> list[dict]:
    return [dict(x) for x in con.execute("SELECT * FROM customers WHERE ? = 'admin' OR owner_id = ? ORDER BY name", (user["role"], user["id"]))]


def new_invoice(con, user, data: dict) -> dict:
    title, day, items = str(data.get("title", "")).strip(), str(data.get("day", "")), data.get("items") or []
    if not title or len(title) > 100:
        raise Refused(400, "The title is missing or too long")
    if len(day) != 10:
        raise Refused(400, "The day is missing")
    if not isinstance(items, list) or not items:
        raise Refused(400, "An invoice needs an item")
    customer = _customer(con, user, int(data.get("customer_id") or 0))
    number = con.execute("INSERT INTO invoices (owner_id, customer_id, day, title) VALUES (?, ?, ?, ?)",
                         (user["id"], customer["id"], day, title)).lastrowid
    for x in items:
        pieces, price = int(x.get("pieces", 1)), money.to_cents(x.get("price", 0))
        if pieces < 1 or price < 0:
            raise Refused(400, "Pieces and price can't be negative")
        con.execute("INSERT INTO items (invoice_id, name, price, pieces) VALUES (?, ?, ?, ?)", (number, str(x.get("name", ""))[:100], price, pieces))
    return get_invoice(con, user, number)


def month(con, user, which: str) -> dict:
    rows = [x for x in list_invoices(con, user) if x["day"].startswith(which)]
    return {"month": which, "invoices": len(rows), "total": sum(x["total"] for x in rows)}


def export(con, user, which: str) -> str:
    """The invoices of a month for Excel."""
    def cell(text) -> str:
        text = str(text)
        text = "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
        return '"' + text.replace('"', '""') + '"' if any(c in text for c in ';"\r\n') else text
    rows = [["Nummer", "Datum", "Kunde", "Titel", "Betrag"]] + [[x["id"], x["day"], x["customer"], x["title"], money.show(x["total"]).replace(".", ",")]
                                                               for x in list_invoices(con, user) if x["day"].startswith(which)]
    return "\ufeff" + "".join(";".join(map(cell, row)) + "\r\n" for row in rows)


def list_bookings(con, user, day: str) -> list[dict]:
    return [dict(x) for x in con.execute("SELECT * FROM bookings WHERE day = ? ORDER BY hour, room", (day,))]


def book(con, user, data: dict) -> dict:
    room, day, hour = str(data.get("room", "")), str(data.get("day", "")), int(data.get("hour", -1))
    if room not in ("Studio", "Lab") or len(day) != 10 or not 8 <= hour <= 19:
        raise Refused(400, "Room, day or hour is wrong")
    if con.execute("SELECT 1 FROM bookings WHERE room = ? AND day = ? AND hour = ?", (room, day, hour)).fetchone():
        raise Refused(409, "This room is already taken at that time")
    number = con.execute("INSERT INTO bookings (room, day, hour, user_id) VALUES (?, ?, ?, ?)", (room, day, hour, user["id"])).lastrowid
    return {"id": number, "room": room, "day": day, "hour": hour}
