import hmac
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pandas as pd
import psycopg2
import streamlit as st
from psycopg2.extras import RealDictCursor

st.set_page_config(page_title="CNX Office Supply", page_icon="icon.png", layout="wide")
st.markdown("""<style>
[class*="st-key-dept_"] button {height:120px; border:2px solid #1F4E79;
  border-radius:14px; background:rgba(31,78,121,.08);}
[class*="st-key-dept_"] button p {font-size:1.35rem; font-weight:700;}
</style>""", unsafe_allow_html=True)

ICONS = {"Management": "💼", "HR": "👥", "CS": "🎧", "Inbound": "📥", "Inventory": "📦",
         "Outbound": "📤", "Support": "🛠️", "Transport": "🚚", "Return": "↩️", "แม่บ้าน": "🧹"}
ss = st.session_state
ss.setdefault("cart", {})


@st.cache_resource
def holder():
    return {"conn": None, "lock": threading.Lock()}


def connect():
    return psycopg2.connect(st.secrets["DATABASE_URL"], cursor_factory=RealDictCursor,
                            connect_timeout=10, keepalives=1, keepalives_idle=30,
                            keepalives_interval=10, keepalives_count=3)


def open_conn():
    h = holder()
    if h["conn"] is None or h["conn"].closed:
        h["conn"] = connect()
        h["conn"].autocommit = True    # การอ่านใช้รอบเดียว ไม่ต้อง BEGIN/COMMIT
    return h["conn"]


@contextmanager
def db():
    """สำหรับบันทึกข้อมูล: สำเร็จ = commit, error = rollback"""
    h = holder()
    with h["lock"]:
        try:
            with open_conn().cursor() as cur:
                cur.execute("SELECT 1")
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            h["conn"] = None
        conn = open_conn()
        with conn, conn.cursor() as cur:
            yield cur
    st.cache_data.clear()              # ข้อมูลเปลี่ยนแล้ว ล้าง cache


def fresh(sql, args=()):
    h = holder()
    with h["lock"]:
        for attempt in (1, 2):
            try:
                with open_conn().cursor() as cur:
                    cur.execute(sql, args)
                    return [dict(r) for r in cur.fetchall()]
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                h["conn"] = None       # สายหลุด ต่อใหม่แล้วลองอีกครั้ง
                if attempt == 2:
                    raise


@st.cache_data(ttl=30, show_spinner=False)
def query(sql, args=()):
    return fresh(sql, args)


@st.cache_resource(show_spinner=False)
def init_db():
    """สร้างตารางประวัติการแก้ไข และเพิ่มประเภท adjust (ทำครั้งเดียวตอนเปิดเว็บ)"""
    with db() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS public.asset_audit_log (
              id SERIAL PRIMARY KEY, changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              changed_by TEXT NOT NULL, table_name TEXT NOT NULL, record_key TEXT NOT NULL,
              field TEXT NOT NULL, old_value TEXT, new_value TEXT, reason TEXT);
            ALTER TABLE public.asset_stock_movements
              DROP CONSTRAINT IF EXISTS asset_stock_movements_movement_type_check;
            ALTER TABLE public.asset_stock_movements
              ADD CONSTRAINT asset_stock_movements_movement_type_check
              CHECK (movement_type IN ('opening','receive','issue','adjust'));""")


def log(cur, who, table, key, field, old, new, reason=""):
    cur.execute("INSERT INTO public.asset_audit_log (changed_by, table_name, record_key, "
                "field, old_value, new_value, reason) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (who, table, str(key), field, None if old is None else str(old),
                 None if new is None else str(new), reason))


def move(cur, code, change, kind, who, req_id=None, note=""):
    """ปรับ stock จริง + บันทึกการเคลื่อนไหว คืนค่ายอดใหม่"""
    cur.execute("UPDATE public.asset_items SET on_hand = on_hand + %s "
                "WHERE item_code=%s RETURNING on_hand", (change, code))
    new = cur.fetchone()["on_hand"]
    cur.execute("INSERT INTO public.asset_stock_movements (item_code, qty_change, "
                "movement_type, req_id, created_by) VALUES (%s,%s,%s,%s,%s)",
                (code, change, kind, req_id, who))
    log(cur, who, "สินค้า", code, "on_hand", new - change, new,
        f"จ่ายตามใบเบิก {req_id}" if req_id else f"รับเข้า {note}".strip())
    return new


def submit_request(emp_code, dept, cart):
    with db() as cur:
        # ล็อกแถวสินค้า กันสองคนกดเบิกชิ้นเดียวกันพร้อมกัน
        codes = sorted(cart)
        cur.execute("SELECT item_code FROM public.asset_items WHERE item_code = ANY(%s) "
                    "ORDER BY item_code FOR UPDATE", (codes,))
        cur.execute("SELECT item_code, name, available, active FROM public.asset_v_stock "
                    "WHERE item_code = ANY(%s)", (codes,))
        for row in cur.fetchall():
            if not row["active"] or cart[row["item_code"]] > row["available"]:
                raise ValueError(f"{row['name']} เหลือให้เบิก {row['available']}")
        cur.execute("INSERT INTO public.asset_requisitions (emp_code, department) "
                    "VALUES (%s,%s) RETURNING id", (emp_code, dept))
        req_id = cur.fetchone()["id"]
        for code, qty in cart.items():
            cur.execute("INSERT INTO public.asset_requisition_lines (req_id, item_code, qty) "
                        "VALUES (%s,%s,%s)", (req_id, code, qty))
        return req_id


def decide(req_id, approve, qtys, staff):
    with db() as cur:
        cur.execute("SELECT status FROM public.asset_requisitions WHERE id=%s FOR UPDATE", (req_id,))
        if cur.fetchone()["status"] != "pending":
            raise ValueError("ใบเบิกนี้ถูกดำเนินการไปแล้ว")
        if approve:
            for code, qty in sorted(qtys.items()):
                cur.execute("UPDATE public.asset_requisition_lines SET approved_qty=%s "
                            "WHERE req_id=%s AND item_code=%s", (qty, req_id, code))
                if qty:
                    move(cur, code, -qty, "issue", staff, req_id)
        result = "approved" if approve else "rejected"
        cur.execute("UPDATE public.asset_requisitions SET status=%s, decided_at=now(), "
                    "decided_by=%s WHERE id=%s", (result, staff, req_id))
        log(cur, staff, "ใบเบิก", req_id, "status", "pending", result)


def go(**state):
    ss.update(state)
    ss.cart = {}


def go_home():
    ss.pop("role", None)
    ss.pop("dept", None)
    go()


def add_to_cart(codes):
    for code in codes:
        if ss[f"q_{code}"]:
            ss.cart[code] = ss[f"q_{code}"]
        else:
            ss.cart.pop(code, None)


def pending_lines(dept):
    return query("""
        SELECT r.id AS "เลขใบเบิก",
               to_char(r.created_at AT TIME ZONE 'Asia/Bangkok','DD/MM/YYYY HH24:MI') AS "วันที่",
               e.name_th AS "ผู้เบิก", i.name AS "สินค้า", l.qty AS "จำนวน", i.unit AS "หน่วย"
        FROM public.asset_requisitions r
        JOIN public.asset_employees e USING (emp_code)
        JOIN public.asset_requisition_lines l ON l.req_id = r.id
        JOIN public.asset_items i USING (item_code)
        WHERE r.status='pending' AND r.department=%s ORDER BY r.id, i.item_code""", (dept,))


def request_page():
    if msg := ss.pop("flash", None):
        st.success(msg)

    # 1) เลือกฝ่าย
    if "dept" not in ss:
        st.button("← หน้าหลัก", on_click=go_home)
        st.title("เลือกฝ่ายของคุณ")
        cols = st.columns(3)
        rows = query("SELECT name FROM public.asset_departments ORDER BY sort_order, name")
        for n, row in enumerate(rows):
            d = row["name"]
            cols[n % 3].button(f"{ICONS.get(d, '🏢')} {d}", key=f"dept_{n}",
                               width="stretch", on_click=go, kwargs={"dept": d})
        return

    dept = ss.dept
    st.button("← เปลี่ยนฝ่าย", on_click=lambda: (ss.pop("dept"), go()))
    st.title(f"{ICONS.get(dept, '🏢')} {dept}")

    # 2) เลือกชื่อ
    people = {r["emp_code"]: r["name_th"] for r in query(
        "SELECT emp_code, name_th FROM public.asset_employees "
        "WHERE department=%s AND active ORDER BY name_th", (dept,))}
    emp = st.selectbox("ชื่อผู้เบิก", list(people), index=None, key=f"emp_{dept}",
                       format_func=lambda c: f"{people[c]} ({c})", placeholder="เลือกชื่อ")
    if not emp:
        if not people:
            st.info("ฝ่ายนี้ยังไม่มีรายชื่อพนักงาน")
        return

    # 3) รายการรออนุมัติของฝ่าย
    st.subheader("รายการของฝ่ายที่รอ ASSET อนุมัติ")
    pending = pending_lines(dept)
    if pending:
        st.dataframe(pending, hide_index=True, width="stretch")
    else:
        st.caption("ไม่มีรายการค้าง")

    # 4) หมวดหมู่ -> Item Group -> สินค้า
    st.subheader("เลือกสินค้า")
    stock = query("SELECT * FROM public.asset_v_stock WHERE active ORDER BY item_code")
    if not stock:
        st.info("ยังไม่มีสินค้าในระบบ")
        return
    by_id = {s["item_code"]: s for s in stock}
    found = st.selectbox("🔍 ค้นหาสินค้า (พิมพ์ชื่อหรือรหัส)", list(by_id), index=None,
                         format_func=lambda c: f"{c} {by_id[c]['name']}",
                         placeholder="พิมพ์เพื่อค้นหา เช่น ปากกา", key="search_item")
    if found:
        items = [by_id[found]]
    else:
        c1, c2 = st.columns(2)
        cat = c1.selectbox("หมวดหมู่", sorted({s["category"] for s in stock}))
        group = c2.selectbox("Item Group", sorted(
            {s["item_group"] for s in stock if s["category"] == cat}))
        items = [s for s in stock if s["category"] == cat and s["item_group"] == group]
    # อยู่ใน form: กด + / - แล้วหน้าไม่โหลดใหม่ จนกว่าจะกดปุ่มเพิ่ม
    with st.form(f"pick_{found or (cat, group)}", border=False):
        for s in items:
            code, avail = s["item_code"], max(s["available"], 0)
            ss[f"q_{code}"] = min(ss.cart.get(code, 0), avail)
            left, right = st.columns([4, 1])
            left.markdown(f"**{s['name']}**  \n{code} | คงเหลือให้เบิก {avail} {s['unit']}")
            right.number_input("จำนวน", min_value=0, max_value=avail, step=1,
                               key=f"q_{code}", disabled=avail == 0)
        st.form_submit_button("➕ เพิ่มลงรายการเบิก", type="primary",
                              on_click=add_to_cart,
                              args=([s["item_code"] for s in items],))

    # 5) สรุปและยืนยัน
    if not ss.cart:
        return
    st.subheader("สรุปรายการที่จะเบิก")
    by_code = {s["item_code"]: s for s in stock}
    st.dataframe([{"สินค้า": by_code[c]["name"], "จำนวน": q, "หน่วย": by_code[c]["unit"]}
                  for c, q in ss.cart.items() if c in by_code], hide_index=True)
    st.button("ล้างรายการ", on_click=go)
    if st.button("ยืนยันการเบิก", type="primary"):
        try:
            req_id = submit_request(emp, dept, ss.cart)
        except ValueError as e:
            st.error(f"บันทึกไม่ได้: {e} กรุณาปรับจำนวน")
        else:
            ss.cart = {}
            ss.flash = f"ส่งใบเบิกเลขที่ {req_id} แล้ว รอ ASSET อนุมัติ"
            st.rerun()


def csv_button(rows, filename):
    from io import BytesIO
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        pd.DataFrame(rows).to_excel(writer, index=False, sheet_name="data")
        for col in writer.sheets["data"].columns:
            width = max(len(str(c.value or "")) for c in col)
            writer.sheets["data"].column_dimensions[col[0].column_letter].width = min(width + 3, 60)
    st.download_button("ดาวน์โหลด Excel", buf.getvalue(), filename.replace(".csv", ".xlsx"),
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def stock_tab():
    rows = query("""
        SELECT item_code AS "รหัส", name AS "สินค้า", category AS "หมวดหมู่",
               location AS "ที่เก็บ", unit AS "หน่วย", on_hand AS "stock จริง",
               reserved AS "รออนุมัติ", available AS "เบิกได้",
               reorder_point::float AS "จุดสั่งซื้อ",
               COALESCE(reorder_point > 0 AND available <= reorder_point, FALSE) AS low
        FROM public.asset_v_stock WHERE active ORDER BY item_code""")
    low_count = sum(r["low"] for r in rows)
    a, b = st.columns(2)
    a.metric("สินค้าที่ใช้งาน", len(rows))
    b.metric("ถึงจุดสั่งซื้อ", low_count)
    search = st.text_input("ค้นหารหัสหรือชื่อสินค้า").strip().lower()
    only_low = st.checkbox("แสดงเฉพาะที่ถึงจุดสั่งซื้อ")
    shown = [{k: v for k, v in r.items() if k != "low"} for r in rows
             if (not only_low or r["low"])
             and search in f"{r['รหัส']} {r['สินค้า']}".lower()]
    st.dataframe(shown, hide_index=True, width="stretch")
    if shown:
        csv_button(shown, "stock.csv")


def report_tab():
    today = datetime.now(timezone(timedelta(hours=7))).date()
    picked = st.date_input("ช่วงวันที่ส่งใบเบิก", (today.replace(day=1), today),
                           format="DD/MM/YYYY")
    if len(picked) != 2:
        st.info("เลือกวันเริ่มต้นและวันสิ้นสุด")
        return
    rows = query("""
        SELECT r.id AS "เลขใบเบิก",
               to_char(r.created_at AT TIME ZONE 'Asia/Bangkok','DD/MM/YYYY HH24:MI') AS "วันที่",
               r.department AS "ฝ่าย", e.name_th AS "ผู้เบิก", i.item_code AS "รหัส",
               i.name AS "สินค้า", l.qty AS "ขอ", l.approved_qty AS "จ่าย", i.unit AS "หน่วย",
               CASE r.status WHEN 'pending' THEN 'รออนุมัติ'
                    WHEN 'approved' THEN 'อนุมัติ' ELSE 'ไม่อนุมัติ' END AS "สถานะ",
               r.decided_by AS "ผู้ทำรายการ"
        FROM public.asset_requisitions r
        JOIN public.asset_employees e USING (emp_code)
        JOIN public.asset_requisition_lines l ON l.req_id = r.id
        JOIN public.asset_items i USING (item_code)
        WHERE (r.created_at AT TIME ZONE 'Asia/Bangkok')::date BETWEEN %s AND %s
        ORDER BY r.id DESC, i.item_code""", picked)
    if not rows:
        st.caption("ไม่มีใบเบิกในช่วงนี้")
        return
    df = pd.DataFrame(rows)
    paid = df[(df["สถานะ"] == "อนุมัติ") & (df["จ่าย"] > 0)]
    st.subheader("ยอดจ่ายจริงแยกตามฝ่าย")
    depts = [r["name"] for r in query(
        "SELECT name FROM public.asset_departments ORDER BY sort_order, name")]
    dept = st.pills("เลือกฝ่าย", ["ทั้งหมด"] + depts, default="ทั้งหมด") or "ทั้งหมด"
    view = paid if dept == "ทั้งหมด" else paid[paid["ฝ่าย"] == dept]
    if view.empty:
        st.caption("ยังไม่มีการจ่ายในช่วงนี้")
    else:
        keys = ["รหัส", "สินค้า", "หน่วย"]
        if dept == "ทั้งหมด":
            keys = ["ฝ่าย"] + keys
        summary = view.groupby(keys, as_index=False, dropna=False).agg(
            **{"จำนวนครั้ง": ("เลขใบเบิก", "nunique"), "จ่าย": ("จ่าย", "sum")})
        st.dataframe(summary, hide_index=True, width="stretch")
        a, b = st.columns(2)
        a.metric("เบิกสะสม (ครั้ง / ใบเบิก)", view["เลขใบเบิก"].nunique())
        b.metric("รวมจำนวนที่จ่าย (ชิ้น)", f"{int(view['จ่าย'].sum()):,}")
    listed = df if dept == "ทั้งหมด" else df[df["ฝ่าย"] == dept]
    st.subheader(f"รายการใบเบิก: {dept}")
    if listed.empty:
        st.caption("ฝ่ายนี้ไม่มีใบเบิกในช่วงนี้")
        return
    st.dataframe(listed, hide_index=True, width="stretch")
    csv_button(listed.to_dict("records"), f"requisitions_{dept}.csv")


def done(message):
    ss.flash_admin = message
    ss.pop("snap", None)
    ss.ver = ss.get("ver", 0) + 1
    st.rerun()


def approve_tab():
    rows = query("""SELECT r.id, r.department, e.name_th, l.item_code, l.qty,
                           i.name, i.unit, i.on_hand
                    FROM public.asset_requisitions r
                    JOIN public.asset_employees e USING (emp_code)
                    JOIN public.asset_requisition_lines l ON l.req_id = r.id
                    JOIN public.asset_items i USING (item_code)
                    WHERE r.status='pending' ORDER BY r.id, l.item_code""")
    if not rows:
        st.caption("ไม่มีใบเบิกค้าง")
    for rid in dict.fromkeys(r["id"] for r in rows):
        lines = [r for r in rows if r["id"] == rid]
        head = lines[0]
        with st.expander(f"ใบเบิก {rid} | {head['department']} | {head['name_th']}"):
            with st.form(f"req_{rid}", border=False):
                qtys = {x["item_code"]: st.number_input(
                    f"{x['name']} (ขอ {x['qty']} {x['unit']}, stock จริง {x['on_hand']})",
                    0, x["qty"], x["qty"], key=f"a_{rid}_{x['item_code']}") for x in lines}
                a, b = st.columns(2)
                ok = a.form_submit_button("ยืนยันการจ่าย", type="primary")
                no = b.form_submit_button("ไม่อนุมัติ")
            if ok or no:
                try:
                    decide(rid, ok, qtys, ss.admin)
                except (ValueError, psycopg2.errors.CheckViolation) as err:
                    st.error(f"ทำรายการไม่ได้ (stock อาจไม่พอ): {err}")
                else:
                    done(f"บันทึกใบเบิก {rid} แล้ว")


def receive_tab():
    items = {r["item_code"]: r for r in query(
        "SELECT item_code, name, on_hand FROM public.asset_items ORDER BY item_code")}
    with st.form("receive", clear_on_submit=True):
        code = st.selectbox("สินค้า", list(items), format_func=lambda c:
                            f"{c} {items[c]['name']} (stock {items[c]['on_hand']})")
        qty = st.number_input("จำนวนรับเข้า", min_value=0, step=1)
        note = st.text_input("หมายเหตุ เช่น เลขที่ PO (ไม่บังคับ)").strip()
        ok = st.form_submit_button("บันทึกรับเข้า")
    if ok and qty:
        with db() as cur:
            move(cur, code, qty, "receive", ss.admin, note=note)
        done(f"รับเข้า {code} จำนวน {qty} แล้ว")


# (ชื่อคอลัมน์, ชื่อช่อง, ชนิด)
ITEM_FIELDS = [("name", "ชื่อสินค้า", "text"), ("category", "หมวดหมู่", "text"),
               ("item_group", "Item Group", "text"), ("unit", "หน่วยนับ", "text"),
               ("location", "สถานที่จัดเก็บ", "text"), ("on_hand", "stock จริง", "int"),
               ("reorder_point", "จุดสั่งซื้อ", "num"), ("unit_price", "ราคาต่อหน่วย", "num"),
               ("active", "ใช้งาน", "bool")]
EMP_FIELDS = [("name_th", "ชื่อ (ไทย)", "text"), ("name_en", "ชื่อ (อังกฤษ)", "text"),
              ("department", "ฝ่าย", "dept"), ("emp_group", "Group", "text"),
              ("function_type", "Function", "text"), ("position", "ตำแหน่ง", "text"),
              ("company", "สังกัด", "text"), ("active", "ใช้งาน", "bool")]
REQUIRED = {"name", "category", "item_group", "name_th"}


def field_input(label, kind, value, key):
    if kind == "bool":
        return st.checkbox(label, value=True if value is None else value, key=key)
    if kind == "int":
        return int(st.number_input(label, min_value=0, value=int(value or 0), step=1, key=key))
    if kind == "num":
        return st.number_input(label, min_value=0.0, value=None if value is None
                               else float(value), key=key)
    if kind == "dept":
        depts = [r["name"] for r in query(
            "SELECT name FROM public.asset_departments ORDER BY sort_order, name")]
        return st.selectbox(label, depts, index=depts.index(value) if value in depts else 0,
                            key=key)
    return st.text_input(label, value=value or "", key=key).strip()


def editor(title, table, pk, pk_label, fields, name_col):
    listing = {r[pk]: r[name_col] for r in query(
        f"SELECT {pk}, {name_col} FROM public.{table} ORDER BY {pk}")}
    NEW = "__new__"
    choice = st.selectbox(f"เลือก{title}", [NEW] + list(listing), key=f"pick_{table}",
                          format_func=lambda k: f"➕ เพิ่ม{title}ใหม่" if k == NEW
                          else f"{k} {listing[k]}")
    # จำค่าที่แสดงตอนเปิดฟอร์ม เพื่อเทียบว่าแก้จากอะไรเป็นอะไร
    if ss.get("snap", (None,))[0] != (table, choice):
        row = {} if choice == NEW else fresh(
            f"SELECT * FROM public.{table} WHERE {pk}=%s", (choice,))[0]
        ss.snap = ((table, choice), row)
    old = ss.snap[1]
    prefix = f"{table}_{choice}_{ss.get('ver', 0)}"
    with st.form(prefix):
        key = st.text_input(pk_label, key=f"{prefix}_pk").strip().upper() \
            if choice == NEW else choice
        new = {col: field_input(label, kind, old.get(col), f"{prefix}_{col}")
               for col, label, kind in fields}
        reason = st.text_input("สาเหตุที่เพิ่ม/แก้ไข (บังคับ)", key=f"{prefix}_why")
        ok = st.form_submit_button("บันทึก", type="primary")
    if not ok:
        return

    def same(col, x, y):
        if x in (None, "") and y in (None, ""):
            return True
        return float(x) == float(y) if col in ("reorder_point", "unit_price") \
            and None not in (x, y) else x == y

    if not key or any(not new[c] for c, _, _ in fields if c in REQUIRED):
        st.error("กรอกรหัสและชื่อ / หมวดหมู่ / Item Group ให้ครบ")
    elif table == "asset_employees" and not key.startswith("TH"):
        st.error("เพิ่มได้เฉพาะพนักงานรหัส TH")
    elif choice == NEW and key in listing:
        st.error("รหัสนี้มีอยู่แล้ว")
    elif choice == NEW and not reason.strip():
        st.error("กรุณาใส่สาเหตุที่เพิ่ม")
    elif choice == NEW:
        cols = [pk] + list(new)
        with db() as cur:
            cur.execute(f"INSERT INTO public.{table} ({','.join(cols)}) VALUES "
                        f"({','.join(['%s'] * len(cols))})", [key] + list(new.values()))
            log(cur, ss.admin, title, key, "เพิ่มใหม่", None,
                ", ".join(f"{k}={v}" for k, v in new.items()), reason)
            if new.get("on_hand"):
                cur.execute("INSERT INTO public.asset_stock_movements (item_code, qty_change, "
                            "movement_type, created_by) VALUES (%s,%s,'opening',%s)",
                            (key, new["on_hand"], ss.admin))
        done(f"เพิ่ม{title} {key} แล้ว")
    else:
        changed = {c: v for c, v in new.items() if not same(c, old.get(c), v)}
        if not changed:
            st.info("ไม่มีข้อมูลที่เปลี่ยน")
        elif not reason.strip():
            st.error("กรุณาใส่สาเหตุที่แก้ไข")
        else:
            try:
                with db() as cur:
                    cur.execute(f"SELECT * FROM public.{table} WHERE {pk}=%s FOR UPDATE", (key,))
                    now = cur.fetchone()
                    if any(now[c] != old[c] for c in changed):
                        raise ValueError
                    for col, value in changed.items():
                        cur.execute(f"UPDATE public.{table} SET {col}=%s WHERE {pk}=%s",
                                    (value, key))
                        log(cur, ss.admin, title, key, col, old[col], value, reason)
                    if "on_hand" in changed:
                        cur.execute("INSERT INTO public.asset_stock_movements (item_code, "
                                    "qty_change, movement_type, created_by) "
                                    "VALUES (%s,%s,'adjust',%s)",
                                    (key, changed["on_hand"] - old["on_hand"], ss.admin))
            except ValueError:
                ss.pop("snap", None)
                st.error("มีคนแก้ข้อมูลนี้ระหว่างนั้น กรุณาเลือกใหม่แล้วตรวจอีกครั้ง")
            else:
                done(f"แก้ไข {key} แล้ว")


def log_tab():
    view = st.radio("ดูแบบ", ["ภาพรวม", "รายสินค้า", "พนักงาน"], horizontal=True)
    today = datetime.now(timezone(timedelta(hours=7))).date()
    picked = st.date_input("ช่วงวันที่แก้ไข", (today - timedelta(days=365), today),
                           format="DD/MM/YYYY")
    if len(picked) != 2:
        st.info("เลือกวันเริ่มต้นและวันสิ้นสุด")
        return
    where = "(changed_at AT TIME ZONE 'Asia/Bangkok')::date BETWEEN %s AND %s"
    args = list(picked)
    if view == "พนักงาน":
        where += " AND table_name='พนักงาน'"
    elif view == "รายสินค้า":
        items = {r["item_code"]: r for r in query(
            "SELECT item_code, name, on_hand, unit FROM public.asset_items ORDER BY item_code")}
        code = st.selectbox("สินค้า (พิมพ์ค้นหาได้)", list(items),
                            format_func=lambda c: f"{c} {items[c]['name']}")
        st.metric("stock จริงปัจจุบัน", f"{items[code]['on_hand']} {items[code]['unit']}")
        where += " AND table_name='สินค้า' AND record_key=%s"
        args.append(code)
    rows = query(f"""SELECT to_char(changed_at AT TIME ZONE 'Asia/Bangkok',
                            'DD/MM/YYYY HH24:MI') AS "วันเวลา", table_name AS "ข้อมูล",
                            record_key AS "รหัส", field, old_value AS "จาก",
                            new_value AS "เป็น", reason AS "สาเหตุ", changed_by AS "ผู้แก้"
                     FROM public.asset_audit_log WHERE {where} ORDER BY id DESC""", args)
    if not rows:
        st.caption("ไม่มีการแก้ไขตามที่เลือก")
        return
    labels = {col: label for col, label, _ in ITEM_FIELDS + EMP_FIELDS}
    labels["status"] = "สถานะ"
    table = [{("ช่องที่แก้" if k == "field" else k):
              (labels.get(v, v) if k == "field" else v) for k, v in r.items()} for r in rows]
    if view == "ภาพรวม":
        goods = [r for r in table if r["ข้อมูล"] == "สินค้า"]
        if goods:
            names = {r["item_code"]: r["name"] for r in query(
                "SELECT item_code, name FROM public.asset_items")}
            summary = {}
            for r in goods:      # เรียงใหม่สุดก่อน ตัวแรกที่เจอคือครั้งล่าสุด
                x = summary.setdefault(r["รหัส"], {
                    "รหัส": r["รหัส"], "สินค้า": names.get(r["รหัส"], ""),
                    "จำนวนรายการแก้": 0, "แก้ล่าสุด": r["วันเวลา"]})
                x["จำนวนรายการแก้"] += 1
            st.subheader("สรุปรายสินค้า")
            st.dataframe(list(summary.values()), hide_index=True, width="stretch")
    st.subheader(f"รายการแก้ไข {len(table)} รายการ")
    st.dataframe(table, hide_index=True, width="stretch")
    csv_button(table, "audit_log.csv")


def asset_page():
    st.button("← หน้าหลัก", on_click=go_home)
    st.title("Admin (ASSET)")
    if "admin" not in ss:
        with st.form("login"):
            password = st.text_input("รหัสผ่าน ASSET", type="password")
            name = st.text_input("ชื่อผู้ทำรายการ").strip()
            ok = st.form_submit_button("เข้าสู่ระบบ", type="primary")
        if ok:
            if name and hmac.compare_digest(password.encode(),
                                            st.secrets["ASSET_PASSWORD"].encode()):
                ss.admin = name
                st.rerun()
            st.error("รหัสผ่านไม่ถูกต้อง หรือยังไม่ได้ใส่ชื่อ")
        return
    a, b = st.columns([5, 1])
    a.caption(f"ผู้ทำรายการ: {ss.admin}")
    b.button("ออกจากระบบ", on_click=ss.pop, args=("admin",))
    if msg := ss.pop("flash_admin", None):
        st.success(msg)
    pages = {
        "รออนุมัติ": approve_tab,
        "Stock": stock_tab,
        "แก้ไขสินค้า": lambda: editor("สินค้า", "asset_items", "item_code",
                                      "รหัสสินค้า", ITEM_FIELDS, "name"),
        "พนักงาน": lambda: editor("พนักงาน", "asset_employees", "emp_code",
                                  "รหัสพนักงาน", EMP_FIELDS, "name_th"),
        "ยอดการเบิก": report_tab,
        "รับเข้าสินค้า": receive_tab,
        "ประวัติการแก้ไข": log_tab,
    }
    # โหลดเฉพาะเมนูที่เลือก จึงเร็วกว่าแบบแท็บ
    pages[st.radio("เมนู", list(pages), horizontal=True, label_visibility="collapsed")]()


def home_page():
    st.title("ระบบเบิกอุปกรณ์สำนักงาน")
    a, b = st.columns(2)
    a.button("🛒 เบิกของ (USER)", key="dept_user", width="stretch",
             on_click=ss.update, kwargs={"role": "user"})
    b.button("🗂️ Admin (ASSET)", key="dept_admin", width="stretch",
             on_click=ss.update, kwargs={"role": "admin"})


init_db()
{"user": request_page, "admin": asset_page}.get(ss.get("role"), home_page)()
