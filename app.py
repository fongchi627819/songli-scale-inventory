import sqlite3
import hashlib
import os
from io import BytesIO
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st
import zxingcpp
from PIL import Image

BASE = Path(__file__).parent
DB = BASE / "inventory.db"
TAX = 0.05
st.set_page_config(page_title="松利磅秤進銷存", page_icon="⚖️", layout="wide")
try:
    DATABASE_URL = os.getenv("DATABASE_URL") or st.secrets.get("DATABASE_URL", "")
    CLOUD_MODE = bool(st.secrets.get("CLOUD_MODE", False))
except Exception:
    DATABASE_URL = os.getenv("DATABASE_URL", "")
    CLOUD_MODE = False
REMOTE_DB = bool(DATABASE_URL)
if REMOTE_DB:
    import psycopg
    from psycopg.rows import dict_row
if CLOUD_MODE and not REMOTE_DB:
    st.error("雲端共用資料庫尚未設定。請先在部署平台的 Secrets 加入 DATABASE_URL。")
    st.stop()


class Database:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.raw.__exit__(exc_type, exc, traceback)
        self.raw.close()

    def execute(self, sql, params=()):
        if REMOTE_DB:
            sql = sql.replace("?", "%s")
        return self.raw.execute(sql, params)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)


def connect():
    if REMOTE_DB:
        return Database(psycopg.connect(DATABASE_URL, row_factory=dict_row))
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return Database(db)


def init_db():
    with connect() as db:
        if REMOTE_DB:
            schema = """
            CREATE TABLE IF NOT EXISTS suppliers(id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, contact TEXT, phone TEXT, email TEXT, address TEXT, note TEXT);
            CREATE TABLE IF NOT EXISTS products(id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, brand TEXT, model TEXT, spec TEXT, note TEXT, UNIQUE(brand,model));
            CREATE TABLE IF NOT EXISTS units(id BIGSERIAL PRIMARY KEY, product_id BIGINT NOT NULL REFERENCES products(id), sn TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK(status IN ('庫存中','已售出')), purchase_date TEXT, supplier_id BIGINT REFERENCES suppliers(id), cost_net DOUBLE PRECISION, cost_tax DOUBLE PRECISION, cost_gross DOUBLE PRECISION, sale_date TEXT, customer TEXT, sale_net DOUBLE PRECISION, sale_tax DOUBLE PRECISION, sale_gross DOUBLE PRECISION);
            CREATE TABLE IF NOT EXISTS movements(id BIGSERIAL PRIMARY KEY, kind TEXT NOT NULL, at TEXT NOT NULL, product_id BIGINT NOT NULL REFERENCES products(id), unit_id BIGINT REFERENCES units(id), supplier_id BIGINT REFERENCES suppliers(id), party TEXT, net DOUBLE PRECISION, tax DOUBLE PRECISION, gross DOUBLE PRECISION, note TEXT);
            CREATE TABLE IF NOT EXISTS prices(id BIGSERIAL PRIMARY KEY, at TEXT NOT NULL, product_id BIGINT NOT NULL REFERENCES products(id), supplier_id BIGINT REFERENCES suppliers(id), unit_id BIGINT REFERENCES units(id), kind TEXT NOT NULL, net DOUBLE PRECISION NOT NULL, tax DOUBLE PRECISION NOT NULL, gross DOUBLE PRECISION NOT NULL);
            """
        else:
            schema = """
        CREATE TABLE IF NOT EXISTS suppliers(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, contact TEXT, phone TEXT, email TEXT, address TEXT, note TEXT);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL, brand TEXT, model TEXT, spec TEXT, note TEXT, UNIQUE(brand,model));
        CREATE TABLE IF NOT EXISTS units(id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id), sn TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK(status IN ('庫存中','已售出')), purchase_date TEXT, supplier_id INTEGER REFERENCES suppliers(id), cost_net REAL, cost_tax REAL, cost_gross REAL, sale_date TEXT, customer TEXT, sale_net REAL, sale_tax REAL, sale_gross REAL);
        CREATE TABLE IF NOT EXISTS movements(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, at TEXT NOT NULL, product_id INTEGER NOT NULL REFERENCES products(id), unit_id INTEGER REFERENCES units(id), supplier_id INTEGER REFERENCES suppliers(id), party TEXT, net REAL, tax REAL, gross REAL, note TEXT);
        CREATE TABLE IF NOT EXISTS prices(id INTEGER PRIMARY KEY, at TEXT NOT NULL, product_id INTEGER NOT NULL REFERENCES products(id), supplier_id INTEGER REFERENCES suppliers(id), unit_id INTEGER REFERENCES units(id), kind TEXT NOT NULL, net REAL NOT NULL, tax REAL NOT NULL, gross REAL NOT NULL);
            """
        db.executescript(schema)


def read(sql, args=()):
    with connect() as db:
        cursor = db.execute(sql, args)
        columns = [item.name if REMOTE_DB else item[0] for item in cursor.description]
        return pd.DataFrame(cursor.fetchall(), columns=columns)


def insert_id(db, sql, params=()):
    if REMOTE_DB:
        return db.execute(sql + " RETURNING id", params).fetchone()["id"]
    return db.execute(sql, params).lastrowid


DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
if REMOTE_DB:
    DB_INTEGRITY_ERRORS = (psycopg.IntegrityError,)


def options(df, label):
    return {label(row): int(row.id) for row in df.itertuples()}


def money(net, tax_mode):
    net = round(float(net), 2)
    tax = round(net * TAX, 2) if tax_mode == "未稅" else round(net - net / (1 + TAX), 2)
    gross = round(net + tax, 2) if tax_mode == "未稅" else round(net, 2)
    if tax_mode == "含稅":
        net = round(gross - tax, 2)
    return net, tax, gross


def add_barcode_scan(photo, value_key, hash_key, label, multiple=False):
    if not photo:
        return
    photo_bytes = photo.getvalue()
    photo_hash = hashlib.sha256(photo_bytes).hexdigest()
    if st.session_state.get(hash_key) == photo_hash:
        return
    st.session_state[hash_key] = photo_hash
    try:
        codes = [code.text.strip() for code in zxingcpp.read_barcodes(Image.open(BytesIO(photo_bytes))) if code.text.strip()]
        if not codes:
            st.warning(f"{label}沒有讀到條碼，請讓條碼完整入鏡、保持清晰後重新拍攝，或手動輸入。")
            return
        if multiple:
            existing = [line.strip() for line in st.session_state.get(value_key, "").splitlines() if line.strip()]
            st.session_state[value_key] = "\n".join(dict.fromkeys(existing + codes))
        else:
            st.session_state[value_key] = codes[0]
            if len(codes) > 1:
                st.info(f"照片中讀到多個條碼，已先填入第一個；其餘內容：{'、'.join(codes[1:])}")
        st.success(f"{label}已讀取：" + "、".join(codes))
    except Exception as exc:
        st.error(f"{label}讀取失敗，請重新拍攝或手動輸入。({exc})")


init_db()
st.title("⚖️ 松利磅秤進銷存")
st.caption("共用雲端資料庫" if REMOTE_DB else "本機 SQLite 儲存｜資料保存在專案資料夾 inventory.db")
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
page = st.sidebar.radio("功能選單", ["總覽與庫存", "商品管理", "廠商管理", "進貨登錄", "出貨登錄", "價格歷史", "資料備份"])

products = read("SELECT * FROM products ORDER BY name,model")
suppliers = read("SELECT * FROM suppliers ORDER BY name")

if page == "總覽與庫存":
    stock = read("SELECT p.id,p.name,p.brand,p.model,p.spec,COUNT(u.id) FILTER (WHERE u.status='庫存中') stock,COUNT(u.id) FILTER (WHERE u.status='已售出') sold FROM products p LEFT JOIN units u ON u.product_id=p.id GROUP BY p.id ORDER BY p.name")
    units = read("SELECT u.sn,p.name,p.brand,p.model,p.spec,u.status,u.purchase_date,s.name supplier,u.cost_gross,u.sale_gross,CASE WHEN u.sale_gross IS NOT NULL THEN u.sale_gross ELSE ROUND(CAST(u.cost_gross*1.4 AS NUMERIC),2) END sales_amount,u.sale_date,u.customer FROM units u JOIN products p ON p.id=u.product_id LEFT JOIN suppliers s ON s.id=u.supplier_id ORDER BY u.id DESC")
    a,b,c=st.columns(3); a.metric("商品型號",len(products)); b.metric("庫存台數",int(stock.stock.sum()) if len(stock) else 0); c.metric("已售出台數",int(stock.sold.sum()) if len(stock) else 0)
    query=st.text_input("搜尋商品／型號／廠牌／S/N", key="search")
    if query:
        mask=units.astype(str).apply(lambda col: col.str.contains(query,case=False,na=False)).any(axis=1); units=units[mask]
    st.subheader("商品庫存")
    st.dataframe(stock.rename(columns={"name":"品名","brand":"廠牌","model":"型號","spec":"規格","stock":"庫存中","sold":"已售出"}),use_container_width=True,hide_index=True)
    st.subheader("單台設備（僅庫存中／已售出）")
    if advanced:
        units = units.drop(columns=["sale_gross", "sales_amount"]).rename(columns={"cost_gross":"含稅進貨成本"})
    else:
        units = units.drop(columns=["cost_gross", "sale_gross"]).rename(columns={"sales_amount":"銷售金額／建議售價（含稅）"})
    st.dataframe(units.rename(columns={"sn":"S/N","name":"品名／分類","brand":"廠牌","model":"型號","spec":"秤量／感量","status":"狀態","purchase_date":"進貨日期","supplier":"廠商","sale_date":"出貨日期","customer":"客戶"}),use_container_width=True,hide_index=True)

elif page == "商品管理":
    st.subheader("新增庫存商品（一筆代表一台設備）")
    st.caption("填入設備資料、S/N 與進貨價格後，這台設備會立即出現在總覽庫存。相同廠牌與型號會歸在同一商品下。")
    c1,c2=st.columns(2)
    with c1:
        model_photo=st.camera_input("掃描型號條碼（選填）",key="new_stock_model_photo")
        add_barcode_scan(model_photo,"new_stock_model","new_stock_model_photo_hash","型號")
    with c2:
        serial_photo=st.camera_input("掃描 S/N 條碼（選填）",key="new_stock_serial_photo")
        add_barcode_scan(serial_photo,"new_stock_sn","new_stock_serial_photo_hash","S/N")
    with st.form("stock_item"):
        name=st.text_input("品名／分類 *",placeholder="例如：計重秤",key="new_stock_name")
        brand=st.text_input("廠牌",placeholder="例如：A&D",key="new_stock_brand")
        model=st.text_input("型號",key="new_stock_model")
        spec=st.text_input("規格（秤量／感量）",placeholder="例如：30 kg / 1 g",key="new_stock_spec")
        sn=st.text_input("S/N 序號 *",key="new_stock_sn")
        supplier_names=["未指定"]+[str(x) for x in suppliers.name.tolist()]
        supplier_name=st.selectbox("進貨廠商（選填）",supplier_names)
        purchase_date=st.date_input("進貨日期",date.today(),key="stock_purchase_date")
        price=st.number_input("進貨價格",min_value=0.0,step=100.0,key="stock_purchase_price")
        price_mode=st.radio("輸入價格為",["未稅","含稅"],horizontal=True,key="stock_price_mode")
        note=st.text_area("備註",key="new_stock_note")
        cost_net,cost_tax,cost_gross=money(price,price_mode)
        st.caption(f"未稅 ${cost_net:,.2f} + 稅額 ${cost_tax:,.2f} = 含稅進貨 ${cost_gross:,.2f}")
        if st.form_submit_button("新增這台庫存"):
            if not name.strip() or not sn.strip():
                st.error("請填寫品名／分類與 S/N 序號")
            else:
                try:
                    supplier_id=None if supplier_name=="未指定" else int(suppliers.loc[suppliers.name==supplier_name,"id"].iloc[0])
                    with connect() as db:
                        found=db.execute("SELECT id FROM products WHERE COALESCE(brand,'')=? AND COALESCE(model,'')=?",(brand.strip(),model.strip())).fetchone()
                        if found:
                            product_id=int(found["id"])
                            db.execute("UPDATE products SET name=?,brand=?,model=?,spec=?,note=? WHERE id=?",(name.strip(),brand.strip(),model.strip(),spec.strip(),note,product_id))
                        else:
                            product_id=insert_id(db,"INSERT INTO products(name,brand,model,spec,note) VALUES(?,?,?,?,?)",(name.strip(),brand.strip(),model.strip(),spec.strip(),note))
                        unit_id=insert_id(db,"INSERT INTO units(product_id,sn,status,purchase_date,supplier_id,cost_net,cost_tax,cost_gross) VALUES(?,?,'庫存中',?,?,?,?,?)",(product_id,sn.strip(),purchase_date.isoformat(),supplier_id,cost_net,cost_tax,cost_gross))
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

elif page == "廠商管理":
    st.subheader("新增廠商")
    with st.form("supplier"):
        name=st.text_input("廠商名稱 *"); contact=st.text_input("聯絡人"); phone=st.text_input("電話"); email=st.text_input("Email"); address=st.text_input("地址"); note=st.text_area("備註")
        if st.form_submit_button("新增廠商"):
            if not name.strip(): st.error("請填寫廠商名稱")
            else:
                try:
                    with connect() as db: db.execute("INSERT INTO suppliers(name,contact,phone,email,address,note) VALUES(?,?,?,?,?,?)",(name,contact,phone,email,address,note))
                    st.success("廠商已新增"); st.rerun()
                except DB_INTEGRITY_ERRORS: st.error("廠商名稱已存在")
    if len(suppliers):
        st.dataframe(suppliers.rename(columns={"name":"廠商","contact":"聯絡人","phone":"電話","email":"Email","address":"地址","note":"備註"})[["廠商","聯絡人","電話","Email","地址","備註"]],use_container_width=True,hide_index=True)
    else:
        st.info("尚無廠商")

elif page == "進貨登錄":
    st.subheader("登錄進貨（每台設備輸入一組 S/N）")
    if not len(products) or not len(suppliers): st.info("請先建立商品型號與廠商")
    else:
        po=options(products,lambda r: f"{r.name}｜{r.brand or ''} {r.model or ''}"); so=options(suppliers,lambda r:r.name)
        st.markdown("#### 📷 掃描設備條碼")
        st.caption("用手機或電腦相機拍下設備條碼；讀到的內容會加入 S/N 欄位。若條碼含有型號等資訊，請依實際內容自行選擇或補填商品資料。")
        scan_photo=st.camera_input("拍攝 S/N 條碼",key="purchase_barcode_photo")
        if scan_photo:
            photo_bytes=scan_photo.getvalue()
            photo_hash=hashlib.sha256(photo_bytes).hexdigest()
            if st.session_state.get("last_purchase_scan_hash") != photo_hash:
                st.session_state["last_purchase_scan_hash"]=photo_hash
                try:
                    decoded=[code.text.strip() for code in zxingcpp.read_barcodes(Image.open(BytesIO(photo_bytes))) if code.text.strip()]
                    if decoded:
                        existing=[line.strip() for line in st.session_state.get("purchase_sns","").splitlines() if line.strip()]
                        st.session_state["purchase_sns"]="\n".join(dict.fromkeys(existing+decoded))
                        st.success("已讀取條碼："+"、".join(decoded))
                    else:
                        st.warning("這張照片沒有讀到條碼。請讓條碼完整入鏡、保持清晰，再重新拍攝；也可以直接手動輸入 S/N。")
                except Exception as exc:
                    st.error(f"條碼讀取失敗，請重新拍攝或手動輸入 S/N。({exc})")
        with st.form("purchase"):
            pid=st.selectbox("商品",list(po),key="buy_p"); sid=st.selectbox("廠商",list(so),key="buy_s"); at=st.date_input("進貨日期",date.today()); sns=st.text_area("S/N 序號（每行一台）",placeholder="SN001\nSN002",key="purchase_sns"); price=st.number_input("單台進貨價",min_value=0.0,step=100.0); mode=st.radio("輸入價格為",["未稅","含稅"],horizontal=True); note=st.text_input("備註")
            net,tax,gross=money(price,mode); st.caption(f"單台未稅 ${net:,.2f} + 稅額 ${tax:,.2f} = 含稅 ${gross:,.2f}")
            if st.form_submit_button("確認進貨"):
                snlist=list(dict.fromkeys(x.strip() for x in sns.splitlines() if x.strip()))
                if not snlist: st.error("請至少輸入一台設備的 S/N")
                else:
                    try:
                        with connect() as db:
                            for sn in snlist:
                                uid=insert_id(db,"INSERT INTO units(product_id,sn,status,purchase_date,supplier_id,cost_net,cost_tax,cost_gross) VALUES(?,?,'庫存中',?,?,?,?,?)",(po[pid],sn,at.isoformat(),so[sid],net,tax,gross))
                                db.execute("INSERT INTO movements(kind,at,product_id,unit_id,supplier_id,party,net,tax,gross,note) VALUES('進貨',?,?,?,?,?,?,?,?,?)",(at.isoformat(),po[pid],uid,so[sid],suppliers.loc[suppliers.id==so[sid],'name'].iloc[0],net,tax,gross,note))
                                db.execute("INSERT INTO prices(at,product_id,supplier_id,unit_id,kind,net,tax,gross) VALUES(?,?,?,?,?,?,?,?)",(at.isoformat(),po[pid],so[sid],uid,'進貨',net,tax,gross))
                        st.success(f"已登錄 {len(snlist)} 台"); st.rerun()
                    except DB_INTEGRITY_ERRORS: st.error("S/N 重複，請檢查序號是否已登錄")

elif page == "出貨登錄":
    available=read("SELECT u.id,u.product_id,u.sn,p.name,p.brand,p.model,u.cost_gross FROM units u JOIN products p ON p.id=u.product_id WHERE u.status='庫存中' ORDER BY p.name,u.sn")
    st.subheader("登錄出貨")
    if not len(available): st.info("目前沒有可出貨設備")
    else:
        choices=options(available,lambda r:f"{r.name}｜{r.brand or ''} {r.model or ''}｜S/N {r.sn}")
        with st.form("sale"):
            chosen=st.selectbox("選擇設備",list(choices)); customer=st.text_input("客戶名稱"); at=st.date_input("出貨日期",date.today()); price=st.number_input("單台售價",min_value=0.0,step=100.0); mode=st.radio("輸入價格為",["未稅","含稅"],horizontal=True); note=st.text_input("備註")
            net,tax,gross=money(price,mode); st.caption(f"未稅 ${net:,.2f} + 稅額 ${tax:,.2f} = 含稅 ${gross:,.2f}")
            if st.form_submit_button("確認出貨"):
                if not customer.strip(): st.error("請填寫客戶名稱")
                else:
                    uid=choices[chosen]; row=available[available.id==uid].iloc[0]
                    with connect() as db:
                        db.execute("UPDATE units SET status='已售出',sale_date=?,customer=?,sale_net=?,sale_tax=?,sale_gross=? WHERE id=? AND status='庫存中'",(at.isoformat(),customer,net,tax,gross,uid))
                        db.execute("INSERT INTO movements(kind,at,product_id,unit_id,party,net,tax,gross,note) VALUES('出貨',?,?,?,?,?,?,?,?)",(at.isoformat(),int(row['product_id']),uid,customer,net,tax,gross,note))
                        db.execute("INSERT INTO prices(at,product_id,unit_id,kind,net,tax,gross) VALUES(?,?,?,'出貨',?,?,?)",(at.isoformat(),int(row['product_id']),uid,net,tax,gross))
                    st.success("已登錄出貨"); st.rerun()

elif page == "價格歷史":
    history=read("SELECT pr.at,p.name,p.brand,p.model,pr.kind,s.name supplier,u.sn,pr.net,pr.tax,pr.gross FROM prices pr JOIN products p ON p.id=pr.product_id LEFT JOIN suppliers s ON s.id=pr.supplier_id LEFT JOIN units u ON u.id=pr.unit_id ORDER BY pr.id DESC")
    if not advanced:
        history=history[history.kind=="出貨"] if len(history) else history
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
    st.write("分別下載商品、廠商、單台庫存、進出貨紀錄及價格歷史。請定期備份至其他磁碟或雲端硬碟。")
    exports={"商品.csv":"SELECT * FROM products","廠商.csv":"SELECT * FROM suppliers","單台庫存.csv":"SELECT u.*,p.name 品名,p.brand 廠牌,p.model 型號,s.name 廠商 FROM units u JOIN products p ON p.id=u.product_id LEFT JOIN suppliers s ON s.id=u.supplier_id","進出貨紀錄.csv":"SELECT m.*,p.name 品名,p.model 型號,s.name 廠商 FROM movements m JOIN products p ON p.id=m.product_id LEFT JOIN suppliers s ON s.id=m.supplier_id","價格歷史.csv":"SELECT pr.*,p.name 品名,p.model 型號,s.name 廠商,u.sn S_N FROM prices pr JOIN products p ON p.id=pr.product_id LEFT JOIN suppliers s ON s.id=pr.supplier_id LEFT JOIN units u ON u.id=pr.unit_id"}
    for filename,sql in exports.items():
        data=read(sql).to_csv(index=False).encode("utf-8-sig")
        st.download_button(f"下載 {filename}",data,file_name=filename,mime="text/csv",key=filename)
    st.caption(f"資料庫檔案：{DB}")
