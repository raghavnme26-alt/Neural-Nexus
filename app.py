"""
Manager Order Approval Dashboard
Run with:  pip install streamlit pandas  &&  streamlit run app.py
Keep visual_interface.json in the same folder as this file.
"""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

# ================================================================ 1. LOAD THE JSON
def load_ui():
    path = Path(__file__).with_name("visual_interface.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        st.error("visual_interface.json not found. Put it in the same folder as app.py.")
        st.stop()
    except json.JSONDecodeError as e:
        st.error(f"visual_interface.json has a syntax error: {e}")
        st.stop()


UI = load_ui()

# Short names for the JSON sections we use a lot
THEME = UI["theme"]
URG = UI["urgency"]
CARDS = UI["cards"]
BTN = UI["buttons"]
MSG = UI["messages"]
CUR = UI["app"]["currency_symbol"]

# ================================================================ 2. PAGE SETUP (uses JSON)
# set_page_config must be the first Streamlit call after loading the JSON
st.set_page_config(
    page_title=UI["app"]["title"],
    page_icon=UI["app"]["icon"],
    layout=UI["app"]["layout"],
)

shadow = "0 1px 4px rgba(0,0,0,.08)" if THEME["card_shadow"] else "none"
padding = "0.4rem" if CARDS["compact_mode"] else "0.9rem"

st.markdown(
    f"""
    <style>
    html, body, [class*="st-"] {{ font-family: {THEME['font_family']}; }}
    [data-testid="stVerticalBlockBorderWrapper"] {{
        border-radius: {THEME['card_radius_px']}px;
        box-shadow: {shadow};
    }}
    [data-testid="stVerticalBlockBorderWrapper"] [data-testid="stVerticalBlockBorderWrapper"] {{
        padding: {padding};
    }}
    .pill {{ display:inline-block; padding:1px 10px; border-radius:999px;
             font-size:.78rem; font-weight:600; margin-right:6px; }}
    .muted {{ color:{THEME['muted_text']}; font-size:.88rem; }}
    .due-overdue {{ color:#DC2626; font-weight:600; }}
    </style>
    """,
    unsafe_allow_html=True,
)

# ================================================================ 3. SETTINGS NOT IN JSON
REJECT_REASONS = ["Over budget", "Not needed right now", "Duplicate request",
                  "Needs more information", "Other"]
URGENCY_WEIGHT = {"Critical": 50, "High": 35, "Medium": 20, "Low": 5}
NOW = datetime.now()


def money(x):
    return f"{CUR}{x:,.0f}"  # currency symbol comes from the JSON


# ================================================================ 4. SAMPLE DATA
def load_sample_orders():
    rows = [
        ("ORD-1001", "Asha Rao", "Engineering", "Replacement servers (x2)", 8200, "Critical", -6, 4),
        ("ORD-1002", "Vikram Shah", "Marketing", "Conference booth package", 3400, "Medium", -30, 72),
        ("ORD-1003", "Meera Nair", "Operations", "Safety gloves (bulk)", 450, "High", -20, 20),
        ("ORD-1004", "Rohan Das", "HR", "Office chairs (x10)", 2900, "Low", -50, 120),
        ("ORD-1005", "Priya Menon", "Finance", "Annual audit software license", 12500, "High", -10, 48),
        ("ORD-1006", "Kiran Patel", "Engineering", "USB-C cables (x40)", 180, "Low", -3, 96),
        ("ORD-1007", "Sana Khan", "Operations", "Forklift battery", 5600, "Critical", -2, -3),
        ("ORD-1008", "Dev Malhotra", "Marketing", "Printed brochures", 760, "Medium", -15, 36),
    ]
    return [
        {"id": i, "requester": r, "department": d, "item": it, "amount": amt,
         "urgency": u, "submitted": NOW + timedelta(hours=sub),
         "due": NOW + timedelta(hours=due), "status": "Pending",
         "pinned": False, "note": "", "decided_at": None}
        for i, r, d, it, amt, u, sub, due in rows
    ]


if "orders" not in st.session_state:
    st.session_state.orders = load_sample_orders()


# ================================================================ 5. LOGIC
def priority_score(o):
    """Higher score = needs the manager's attention sooner."""
    score = URGENCY_WEIGHT[o["urgency"]] + min(o["amount"] / 1000, 25)
    hours_left = (o["due"] - datetime.now()).total_seconds() / 3600
    if hours_left < 0:
        score += 25
    elif hours_left <= 24:
        score += 15
    elif hours_left <= 72:
        score += 8
    if o["pinned"]:
        score += 40
    return round(score, 1)


def due_html(o):
    hours = (o["due"] - datetime.now()).total_seconds() / 3600
    if hours < 0:
        return f'<span class="due-overdue">⏰ Overdue by {abs(int(hours))}h</span>'
    if hours < 24:
        return f"⏳ Due in {int(hours)}h"
    return f"📅 Due in {int(hours // 24)}d"


def find(order_id):
    return next(o for o in st.session_state.orders if o["id"] == order_id)


def decide(order_id, status, note=""):
    o = find(order_id)
    o["status"], o["note"], o["decided_at"] = status, note, datetime.now()


def decide_from_widget(order_id, status):
    note = ""
    if status == "Rejected":
        reason = st.session_state.get(f"reason_{order_id}", REJECT_REASONS[0])
        extra = st.session_state.get(f"extra_{order_id}", "").strip()
        note = f"{reason}: {extra}" if extra else reason
    decide(order_id, status, note)


def toggle_pin(order_id):
    o = find(order_id)
    o["pinned"] = not o["pinned"]


def undo(order_id):
    o = find(order_id)
    o["status"], o["note"], o["decided_at"] = "Pending", "", None


def bulk_decide(status):
    ids = [o["id"] for o in st.session_state.orders
           if o["status"] == "Pending" and st.session_state.get(f"sel_{o['id']}")]
    for oid in ids:
        decide(oid, status, "Bulk rejected" if status == "Rejected" else "")
        st.session_state[f"sel_{oid}"] = False


def approve_quick_wins(limit):
    for o in st.session_state.orders:
        if o["status"] == "Pending" and o["urgency"] == "Low" and o["amount"] <= limit:
            decide(o["id"], "Approved", "Auto-approved (quick win)")


# ================================================================ 5b. INVENTORY DATA + LOGIC
INV = UI["inventory"]


def load_inventory():
    # sku, item, unit, on_hand, safety_stock, daily_use, unit_cost, warehouse
    rows = [
        ("SKU-001", "Cement 50kg", "bags", 142, 500, 47, 6.5, "Fury Warehouse"),
        ("SKU-002", "Atlantic Salmon", "kg", 28, 80, 5.6, 14.0, "Atlas Warehouse"),
        ("SKU-003", "PVC Pipe 4in", "pcs", 89, 200, 10, 9.0, "Nexus Warehouse"),
        ("SKU-004", "Steel Rebar 12mm", "pcs", 640, 400, 35, 11.5, "Fury Warehouse"),
        ("SKU-005", "Safety Gloves", "pairs", 310, 250, 12, 2.2, "Atlas Warehouse"),
        ("SKU-006", "LED Panel 40W", "pcs", 75, 120, 6, 18.0, "Nexus Warehouse"),
        ("SKU-007", "Paint 20L White", "cans", 220, 150, 8, 42.0, "Atlas Warehouse"),
        ("SKU-008", "Copper Wire 2.5mm", "rolls", 55, 60, 3, 85.0, "Fury Warehouse"),
    ]
    return [
        {"sku": s, "item": n, "unit": u, "on_hand": oh, "safety": sf, "daily_use": du,
         "unit_cost": uc, "warehouse": w, "reorder_order_id": None}
        for s, n, u, oh, sf, du, uc, w in rows
    ]


def load_pos():
    # id, supplier, sku, qty, eta_days, status
    rows = [
        ("PO-2026-0841", "Oakridge", "SKU-001", 600, 0, "On time"),
        ("PO-2026-0839", "Verdant Fields", "SKU-002", 100, 1, "On time"),
        ("PO-2026-0835", "TerraGrow", "SKU-003", 300, 3, "Delayed"),
        ("PO-2026-0830", "BrightLite", "SKU-006", 150, 5, "On time"),
    ]
    return [{"id": i, "supplier": sp, "sku": sk, "qty": q, "eta_days": e, "status": status}
            for i, sp, sk, q, e, status in rows]


# warehouse name, area, pallets used, pallet capacity
WAREHOUSES = [
    ("Fury Warehouse", "East Distribution Hub", 1080, 1200),
    ("Atlas Warehouse", "Central Fulfillment Center", 1000, 1600),
    ("Nexus Warehouse", "North Industrial Park", 760, 1400),
]

if "inventory" not in st.session_state:
    st.session_state.inventory = load_inventory()
    st.session_state.pos = load_pos()
    st.session_state.movement = {
        "Week": ["W1", "W2", "W3", "W4", "W5", "W6"],
        "Inbound": [915, 800, 610, 765, 880, 1010],
        "Outbound": [990, 1030, 1060, 1095, 1125, 1180],
        "Adjustments": [540, 470, 440, 490, 600, 800],
    }


def inv_find(sku):
    return next(i for i in st.session_state.inventory if i["sku"] == sku)


def days_left(i):
    return i["on_hand"] / i["daily_use"] if i["daily_use"] else 999


def stock_status(i):
    if i["on_hand"] >= i["safety"]:
        return "OK"
    return "Critical" if days_left(i) <= INV["critical_days"] else "Low Stock"


def reorder_qty(i):
    return max(int(i["safety"] * INV["reorder_target_multiplier"] - i["on_hand"]), 1)


def reorder_pending(i):
    oid = i.get("reorder_order_id")
    return bool(oid) and find(oid)["status"] == "Pending"


def next_order_id():
    nums = [int(o["id"].split("-")[1]) for o in st.session_state.orders]
    return f"ORD-{max(nums) + 1}"


def create_reorder(sku):
    """Creates a purchase request that lands in the manager's approval queue."""
    i = inv_find(sku)
    qty = reorder_qty(i)
    status = stock_status(i)
    oid = next_order_id()
    now = datetime.now()
    st.session_state.orders.append({
        "id": oid, "requester": "Inventory", "department": i["warehouse"],
        "item": f"Reorder: {i['item']} ({qty:,} {i['unit']})",
        "amount": qty * i["unit_cost"],
        "urgency": "Critical" if status == "Critical" else "Medium",
        "submitted": now, "due": now + timedelta(hours=max(days_left(i) * 12, 4)),
        "status": "Pending", "pinned": False, "note": "", "decided_at": None,
    })
    i["reorder_order_id"] = oid


def receive_po(po_id):
    po = next(p for p in st.session_state.pos if p["id"] == po_id)
    po["status"] = "Received"
    inv_find(po["sku"])["on_hand"] += po["qty"]
    st.session_state.movement["Inbound"][-1] += po["qty"]


def apply_adjustment():
    sku = st.session_state.get("inv_adj_sku")
    change = int(st.session_state.get("inv_adj_qty", 0))
    if not sku or change == 0:
        return
    i = inv_find(sku)
    i["on_hand"] = max(i["on_hand"] + change, 0)
    st.session_state.movement["Adjustments"][-1] += abs(change)
    st.session_state.setdefault("inv_log", []).append({
        "When": datetime.now().strftime("%d %b %H:%M"), "Item": i["item"],
        "Change": change, "Reason": st.session_state.get("inv_adj_reason", ""),
    })


def eta_label(days):
    return "ETA Today" if days == 0 else "ETA Tomorrow" if days == 1 else f"ETA +{days} days"


def pill(text, color):
    return (f'<span class="pill" style="background:{color}1A;color:{color};'
            f'border:1px solid {color}55">{text}</span>')


# ================================================================ 6. SIDEBAR (button text from JSON)
orders = st.session_state.orders
pending_all = [o for o in orders if o["status"] == "Pending"]

with st.sidebar:
    st.header("Filters")
    f_dept = st.multiselect("Department", sorted({o["department"] for o in orders}))
    f_urg = st.multiselect("Urgency", list(URG))  # urgency names come from the JSON
    f_search = st.text_input("Search item or requester")
    st.divider()
    st.header("Quick actions")
    limit = st.number_input(f"Quick-win limit ({CUR or 'amount'})", min_value=0, value=500, step=100)
    st.button(BTN["quick_win"], on_click=approve_quick_wins, args=(limit,), use_container_width=True)

# ================================================================ 7. TITLE + METRICS (uses JSON)
st.title(f"{UI['app']['icon']} {UI['app']['title']}")

overdue = [o for o in pending_all if o["due"] < datetime.now()]
urgent = [o for o in pending_all if o["urgency"] in ("Critical", "High")]
metric_values = {
    "pending": len(pending_all),
    "urgent": len(urgent),
    "overdue": len(overdue),
    "value": money(sum(o["amount"] for o in pending_all)),
}
# JSON decides which metrics to show and what to call them
shown = [m for m in UI["metrics"]["show"] if m in metric_values]
for col, key in zip(st.columns(len(shown)), shown):
    col.metric(UI["metrics"]["labels"][key], metric_values[key])

tab_pending, tab_inventory, tab_history = st.tabs(
    [UI["tabs"]["pending"], UI["tabs"]["inventory"], UI["tabs"]["history"]]
)

# ================================================================ 8. PENDING TAB
with tab_pending:
    visible = pending_all
    if f_dept:
        visible = [o for o in visible if o["department"] in f_dept]
    if f_urg:
        visible = [o for o in visible if o["urgency"] in f_urg]
    if f_search:
        q = f_search.lower()
        visible = [o for o in visible if q in o["item"].lower() or q in o["requester"].lower()]
    visible = sorted(visible, key=priority_score, reverse=True)

    if not visible:
        st.success(MSG["empty_queue"])
    else:
        b1, b2, b3 = st.columns([1.2, 1.2, 4])
        b1.button(BTN["approve_selected"], on_click=bulk_decide, args=("Approved",), type="primary")
        b2.button(BTN["reject_selected"], on_click=bulk_decide, args=("Rejected",))
        b3.caption(MSG["sort_hint"])

    for o in visible:
        u = URG[o["urgency"]]  # {"color": ..., "icon": ..., "label": ...} from the JSON
        with st.container(border=True):
            if CARDS["show_color_bar"]:
                st.markdown(
                    f'<div style="height:4px;border-radius:4px;background:{u["color"]};margin-bottom:4px"></div>',
                    unsafe_allow_html=True,
                )

            sel, info, score, actions = st.columns([0.5, 5, 1.2, 3])
            sel.checkbox("Select", key=f"sel_{o['id']}", label_visibility="collapsed")

            pill = (f'<span class="pill" style="background:{u["color"]}1A;color:{u["color"]};'
                    f'border:1px solid {u["color"]}55">{u["icon"]} {u["label"]}</span>')
            pin = "📌 " if o["pinned"] else ""
            lines = [f"**{pin}{o['item']}**", f"{pill}<span class='muted'>{o['id']}</span>"]
            if CARDS["show_requester"]:
                lines[-1] += f" <span class='muted'>· {o['requester']} ({o['department']})</span>"
            detail = f"💰 **{money(o['amount'])}**"
            if CARDS["show_due_label"]:
                detail += f" · {due_html(o)}"
            lines.append(detail)
            info.markdown("  \n".join(lines), unsafe_allow_html=True)

            if CARDS["show_priority_score"]:
                score.metric("Priority", priority_score(o))

            with actions:
                a, r, p = st.columns(3)
                a.button(BTN["approve"], key=f"ap_{o['id']}", type="primary",
                         on_click=decide_from_widget, args=(o["id"], "Approved"))
                with r.popover(BTN["reject"]):
                    st.selectbox("Reason", REJECT_REASONS, key=f"reason_{o['id']}")
                    st.text_input("Comment (optional)", key=f"extra_{o['id']}")
                    st.button(BTN["confirm_reject"], key=f"rj_{o['id']}",
                              on_click=decide_from_widget, args=(o["id"], "Rejected"))
                p.button(BTN["unpin"] if o["pinned"] else BTN["pin"], key=f"pin_{o['id']}",
                         on_click=toggle_pin, args=(o["id"],))

# ================================================================ 8b. INVENTORY TAB
with tab_inventory:
    L = INV["labels"]
    sc = INV["status_colors"]
    inv, pos = st.session_state.inventory, st.session_state.pos
    status_of = {i["sku"]: stock_status(i) for i in inv}
    n_critical = sum(1 for v in status_of.values() if v == "Critical")
    n_low = sum(1 for v in status_of.values() if v != "OK")
    open_pos = [p for p in pos if p["status"] != "Received"]
    n_delayed = sum(1 for p in open_pos if p["status"] == "Delayed")
    n_attention = n_critical + n_delayed

    # ---- attention banner (rule-based)
    if n_attention:
        chips = ""
        if n_critical:
            chips += pill(f"● {n_critical} Stock Critical", sc["Critical"])
        if n_delayed:
            chips += pill(f"● {n_delayed} Supplier Delays", sc["Low Stock"])
        st.markdown(
            f'<div style="border:1px solid {THEME["accent"]}66;border-radius:{THEME["card_radius_px"]}px;'
            f'padding:10px 14px;margin-bottom:12px"><b>{L["banner_title"]}</b> · '
            f'{L["banner_text"].format(n=n_attention)} &nbsp; {chips}</div>',
            unsafe_allow_html=True,
        )
    else:
        st.success(L["no_attention"])

    # ---- KPI cards
    total_value = sum(i["on_hand"] * i["unit_cost"] for i in inv)
    kpis = [(L["kpi_skus"], f"{len(inv):,}"), (L["kpi_value"], money(total_value)),
            (L["kpi_low"], f"{n_low} SKU"), (L["kpi_receipts"], len(open_pos))]
    for col, (label, value) in zip(st.columns(4), kpis):
        with col.container(border=True):
            st.metric(label, value)

    # ---- stock movement trend + warehouse utilization
    left, right = st.columns([3, 2])
    with left.container(border=True):
        st.subheader(L["trend_title"])
        df = pd.DataFrame(st.session_state.movement).set_index("Week")
        st.line_chart(df, color=[INV["chart_colors"][c] for c in df.columns])
    with right.container(border=True):
        st.subheader(L["warehouse_title"])
        for name, area, used, cap in WAREHOUSES:
            pct = used / cap * 100
            level = "high" if pct >= INV["utilization_warn_pct"] else "ok"
            color = INV["utilization_colors"][level]
            st.markdown(
                f"**{name}**  \n<span class='muted'>{area} · {used:,}/{cap:,} pallets ({pct:.0f}%)</span>"
                f'<div style="background:#E5E7EB;border-radius:6px;height:8px;margin:4px 0 12px">'
                f'<div style="width:{pct:.0f}%;background:{color};height:8px;border-radius:6px"></div></div>',
                unsafe_allow_html=True,
            )
        tot_used = sum(w[2] for w in WAREHOUSES)
        tot_cap = sum(w[3] for w in WAREHOUSES)
        st.caption(f"Combined: {tot_used:,} / {tot_cap:,} pallets ({tot_used / tot_cap * 100:.1f}%)")

    # ---- critical stock table + incoming purchase orders
    left, right = st.columns([3, 2])
    with left.container(border=True):
        top, tog = st.columns([3, 2])
        top.subheader(f"{L['table_title']} ({n_low})")
        show_all = tog.toggle(L["view_all"], key="inv_show_all")
        rows = sorted(inv, key=days_left)
        if not show_all:
            rows = [i for i in rows if status_of[i["sku"]] != "OK"]

        widths = [2.2, 1.4, 1.4, 1.1, 1.4, 1.5]
        for col, text in zip(st.columns(widths), ["Item", "On hand", "Safety", "Days left", "Status", ""]):
            col.caption(text)
        for i in rows:
            status = status_of[i["sku"]]
            days_color = sc[status] if status == "Critical" else "inherit"
            c = st.columns(widths)
            c[0].write(i["item"])
            c[1].write(f"{i['on_hand']:,} {i['unit']}")
            c[2].write(f"{i['safety']:,} {i['unit']}")
            c[3].markdown(f'<span style="color:{days_color};font-weight:600">{days_left(i):.0f} days</span>',
                          unsafe_allow_html=True)
            c[4].markdown(pill(status, sc[status]), unsafe_allow_html=True)
            if status != "OK":
                if reorder_pending(i):
                    c[5].button(L["reorder_requested"], key=f"inv_ro_{i['sku']}", disabled=True)
                else:
                    c[5].button(L["reorder"], key=f"inv_ro_{i['sku']}", on_click=create_reorder,
                                args=(i["sku"],), help=f"Request {reorder_qty(i):,} {i['unit']} for approval")

    with right.container(border=True):
        st.subheader(L["po_title"])
        if not open_pos:
            st.caption("No open purchase orders.")
        for p in sorted(open_pos, key=lambda p: p["eta_days"]):
            item = inv_find(p["sku"])
            color = INV["po_colors"]["delayed" if p["status"] == "Delayed" else "on_time"]
            delay = " · Delayed" if p["status"] == "Delayed" else ""
            c1, c2 = st.columns([3, 2])
            c1.markdown(
                f'<div style="border-left:4px solid {color};padding-left:10px">'
                f'<b>{p["id"]}</b><br><span class="muted">{p["supplier"]} · {item["item"]} '
                f'×{p["qty"]:,} · {eta_label(p["eta_days"])}{delay}</span></div>',
                unsafe_allow_html=True,
            )
            c2.button(L["receive"], key=f"inv_rc_{p['id']}", on_click=receive_po, args=(p["id"],))

    # ---- manual stock adjustment
    with st.expander(L["adjust_title"]):
        with st.form("inv_adjust_form", clear_on_submit=True):
            a1, a2, a3 = st.columns(3)
            a1.selectbox("Item", [i["sku"] for i in inv], key="inv_adj_sku",
                         format_func=lambda s: f"{inv_find(s)['item']} ({s})")
            a2.number_input("Change (+ add / - remove)", step=1, value=0, key="inv_adj_qty")
            a3.selectbox("Reason", INV["adjust_reasons"], key="inv_adj_reason")
            st.form_submit_button(L["apply"], on_click=apply_adjustment)
        if st.session_state.get("inv_log"):
            st.caption("Recent adjustments")
            st.dataframe(pd.DataFrame(st.session_state.inv_log[-5:][::-1]),
                         use_container_width=True, hide_index=True)

# ================================================================ 9. HISTORY TAB
with tab_history:
    decided = [o for o in orders if o["status"] != "Pending"]
    if not decided:
        st.info(MSG["no_history"])
    else:
        decided.sort(key=lambda o: o["decided_at"], reverse=True)
        df = pd.DataFrame([
            {"Order": o["id"], "Item": o["item"], "Requester": o["requester"],
             "Amount": o["amount"], "Decision": o["status"], "Note": o["note"],
             "When": o["decided_at"].strftime("%d %b %H:%M")}
            for o in decided
        ])
        st.dataframe(df, use_container_width=True, hide_index=True)

        st.subheader("Changed your mind?")
        for o in decided[:5]:
            c1, c2 = st.columns([5, 1])
            c1.write(f"{o['id']} · {o['item']} → **{o['status']}**")
            c2.button(BTN["undo"], key=f"undo_{o['id']}", on_click=undo, args=(o["id"],))