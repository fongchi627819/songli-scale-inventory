import sqlite3
import os
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st
from google_sheets_store import GoogleSheetsStore, SheetsStoreError, TABLES as SHEET_TABLES

BASE = Path(__file__).parent
DB = BASE / "inventory.db"
TAX = 0.05
st.set_page_config(page_title="松利磅秤進銷存", page_icon="⚖️", layout="wide")
try:
    SHEETS_API_URL = os.getenv("SHEETS_API_URL") or st.secrets.get("SHEETS_API_URL", "")
    SHEETS_API_TOKEN = os.getenv("SHEETS_API_TOKEN") or st.secrets.get("SHEETS_API_TOKEN", "")
    CLOUD_MODE = bool(st.secrets.get("CLOUD_MODE", False))
except Exception:
    SHEETS_API_URL = os.getenv("SHEETS_API_URL", "")
    SHEETS_API_TOKEN = os.getenv("SHEETS_API_TOKEN", "")
    CLOUD_MODE = False
SHEETS_MODE = bool(SHEETS_API_URL and SHEETS_API_TOKEN)
if CLOUD_MODE and not SHEETS_MODE:
    st.error("Google 試算表尚未連線。請在部署平台 Secrets 設定 SHEETS_API_URL 與 SHEETS_API_TOKEN。")
    st.stop()


class Database:
    def __init__(self, raw, sheet_store=None):
        self.raw = raw
        self.sheet_store = sheet_store
        self.lock = getattr(sheet_store, "lock", None)
        self.dirty = False
        self.dirty_tables = set()

    def __enter__(self):
        if self.lock is not None:
            self.lock.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            try:
                self.raw.__exit__(exc_type, exc, traceback)
            except sqlite3.ProgrammingError:
                if exc_type is None:
                    raise
            if self.sheet_store is not None:
                if exc_type is None and self.dirty:
                    try:
                        self.sheet_store.save(self.dirty_tables)
                    except SheetsStoreError as error:
                        try:
                            self.sheet_store.refresh(force=True)
                        except SheetsStoreError:
                            pass
                        st.error(str(error))
                        st.stop()
            else:
                self.raw.close()
        finally:
            if self.lock is not None:
                self.lock.release()

    def execute(self, sql, params=()):
        if self.sheet_store is not None and sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            self.dirty = True
            words = sql.strip().split()
            operation = words[0].upper()
            if operation == "UPDATE" and len(words) > 1:
                table = words[1]
            elif operation in ("INSERT", "REPLACE") and len(words) > 2 and words[1].upper() == "INTO":
                table = words[2]
            elif operation == "DELETE" and len(words) > 2 and words[1].upper() == "FROM":
                table = words[2]
            else:
                table = ""
            table = table.strip('`"[]').split("(", 1)[0].lower()
            if table in SHEET_TABLES:
                self.dirty_tables.add(table)
        return self.raw.execute(sql, params)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)


def connect():
    if SHEETS_MODE:
        store = st.session_state.get("_google_sheets_store")
        if store is None or getattr(store, "connection_version", 0) < GoogleSheetsStore.CONNECTION_VERSION:
            store = GoogleSheetsStore(SHEETS_API_URL, SHEETS_API_TOKEN)
            st.session_state["_google_sheets_store"] = store
        return Database(store.db, store)
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return Database(db)


def init_db():
    with connect() as db:
        schema = """
        CREATE TABLE IF NOT EXISTS suppliers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, contact TEXT, phone TEXT, email TEXT, address TEXT, note TEXT, tax_id TEXT);
        CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, tax_id TEXT NOT NULL, contact TEXT, phone TEXT, email TEXT, address TEXT NOT NULL, note TEXT);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand TEXT, model TEXT, spec TEXT, note TEXT, UNIQUE(brand,model,spec));
        CREATE TABLE IF NOT EXISTS units(id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id), sn TEXT UNIQUE, status TEXT NOT NULL CHECK(status IN ('庫存中','已售出')), purchase_date TEXT, supplier_id INTEGER REFERENCES suppliers(id), cost_net REAL, cost_tax REAL, cost_gross REAL, sale_date TEXT, customer TEXT, sale_net REAL, sale_tax REAL, sale_gross REAL);
        CREATE TABLE IF NOT EXISTS movements(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, at TEXT NOT NULL, product_id INTEGER NOT NULL REFERENCES products(id), unit_id INTEGER REFERENCES units(id), supplier_id INTEGER REFERENCES suppliers(id), party TEXT, net REAL, tax REAL, gross REAL, note TEXT);
        CREATE TABLE IF NOT EXISTS prices(id INTEGER PRIMARY KEY, at TEXT NOT NULL, product_id INTEGER NOT NULL REFERENCES products(id), supplier_id INTEGER REFERENCES suppliers(id), unit_id INTEGER REFERENCES units(id), kind TEXT NOT NULL, net REAL NOT NULL, tax REAL NOT NULL, gross REAL NOT NULL);
        """
        db.executescript(schema)
        migrate_supplier_schema(db)
        migrate_customer_schema(db)
        migrate_product_spec_uniqueness(db)
        migrate_unit_serials(db)
    if SHEETS_MODE:
        with connect() as db:
            db.sheet_store.refresh()


def migrate_product_spec_uniqueness(db):
    """Replace the old brand/model key with a brand/model/spec key."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='products'"
    ).fetchone()
    create_sql = (row[0] or "") if row else ""
    if "UNIQUE(brand,model)" not in create_sql.replace(" ", ""):
        return

    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db.raw:
            db.execute(
                "CREATE TABLE products_new("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand TEXT, model TEXT, "
                "spec TEXT, note TEXT, UNIQUE(brand,model,spec))"
            )
            db.execute(
                "INSERT INTO products_new(id,name,brand,model,spec,note) "
                "SELECT id,name,brand,model,spec,note FROM products"
            )
            db.execute("DROP TABLE products")
            db.execute("ALTER TABLE products_new RENAME TO products")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def migrate_supplier_schema(db):
    """Keep suppliers as one record per company and add the tax ID field."""
    columns = {item[1] for item in db.execute("PRAGMA table_info(suppliers)")}
    if "tax_id" not in columns:
        db.execute("ALTER TABLE suppliers ADD COLUMN tax_id TEXT")
    db.execute("DROP INDEX IF EXISTS suppliers_company_address_unique")


def migrate_customer_schema(db):
    """Enforce unique addresses by tax ID, or by name when no tax ID is given."""
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS customers_taxid_address_partial_unique "
        "ON customers(TRIM(tax_id), TRIM(address)) WHERE TRIM(tax_id) <> ''"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS customers_name_address_no_taxid_unique "
        "ON customers(TRIM(name), TRIM(address)) WHERE TRIM(tax_id) = ''"
    )
    db.execute("DROP INDEX IF EXISTS customers_taxid_address_unique")


def migrate_unit_serials(db):
    """Allow stock units without serial numbers and preserve existing IDs."""
    columns = db.execute("PRAGMA table_info(units)").fetchall()
    serial_column = next((column for column in columns if column[1] == "sn"), None)
    if serial_column is None or not serial_column[3]:
        return

    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db.raw:
            db.execute(
                "CREATE TABLE units_new("
                "id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id), "
                "sn TEXT UNIQUE, status TEXT NOT NULL CHECK(status IN ('庫存中','已售出')), "
                "purchase_date TEXT, supplier_id INTEGER REFERENCES suppliers(id), cost_net REAL, "
                "cost_tax REAL, cost_gross REAL, sale_date TEXT, customer TEXT, sale_net REAL, "
                "sale_tax REAL, sale_gross REAL)"
            )
            db.execute(
                "INSERT INTO units_new(id,product_id,sn,status,purchase_date,supplier_id,"
                "cost_net,cost_tax,cost_gross,sale_date,customer,sale_net,sale_tax,sale_gross) "
                "SELECT id,product_id,sn,status,purchase_date,supplier_id,cost_net,cost_tax,"
                "cost_gross,sale_date,customer,sale_net,sale_tax,sale_gross FROM units"
            )
            db.execute("DROP TABLE units")
            db.execute("ALTER TABLE units_new RENAME TO units")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def read(sql, args=()):
    with connect() as db:
        cursor = db.execute(sql, args)
        columns = [item[0] for item in cursor.description]
        return pd.DataFrame(cursor.fetchall(), columns=columns)


def insert_id(db, sql, params=()):
    return db.execute(sql, params).lastrowid


DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)


def options(df, label):
    return {label(row): int(row.id) for row in df.itertuples()}


def company_label(row):
    def value(item):
        return "" if pd.isna(item) else str(item).strip()

    return company_display(value(row.name), value(row.tax_id), value(row.address), value(row.contact))


def company_display(name, tax_id, address, contact=""):
    label = str(name).strip()
    tax_id = str(tax_id).strip()
    address = str(address).strip()
    contact = str(contact).strip()
    if tax_id:
        label += f"｜統編 {tax_id}"
    if address:
        label += f"｜{address}"
    if contact:
        label += f"｜聯絡人 {contact}"
    return label


def serial_display(value):
    return "無序號" if pd.isna(value) or not str(value).strip() else str(value).strip()


def money(net, tax_mode):
    net = round(float(net), 2)
    tax = round(net * TAX, 2) if tax_mode == "未稅" else round(net - net / (1 + TAX), 2)
    gross = round(net + tax, 2) if tax_mode == "未稅" else round(net, 2)
    if tax_mode == "含稅":
        net = round(gross - tax, 2)
    return net, tax, gross


try:
    init_db()
except SheetsStoreError as error:
    st.error(f"Google 試算表連線失敗：{error}")
    st.stop()
st.title("⚖️ 松利磅秤進銷存")
st.caption("Google 試算表共用儲存" if SHEETS_MODE else "本機 SQLite 儲存｜資料保存在專案資料夾 inventory.db")
st.sidebar.divider()
dark_mode = st.sidebar.toggle("夜間模式", value=False, key="dark_mode")
display_mode = st.sidebar.radio("資料顯示", ["一般", "進階"], horizontal=True, key="display_mode")
advanced = display_mode == "進階"
if dark_mode:
    st.markdown("""
    <style>
    :root { color-scheme: dark; }
    .stApp, [data-testid="stHeader"] { background: #111827; color: #f3f4f6; }
    [data-testid="stSidebar"] { background: #0b1220; }
    [data-testid="stMarkdownContainer"], [data-testid="stMetricLabel"], [data-testid="stMetricValue"] { color: #f3f4f6; }
    [data-baseweb="input"] > div, [data-baseweb="select"] > div, textarea,
    [data-testid="stNumberInput"] input { background: #1f2937; color: #f9fafb; }
    [data-testid="stDataFrame"] { background: #111827; }
    </style>
    """, unsafe_allow_html=True)
page = st.sidebar.radio("功能選單", ["總覽與庫存", "商品管理", "廠商資料", "客戶資料", "進貨登錄", "出貨登錄", "價格歷史", "資料備份"])

products = read("SELECT * FROM products ORDER BY name,model")
suppliers = read("SELECT * FROM suppliers ORDER BY name")
customers = read("SELECT * FROM customers ORDER BY name,tax_id,address")

if page == "總覽與庫存":
    stock = read("SELECT p.id,p.name,p.brand,p.model,p.spec,COUNT(u.id) stock FROM products p JOIN units u ON u.product_id=p.id AND u.status='庫存中' GROUP BY p.id,p.name,p.brand,p.model,p.spec ORDER BY p.name,p.model")
    units = read("SELECT u.sn,p.name,p.brand,p.model,p.spec,u.status,u.purchase_date,s.name supplier,u.cost_gross,u.sale_gross,ROUND(CAST(u.cost_gross*1.4 AS NUMERIC),2) sales_amount FROM units u JOIN products p ON p.id=u.product_id LEFT JOIN suppliers s ON s.id=u.supplier_id WHERE u.status='庫存中' ORDER BY u.purchase_date DESC,u.id DESC")
    sold_units = read("SELECT u.sn,p.name,p.brand,p.model,p.spec,u.status,u.purchase_date,s.name supplier,u.cost_gross,u.sale_gross,u.sale_date,u.customer FROM units u JOIN products p ON p.id=u.product_id LEFT JOIN suppliers s ON s.id=u.supplier_id WHERE u.status='已售出' ORDER BY u.sale_date DESC,u.id DESC")
    a,b,c=st.columns(3); a.metric("商品規格",len(products)); b.metric("庫存台數",int(stock.stock.sum()) if len(stock) else 0); c.metric("已售出台數",len(sold_units))
    query=st.text_input("搜尋商品／型號／廠牌／S/N", key="search")
    if query:
        mask=units.astype(str).apply(lambda col: col.str.contains(query,case=False,na=False)).any(axis=1); units=units[mask]
        sold_mask=sold_units.astype(str).apply(lambda col: col.str.contains(query,case=False,na=False)).any(axis=1); sold_units=sold_units[sold_mask]
    st.subheader("商品庫存")
    st.caption("只列出目前有庫存的商品型號。已售出設備不會出現在這份商品庫存清單。")
    st.dataframe(stock.rename(columns={"name":"品名","brand":"廠牌","model":"型號","spec":"規格","stock":"庫存台數"}),use_container_width=True,hide_index=True)
    st.subheader("庫存中設備（依進貨日期由新到舊）")
    if advanced:
        units = units.drop(columns=["sale_gross", "sales_amount"]).rename(columns={"cost_gross":"含稅進貨成本"})
    else:
        units = units.drop(columns=["cost_gross", "sale_gross"]).rename(columns={"sales_amount":"銷售金額／建議售價（含稅）"})
    st.dataframe(units.rename(columns={"sn":"S/N","name":"品名／分類","brand":"廠牌","model":"型號","spec":"秤量／感量","status":"狀態","purchase_date":"進貨日期","supplier":"廠商","sale_date":"出貨日期","customer":"客戶"}),use_container_width=True,hide_index=True)
    st.subheader("已售出設備（依出貨日期由新到舊）")
    if advanced:
        sold_units = sold_units.drop(columns=["sale_gross"]).rename(columns={"cost_gross":"含稅進貨成本"})
    else:
        sold_units = sold_units.drop(columns=["cost_gross"]).rename(columns={"sale_gross":"銷售金額"})
    st.dataframe(sold_units.rename(columns={"sn":"S/N","name":"品名／分類","brand":"廠牌","model":"型號","spec":"秤量／感量","status":"狀態","purchase_date":"進貨日期","supplier":"廠商","sale_date":"出貨日期","customer":"客戶"}),use_container_width=True,hide_index=True)

elif page == "商品管理":
    st.subheader("新增庫存商品（一筆代表一台設備）")
    st.caption("填入設備資料、S/N 與進貨價格後，這台設備會立即出現在總覽庫存。同一廠牌與型號可建立多種規格。")
    with st.form("stock_item"):
        name=st.text_input("品名／分類 *",placeholder="例如：計重秤",key="new_stock_name")
        brand=st.text_input("廠牌",placeholder="例如：A&D",key="new_stock_brand")
        model=st.text_input("型號",key="new_stock_model")
        spec=st.text_input("規格（秤量／感量）",placeholder="例如：30 kg / 1 g",key="new_stock_spec")
        sn=st.text_input("S/N 序號（零件可留白）",key="new_stock_sn")
        supplier_names=["未指定"]+[company_label(row) for row in suppliers.itertuples()]
        supplier_name=st.selectbox("進貨廠商（選填）",supplier_names)
        purchase_date=st.date_input("進貨日期",date.today(),key="stock_purchase_date")
        price=st.number_input("進貨價格",min_value=0.0,step=100.0,key="stock_purchase_price")
        price_mode=st.radio("輸入價格為",["未稅","含稅"],horizontal=True,key="stock_price_mode")
        note=st.text_area("備註",key="new_stock_note")
        cost_net,cost_tax,cost_gross=money(price,price_mode)
        st.caption(f"未稅 ${cost_net:,.2f} + 稅額 ${cost_tax:,.2f} = 含稅進貨 ${cost_gross:,.2f}")
        if st.form_submit_button("新增這台庫存"):
            if not name.strip():
                st.error("請填寫品名／分類")
            else:
                try:
                    supplier_ids=options(suppliers,company_label)
                    supplier_id=None if supplier_name=="未指定" else supplier_ids[supplier_name]
                    with connect() as db:
                        found=db.execute("SELECT id FROM products WHERE COALESCE(brand,'')=? AND COALESCE(model,'')=? AND COALESCE(spec,'')=?",(brand.strip(),model.strip(),spec.strip())).fetchone()
                        if found:
                            product_id=int(found["id"])
                            db.execute("UPDATE products SET name=?,brand=?,model=?,spec=?,note=? WHERE id=?",(name.strip(),brand.strip(),model.strip(),spec.strip(),note,product_id))
                        else:
                            product_id=insert_id(db,"INSERT INTO products(name,brand,model,spec,note) VALUES(?,?,?,?,?)",(name.strip(),brand.strip(),model.strip(),spec.strip(),note))
                        serial=sn.strip() or None
                        unit_id=insert_id(db,"INSERT INTO units(product_id,sn,status,purchase_date,supplier_id,cost_net,cost_tax,cost_gross) VALUES(?,?,'庫存中',?,?,?,?,?)",(product_id,serial,purchase_date.isoformat(),supplier_id,cost_net,cost_tax,cost_gross))
                        party=supplier_name if supplier_id is not None else "未指定"
                        db.execute("INSERT INTO movements(kind,at,product_id,unit_id,supplier_id,party,net,tax,gross,note) VALUES('進貨',?,?,?,?,?,?,?,?,?)",(purchase_date.isoformat(),product_id,unit_id,supplier_id,party,cost_net,cost_tax,cost_gross,note))
                        db.execute("INSERT INTO prices(at,product_id,supplier_id,unit_id,kind,net,tax,gross) VALUES(?,?,?,?,'進貨',?,?,?)",(purchase_date.isoformat(),product_id,supplier_id,unit_id,cost_net,cost_tax,cost_gross))
                    st.success("已新增庫存商品，總覽庫存已更新。")
                    st.rerun()
                except DB_INTEGRITY_ERRORS:
                    st.error("這組 S/N 已存在，請確認序號沒有重複。")
    st.subheader("目前庫存商品")
    inventory=read("SELECT p.name,p.brand,p.model,p.spec,u.sn,u.status,u.cost_gross,ROUND(CAST(u.cost_gross*1.4 AS NUMERIC),2) sales_amount FROM units u JOIN products p ON p.id=u.product_id WHERE u.status='庫存中' ORDER BY p.name,u.id DESC")
    if advanced:
        show=inventory.drop(columns=["sales_amount"]).rename(columns={"cost_gross":"含稅進貨成本"})
    else:
        show=inventory.drop(columns=["cost_gross"]).rename(columns={"sales_amount":"銷售金額／建議售價（含稅）"})
    st.dataframe(show.rename(columns={"name":"品名／分類","brand":"廠牌","model":"型號","spec":"秤量／感量","sn":"S/N","status":"狀態"}),use_container_width=True,hide_index=True)

elif page == "廠商資料":
    st.subheader("新增進貨廠商")
    with st.form("supplier"):
        name=st.text_input("廠商名稱 *"); tax_id=st.text_input("統一編號"); contact=st.text_input("聯絡人"); phone=st.text_input("電話"); email=st.text_input("Email"); address=st.text_input("廠商地址"); note=st.text_area("備註")
        if st.form_submit_button("新增廠商"):
            if not name.strip(): st.error("請填寫廠商名稱")
            else:
                created=False
                with connect() as db:
                    exists=db.execute("SELECT 1 FROM suppliers WHERE name=?",(name.strip(),)).fetchone()
                    if exists:
                        st.error("這個廠商名稱已存在")
                    else:
                        db.execute("INSERT INTO suppliers(name,contact,phone,email,address,note,tax_id) VALUES(?,?,?,?,?,?,?)",(name.strip(),contact.strip(),phone.strip(),email.strip(),address.strip(),note.strip(),tax_id.strip()))
                        created=True
                if created:
                    st.success("廠商資料已新增"); st.rerun()
    if len(suppliers):
        st.dataframe(suppliers.rename(columns={"name":"廠商","tax_id":"統一編號","contact":"聯絡人","phone":"電話","email":"Email","address":"地址","note":"備註"})[["廠商","統一編號","聯絡人","電話","Email","地址","備註"]],use_container_width=True,hide_index=True)
    else:
        st.info("尚無廠商")

elif page == "客戶資料":
    st.subheader("新增客戶公司／分公司地址")
    st.caption("同一公司可建立多個分公司地址；統一編號可留白，沒有統編的客戶以公司抬頭與地址辨識。")
    with st.form("customer"):
        name=st.text_input("客戶公司抬頭 *"); tax_id=st.text_input("統一編號（選填）"); contact=st.text_input("聯絡人"); phone=st.text_input("電話"); email=st.text_input("Email"); address=st.text_input("出貨地址 *"); note=st.text_area("備註")
        if st.form_submit_button("新增客戶／分公司"):
            if not name.strip() or not address.strip():
                st.error("請填寫公司抬頭與出貨地址")
            else:
                created=False
                validation_error=None
                with connect() as db:
                    existing=db.execute("SELECT name FROM customers WHERE TRIM(tax_id)=? LIMIT 1",(tax_id.strip(),)).fetchone() if tax_id.strip() else None
                    if existing and existing["name"].strip()!=name.strip():
                        validation_error="這個統一編號已使用其他公司抬頭，請確認資料"
                    else:
                        try:
                            if tax_id.strip():
                                duplicate=db.execute("SELECT 1 FROM customers WHERE TRIM(tax_id)=? AND TRIM(address)=? LIMIT 1",(tax_id.strip(),address.strip())).fetchone()
                            else:
                                duplicate=db.execute("SELECT 1 FROM customers WHERE TRIM(tax_id)='' AND TRIM(name)=? AND TRIM(address)=? LIMIT 1",(name.strip(),address.strip())).fetchone()
                            if duplicate:
                                validation_error="這個客戶已登錄相同出貨地址"
                            else:
                                db.execute("INSERT INTO customers(name,tax_id,contact,phone,email,address,note) VALUES(?,?,?,?,?,?,?)",(name.strip(),tax_id.strip(),contact.strip(),phone.strip(),email.strip(),address.strip(),note.strip()))
                                created=True
                        except DB_INTEGRITY_ERRORS:
                            validation_error="這個客戶已登錄相同出貨地址"
                if validation_error:
                    st.error(validation_error)
                elif created:
                    st.success("客戶分公司資料已新增"); st.rerun()
    if len(customers):
        customer_view=customers
        customer_query=st.text_input("搜尋客戶抬頭／統編／聯絡人／地址")
        if customer_query:
            customer_mask=customers.astype(str).apply(lambda column: column.str.contains(customer_query,case=False,na=False)).any(axis=1)
            customer_view=customers[customer_mask]
        st.dataframe(customer_view.rename(columns={"name":"公司抬頭","tax_id":"統一編號","contact":"聯絡人","phone":"電話","email":"Email","address":"出貨地址","note":"備註"})[["公司抬頭","統一編號","聯絡人","電話","Email","出貨地址","備註"]],use_container_width=True,hide_index=True)
    else:
        st.info("尚無客戶資料")

elif page == "進貨登錄":
    st.subheader("登錄進貨（可輸入序號或零件數量）")
    if not len(products) or not len(suppliers): st.info("請先建立商品型號與廠商")
    else:
        po=options(products,lambda r: f"{r.name}｜{r.brand or ''} {r.model or ''}"); so=options(suppliers,company_label)
        with st.form("purchase"):
            pid=st.selectbox("商品",list(po),key="buy_p"); sid=st.selectbox("廠商",list(so),key="buy_s"); at=st.date_input("進貨日期",date.today()); sns=st.text_area("S/N 序號（每行一台；零件可留白）",placeholder="有序號時每行輸入一組；無序號時留白",key="purchase_sns"); no_serial_qty=st.number_input("無序號數量（S/N 留白時使用）",min_value=1,value=1,step=1); price=st.number_input("單台進貨價",min_value=0.0,step=100.0); mode=st.radio("輸入價格為",["未稅","含稅"],horizontal=True); note=st.text_input("備註")
            net,tax,gross=money(price,mode); st.caption(f"單台未稅 ${net:,.2f} + 稅額 ${tax:,.2f} = 含稅 ${gross:,.2f}")
            if st.form_submit_button("確認進貨"):
                snlist=list(dict.fromkeys(x.strip() for x in sns.splitlines() if x.strip()))
                purchase_serials=snlist if snlist else [None]*int(no_serial_qty)
                try:
                    supplier_row=suppliers.loc[suppliers.id==so[sid]].iloc[0]
                    party=company_label(supplier_row)
                    with connect() as db:
                        for serial in purchase_serials:
                            uid=insert_id(db,"INSERT INTO units(product_id,sn,status,purchase_date,supplier_id,cost_net,cost_tax,cost_gross) VALUES(?,?,'庫存中',?,?,?,?,?)",(po[pid],serial,at.isoformat(),so[sid],net,tax,gross))
                            db.execute("INSERT INTO movements(kind,at,product_id,unit_id,supplier_id,party,net,tax,gross,note) VALUES('進貨',?,?,?,?,?,?,?,?,?)",(at.isoformat(),po[pid],uid,so[sid],party,net,tax,gross,note))
                            db.execute("INSERT INTO prices(at,product_id,supplier_id,unit_id,kind,net,tax,gross) VALUES(?,?,?,?,?,?,?,?)",(at.isoformat(),po[pid],so[sid],uid,'進貨',net,tax,gross))
                    st.success(f"已登錄 {len(purchase_serials)} 件"); st.rerun()
                except DB_INTEGRITY_ERRORS: st.error("S/N 重複，請檢查序號是否已登錄")

elif page == "出貨登錄":
    available=read("SELECT u.id,u.product_id,u.sn,p.name,p.brand,p.model,p.spec,u.cost_gross FROM units u JOIN products p ON p.id=u.product_id WHERE u.status='庫存中' ORDER BY p.name,p.model,p.spec,u.sn")
    st.subheader("登錄出貨")
    if not len(available):
        st.info("目前沒有可出貨設備")
    else:
        choices=options(available,lambda r:f"{r.name}｜{r.brand or ''} {r.model or ''}｜規格 {r.spec or '未填'}｜S/N {serial_display(r.sn)}｜庫存#{r.id}")
        selected_devices=st.multiselect("選擇設備（可多選，一次出貨）",list(choices))
        customer_options={company_label(row): int(row.id) for row in customers.itertuples()}
        customer_options["新增客戶／分公司資料"] = None
        customer_options["只記錄客戶名稱（不新增客戶資料）"] = -1
        buyer=st.selectbox("出貨客戶／分公司地址",list(customer_options))
        buyer_type=customer_options[buyer]
        if buyer_type is None:
            new_customer_name=st.text_input("客戶公司抬頭 *",key="sale_new_customer_name")
            new_customer_tax_id=st.text_input("統一編號（選填）",key="sale_new_customer_tax_id")
            new_customer_contact=st.text_input("聯絡人",key="sale_new_customer_contact")
            new_customer_phone=st.text_input("電話",key="sale_new_customer_phone")
            new_customer_email=st.text_input("Email",key="sale_new_customer_email")
            new_customer_address=st.text_input("分公司出貨地址 *",key="sale_new_customer_address")
        elif buyer_type == -1:
            manual_customer=st.text_input("客戶名稱")

        with st.form("sale"):
            at=st.date_input("出貨日期",date.today())
            mode=st.radio("出貨價格／發票方式",["未稅","含稅","不開發票"],horizontal=True)
            if mode == "不開發票":
                st.caption("輸入金額會直接作為成交金額，稅額記為 $0。")
            if selected_devices:
                st.caption("每台設備可分別輸入售價；同一次送出的設備共用客戶、日期與備註。")
            sale_prices={}
            for label in selected_devices:
                unit_id=choices[label]
                price=st.number_input(f"售價｜{label}",min_value=0.0,step=100.0,key=f"sale_price_{unit_id}")
                sale_prices[unit_id]=money(price,mode)
            note=st.text_input("備註")
            if st.form_submit_button("確認出貨"):
                if not selected_devices:
                    st.error("請至少選擇一台設備")
                elif buyer_type == -1 and not manual_customer.strip():
                    st.error("請填寫客戶名稱")
                elif buyer_type is None and (not new_customer_name.strip() or not new_customer_address.strip()):
                    st.error("請填寫客戶公司抬頭與分公司出貨地址")
                else:
                    customer=buyer if isinstance(buyer_type,int) else manual_customer.strip() if buyer_type == -1 else ""
                    validation_error=None
                    try:
                        with connect() as db:
                            if buyer_type is None:
                                existing_name=db.execute("SELECT name FROM customers WHERE TRIM(tax_id)=? LIMIT 1",(new_customer_tax_id.strip(),)).fetchone() if new_customer_tax_id.strip() else None
                                if existing_name and existing_name["name"].strip()!=new_customer_name.strip():
                                    validation_error="這個統一編號已使用其他公司抬頭，請確認資料。"
                                else:
                                    if new_customer_tax_id.strip():
                                        existing_branch=db.execute("SELECT id FROM customers WHERE TRIM(tax_id)=? AND TRIM(address)=? LIMIT 1",(new_customer_tax_id.strip(),new_customer_address.strip())).fetchone()
                                    else:
                                        existing_branch=db.execute("SELECT id FROM customers WHERE TRIM(tax_id)='' AND TRIM(name)=? AND TRIM(address)=? LIMIT 1",(new_customer_name.strip(),new_customer_address.strip())).fetchone()
                                    if existing_branch:
                                        validation_error="這個分公司地址已存在，請改選現有客戶資料。"
                                    else:
                                        db.execute("INSERT INTO customers(name,tax_id,contact,phone,email,address,note) VALUES(?,?,?,?,?,?,?)",(new_customer_name.strip(),new_customer_tax_id.strip(),new_customer_contact.strip(),new_customer_phone.strip(),new_customer_email.strip(),new_customer_address.strip(),note.strip()))
                                        customer=company_display(new_customer_name,new_customer_tax_id,new_customer_address,new_customer_contact)

                            if validation_error is None:
                                for label in selected_devices:
                                    unit_id=choices[label]
                                    row=available[available.id==unit_id].iloc[0]
                                    net,tax,gross=sale_prices[unit_id]
                                    updated=db.execute("UPDATE units SET status='已售出',sale_date=?,customer=?,sale_net=?,sale_tax=?,sale_gross=? WHERE id=? AND status='庫存中'",(at.isoformat(),customer,net,tax,gross,unit_id)).rowcount
                                    if not updated:
                                        raise sqlite3.IntegrityError("設備已不在庫存中")
                                    db.execute("INSERT INTO movements(kind,at,product_id,unit_id,party,net,tax,gross,note) VALUES('出貨',?,?,?,?,?,?,?,?)",(at.isoformat(),int(row['product_id']),unit_id,customer,net,tax,gross,note))
                                    db.execute("INSERT INTO prices(at,product_id,unit_id,kind,net,tax,gross) VALUES(?,?,?,?,?,?,?)",(at.isoformat(),int(row['product_id']),unit_id,f"出貨（{mode}）",net,tax,gross))
                        if validation_error:
                            st.error(validation_error)
                        else:
                            st.success(f"已一次登錄 {len(selected_devices)} 台出貨"); st.rerun()
                    except DB_INTEGRITY_ERRORS:
                        st.error("出貨資料未完成，請重新整理庫存後再試一次")

    sold=read("SELECT u.id,u.sn,u.customer,u.sale_date,p.name,p.brand,p.model,p.spec FROM units u JOIN products p ON p.id=u.product_id WHERE u.status='已售出' ORDER BY u.sale_date DESC,u.id DESC")
    if len(sold):
        st.subheader("已出貨設備")
        sold_display=sold.rename(columns={"sn":"S/N","customer":"客戶／分公司","sale_date":"出貨日期","name":"品名","brand":"廠牌","model":"型號","spec":"規格"})
        st.dataframe(sold_display[["出貨日期","客戶／分公司","品名","廠牌","型號","規格","S/N"]],use_container_width=True,hide_index=True)
        st.subheader("取消錯誤出貨並恢復庫存")
        sold_choices=options(sold,lambda r:f"{r.sale_date or ''}｜{r.customer or '未記錄客戶'}｜{r.name} {r.brand or ''} {r.model or ''}｜S/N {serial_display(r.sn)}｜庫存#{r.id}")
        st.caption("取消會移除所選設備的出貨與售價紀錄，並將設備恢復為庫存中；之後可重新登錄正確客戶或售價。")
        with st.form("cancel_sale"):
            cancel_labels=st.multiselect("選取要取消的出貨設備",list(sold_choices))
            if st.form_submit_button("取消選取的出貨"):
                cancel_ids=[sold_choices[label] for label in cancel_labels]
                if not cancel_ids:
                    st.error("請先選取要取消的出貨設備")
                else:
                    with connect() as db:
                        for unit_id in cancel_ids:
                            db.execute("DELETE FROM movements WHERE kind='出貨' AND unit_id=?",(unit_id,))
                            db.execute("DELETE FROM prices WHERE kind LIKE '出貨%' AND unit_id=?",(unit_id,))
                            db.execute("UPDATE units SET status='庫存中',sale_date=NULL,customer=NULL,sale_net=NULL,sale_tax=NULL,sale_gross=NULL WHERE id=? AND status='已售出'",(unit_id,))
                    st.success(f"已取消 {len(cancel_ids)} 台出貨並恢復庫存"); st.rerun()

elif page == "價格歷史":
    history=read("SELECT pr.at,p.name,p.brand,p.model,pr.kind,s.name supplier,u.sn,pr.net,pr.tax,pr.gross FROM prices pr JOIN products p ON p.id=pr.product_id LEFT JOIN suppliers s ON s.id=pr.supplier_id LEFT JOIN units u ON u.id=pr.unit_id ORDER BY pr.id DESC")
    if not advanced:
        history=history[history.kind.astype(str).str.startswith("出貨")] if len(history) else history
    if len(history):
        st.dataframe(history.rename(columns={"at":"日期","name":"品名","brand":"廠牌","model":"型號","kind":"類型","supplier":"廠商","sn":"S/N","net":"未稅金額","tax":"稅額","gross":"含稅金額"}),use_container_width=True,hide_index=True)
        if advanced:
            st.subheader("推薦售價（以最近一筆進貨含稅成本 × 1.4）")
            for p in products.itertuples():
                cost=read("SELECT cost_gross FROM units WHERE product_id=? AND cost_gross IS NOT NULL ORDER BY id DESC LIMIT 1",(int(p.id),))
                if len(cost):
                    gross=round(float(cost.iloc[0,0])*1.4,2); net=round(gross/1.05,2); tax=round(gross-net,2)
                    st.write(f"**{p.name}｜{p.brand or ''} {p.model or ''}**：未稅 ${net:,.2f} + 5% 稅額 ${tax:,.2f} = 含稅 ${gross:,.2f}")
    else:
        st.info("一般模式顯示出貨金額；切換至進階模式可查看進貨成本與價格歷史。" if not advanced else "尚無價格資料")

else:
    st.subheader("CSV 資料備份")
    st.write("分別下載商品、廠商、客戶、單台庫存、進出貨紀錄及價格歷史。請定期備份至其他磁碟或雲端硬碟。")
    exports={"商品.csv":"SELECT * FROM products","廠商.csv":"SELECT * FROM suppliers","客戶.csv":"SELECT * FROM customers","單台庫存.csv":"SELECT u.*,p.name 品名,p.brand 廠牌,p.model 型號,s.name 廠商 FROM units u JOIN products p ON p.id=u.product_id LEFT JOIN suppliers s ON s.id=u.supplier_id","進出貨紀錄.csv":"SELECT m.*,p.name 品名,p.model 型號,s.name 廠商 FROM movements m JOIN products p ON p.id=m.product_id LEFT JOIN suppliers s ON s.id=m.supplier_id","價格歷史.csv":"SELECT pr.*,p.name 品名,p.model 型號,s.name 廠商,u.sn S_N FROM prices pr JOIN products p ON p.id=pr.product_id LEFT JOIN suppliers s ON s.id=pr.supplier_id LEFT JOIN units u ON u.id=pr.unit_id"}
    for filename,sql in exports.items():
        data=read(sql).to_csv(index=False).encode("utf-8-sig")
        st.download_button(f"下載 {filename}",data,file_name=filename,mime="text/csv",key=filename)
    st.caption(f"資料庫檔案：{DB}")
