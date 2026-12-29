import hmac
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pandas as pd
import psycopg2
import streamlit as st
from psycopg2.extras import RealDictCursor

st.set_page_config(page_title="เบิกอุปกรณ์สำนักงาน", page_icon="📦", layout="wide")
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


@contextmanager
def db():
    h = holder()
    with h["lock"]:            # ใช้ connection ร่วมกัน จึงเข้าทีละคำสั่ง
        conn = h["conn"]
        alive = conn is not None and not conn.closed
        if alive:
            try:                       # เช็กว่าสายยังไม่หลุด
                with conn, conn.cursor() as cur:
                    cur.execute("SELECT 1")
            except psycopg2.Error:
                alive = False
        if not alive:
            conn = h["conn"] = connect()
        with conn, conn.cursor() as cur:   # สำเร็จ = commit, error = rollback
            yield cur


def query(sql, args=()):
    with db() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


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
                    cur.execute("UPDATE public.asset_items SET on_hand = on_hand - %s "
                                "WHERE item_code=%s", (qty, code))
                    cur.execute("INSERT INTO public.asset_stock_movements (item_code, qty_change, "
                                "movement_type, req_id, created_by) VALUES (%s,%s,'issue',%s,%s)",
                                (code, -qty, req_id, staff))
        cur.execute("UPDATE public.asset_requisitions SET status=%s, decided_at=now(), decided_by=%s "
                    "WHERE id=%s", ("approved" if approve else "rejected", staff, req_id))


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
                               use_container_width=True, on_click=go, kwargs={"dept": d})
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
        st.dataframe(pending, hide_index=True, use_container_width=True)
    else:
        st.caption("ไม่มีรายการค้าง")

    # 4) หมวดหมู่ -> Item Group -> สินค้า
    st.subheader("เลือกสินค้า")
    stock = query("SELECT * FROM public.asset_v_stock WHERE active ORDER BY item_code")
    if not stock:
        st.info("ยังไม่มีสินค้าในระบบ")
        return
    c1, c2 = st.columns(2)
    cat = c1.selectbox("หมวดหมู่", sorted({s["category"] for s in stock}))
    group = c2.selectbox("Item Group", sorted(
        {s["item_group"] for s in stock if s["category"] == cat}))
    items = [s for s in stock if s["category"] == cat and s["item_group"] == group]
    # อยู่ใน form: กด + / - แล้วหน้าไม่โหลดใหม่ จนกว่าจะกดปุ่มเพิ่ม
    with st.form(f"pick_{cat}_{group}", border=False):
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
    # utf-8-sig เพื่อให้ Excel อ่านภาษาไทยได้
    data = pd.DataFrame(rows).to_csv(index=False).encode("utf-8-sig")
    st.download_button("ดาวน์โหลด CSV", data, filename, "text/csv")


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
    st.dataframe(shown, hide_index=True, use_container_width=True)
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
    paid = df[df["สถานะ"] == "อนุมัติ"]
    if not paid.empty:
        st.subheader("ยอดจ่ายจริงแยกตามฝ่าย")
        st.dataframe(paid.groupby(["ฝ่าย", "รหัส", "สินค้า", "หน่วย"], as_index=False,
                                  dropna=False)["จ่าย"].sum(),
                     hide_index=True, use_container_width=True)
    st.subheader("รายการใบเบิกทั้งหมด")
    st.dataframe(df, hide_index=True, use_container_width=True)
    csv_button(rows, "requisitions.csv")


def asset_page():
    st.button("← หน้าหลัก", on_click=go_home)
    st.title("Admin (ASSET)")
    password = st.text_input("รหัสผ่าน ASSET", type="password")
    if not hmac.compare_digest(password.encode(), st.secrets["ASSET_PASSWORD"].encode()):
        st.info("กรอกรหัสผ่านเพื่อเข้าใช้งาน")
        return
    staff = st.text_input("ชื่อผู้ทำรายการ").strip()
    if msg := ss.pop("flash", None):
        st.success(msg)
    tab_approve, tab_stock, tab_report, tab_receive = st.tabs(
        ["รออนุมัติ", "Stock", "ยอดการเบิก", "รับเข้าสินค้า"])

    with tab_approve:
        reqs = query("""SELECT r.id, r.department, e.name_th FROM public.asset_requisitions r
                        JOIN public.asset_employees e USING (emp_code)
                        WHERE r.status='pending' ORDER BY r.id""")
        if not reqs:
            st.caption("ไม่มีใบเบิกค้าง")
        for r in reqs:
            with st.expander(f"ใบเบิก {r['id']} | {r['department']} | {r['name_th']}"):
                lines = query("""SELECT l.item_code, l.qty, i.name, i.unit, i.on_hand
                                 FROM public.asset_requisition_lines l
                                 JOIN public.asset_items i USING (item_code)
                                 WHERE l.req_id=%s ORDER BY l.item_code""", (r["id"],))
                qtys = {}
                for x in lines:
                    qtys[x["item_code"]] = st.number_input(
                        f"{x['name']} (ขอ {x['qty']} {x['unit']}, stock จริง {x['on_hand']})",
                        0, x["qty"], x["qty"], key=f"a_{r['id']}_{x['item_code']}")
                a, b = st.columns(2)
                ok = a.button("ยืนยันการจ่าย", key=f"ok_{r['id']}", type="primary",
                              disabled=not staff)
                no = b.button("ไม่อนุมัติ", key=f"no_{r['id']}", disabled=not staff)
                if ok or no:
                    try:
                        decide(r["id"], ok, qtys, staff)
                    except (ValueError, psycopg2.errors.CheckViolation) as e:
                        st.error(f"ทำรายการไม่ได้: {e}")
                    else:
                        ss.flash = f"บันทึกใบเบิก {r['id']} แล้ว"
                        st.rerun()

    with tab_stock:
        stock_tab()

    with tab_report:
        report_tab()

    with tab_receive:
        items = {r["item_code"]: r for r in query(
            "SELECT item_code, name, on_hand, unit FROM public.asset_items ORDER BY item_code")}
        with st.form("receive", clear_on_submit=True):
            code = st.selectbox("สินค้า", list(items), format_func=lambda c:
                                f"{c} {items[c]['name']} (stock {items[c]['on_hand']})")
            qty = st.number_input("จำนวนรับเข้า", min_value=0, step=1)
            if st.form_submit_button("บันทึกรับเข้า"):
                if not staff or not qty:
                    st.error("กรอกชื่อผู้ทำรายการและจำนวนก่อน")
                else:
                    with db() as cur:
                        cur.execute("UPDATE public.asset_items SET on_hand=on_hand+%s "
                                    "WHERE item_code=%s", (qty, code))
                        cur.execute("INSERT INTO public.asset_stock_movements (item_code, qty_change,"
                                    " movement_type, created_by) VALUES (%s,%s,'receive',%s)",
                                    (code, qty, staff))
                    ss.flash = f"รับเข้า {code} จำนวน {qty} แล้ว"
                    st.rerun()


def home_page():
    st.title("ระบบเบิกอุปกรณ์สำนักงาน")
    a, b = st.columns(2)
    a.button("🛒 ผู้เบิกของ (USER)", key="dept_user", use_container_width=True,
             on_click=ss.update, kwargs={"role": "user"})
    b.button("🗂️ Admin (ASSET)", key="dept_admin", use_container_width=True,
             on_click=ss.update, kwargs={"role": "admin"})


{"user": request_page, "admin": asset_page}.get(ss.get("role"), home_page)()
