import os, re, uuid, sqlite3, secrets, hashlib
from pathlib import Path
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Header, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

ROOT=Path(__file__).resolve().parent
DB_PATH=Path(os.getenv('DB_PATH', str(ROOT/'hazardstudio.sqlite3')))
UPLOAD_DIR=ROOT/'uploads'; RECEIPT_DIR=ROOT/'receipts'
UPLOAD_DIR.mkdir(exist_ok=True); RECEIPT_DIR.mkdir(exist_ok=True)
ADMIN_SECRET=os.getenv('ADMIN_SECRET','').strip()
OWNER_ID=int(os.getenv('OWNER_ID','0') or 0)
app=FastAPI(title='Hazard Studio', version='2.0.0')

def now(): return datetime.now(timezone.utc)
def iso(): return now().isoformat()
def db():
    c=sqlite3.connect(DB_PATH, timeout=30); c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA journal_mode=WAL'); return c

def init_db():
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,description TEXT NOT NULL DEFAULT '',price INTEGER NOT NULL CHECK(price>=0),file TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,username TEXT,product_id INTEGER NOT NULL,price INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',receipt_file TEXT,created_at TEXT NOT NULL,reviewed_at TEXT,reviewed_by INTEGER,FOREIGN KEY(product_id) REFERENCES products(id));
        CREATE TABLE IF NOT EXISTS grants(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,order_id TEXT UNIQUE,expires_at TEXT,created_at TEXT NOT NULL,created_by INTEGER,UNIQUE(user_id,product_id),FOREIGN KEY(product_id) REFERENCES products(id));
        CREATE TABLE IF NOT EXISTS link_codes(code TEXT PRIMARY KEY,user_id INTEGER NOT NULL,expires_at TEXT NOT NULL,used INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS web_sessions(token_hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL,expires_at TEXT NOT NULL,created_at TEXT NOT NULL);
        ''')
        cols={row['name'] for row in c.execute('PRAGMA table_info(products)').fetchall()}
        if 'description' not in cols: c.execute("ALTER TABLE products ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        if 'price' not in cols: c.execute('ALTER TABLE products ADD COLUMN price INTEGER NOT NULL DEFAULT 120')
        if 'active' not in cols: c.execute('ALTER TABLE products ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
init_db()

def require_admin(token):
    if not ADMIN_SECRET or ADMIN_SECRET=='CHANGE_ME' or not secrets.compare_digest(token or '',ADMIN_SECRET): raise HTTPException(401,'Неверный ключ администратора')
def current_user(token):
    if not token: raise HTTPException(401,'Сначала привяжите Telegram')
    h=hashlib.sha256(token.encode()).hexdigest()
    with db() as c: r=c.execute('SELECT user_id,expires_at FROM web_sessions WHERE token_hash=?',(h,)).fetchone()
    if not r or now()>=datetime.fromisoformat(r['expires_at']): raise HTTPException(401,'Сессия истекла. Создайте новый код в боте')
    return int(r['user_id'])
def clean_filename(name): return Path(name or 'file.bin').name
async def save_upload(file:UploadFile, folder:Path, limit=50*1024*1024):
    suffix=Path(clean_filename(file.filename)).suffix[:12]
    name=uuid.uuid4().hex+suffix; target=folder/name; total=0
    try:
        with target.open('wb') as out:
            while True:
                chunk=await file.read(1024*1024)
                if not chunk: break
                total+=len(chunk)
                if total>limit: raise HTTPException(413,'Файл слишком большой')
                out.write(chunk)
        if total==0: raise HTTPException(400,'Пустой файл')
        return name
    except Exception:
        target.unlink(missing_ok=True); raise

class LinkPayload(BaseModel): code:str=Field(min_length=4,max_length=12)
class ManualGrant(BaseModel): user_id:int; product_id:int; permanent:bool=True; days:int=Field(default=0,ge=0,le=36500)
class ProductUpdate(BaseModel): name:str=Field(min_length=1,max_length=100); description:str|None=None; price:int=Field(ge=0,le=10000000)

@app.get('/',response_class=HTMLResponse)
def home():
    p=ROOT/'index.html'
    if not p.exists(): raise HTTPException(404,'index.html отсутствует')
    return p.read_text(encoding='utf-8')
@app.get('/health')
def health(): return {'status':'ok','service':'hazard-studio'}
@app.get('/api/products')
def public_products():
    with db() as c: rows=c.execute('SELECT id,name,description,price FROM products WHERE active=1 ORDER BY id DESC').fetchall()
    return [dict(x) for x in rows]
@app.post('/api/link')
def link(payload:LinkPayload):
    code=payload.code.strip().upper()
    with db() as c:
        r=c.execute('SELECT * FROM link_codes WHERE code=? AND used=0',(code,)).fetchone()
        if not r or now()>=datetime.fromisoformat(r['expires_at']): raise HTTPException(400,'Код неверный или истёк. Получите новый в боте через /link')
        token=secrets.token_urlsafe(40); h=hashlib.sha256(token.encode()).hexdigest()
        c.execute('UPDATE link_codes SET used=1 WHERE code=?',(code,))
        c.execute('INSERT INTO web_sessions(token_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)',(h,r['user_id'],(now()+timedelta(days=30)).isoformat(),iso()))
    return {'token':token,'user_id':r['user_id']}
@app.get('/api/me')
def me(authorization:str|None=Header(default=None)):
    uid=current_user(authorization.replace('Bearer ','',1) if authorization else None)
    with db() as c: grants=c.execute('SELECT p.id,p.name,p.description,g.expires_at FROM grants g JOIN products p ON p.id=g.product_id WHERE g.user_id=? AND p.active=1 ORDER BY p.id DESC',(uid,)).fetchall()
    return {'user_id':uid,'products':[dict(x) for x in grants]}
@app.get('/api/my-products')
def my_products(authorization:str|None=Header(default=None)):
    uid=current_user(authorization.replace('Bearer ','',1) if authorization else None)
    with db() as c: rows=c.execute('SELECT p.id,p.name,p.description,g.expires_at,p.file FROM grants g JOIN products p ON p.id=g.product_id WHERE g.user_id=? AND p.active=1',(uid,)).fetchall()
    return [{'id':r['id'],'name':r['name'],'description':r['description'],'expires_at':r['expires_at'],'download_url':f"/api/download/{r['id']}"} for r in rows]
@app.get('/api/download/{product_id}')
def download(product_id:int,authorization:str|None=Header(default=None)):
    uid=current_user(authorization.replace('Bearer ','',1) if authorization else None)
    with db() as c:
        r=c.execute('SELECT p.name,p.file,g.expires_at FROM grants g JOIN products p ON p.id=g.product_id WHERE g.user_id=? AND p.id=? AND p.active=1',(uid,product_id)).fetchone()
    if not r: raise HTTPException(403,'У этого Telegram-аккаунта нет доступа к товару')
    if r['expires_at'] and now()>=datetime.fromisoformat(r['expires_at']): raise HTTPException(403,'Срок доступа истёк')
    path=UPLOAD_DIR/r['file']
    if not path.is_file(): raise HTTPException(404,'Файл товара не найден')
    return FileResponse(path,filename=path.name)
@app.post('/api/order')
def create_order(payload:dict):
    try: uid=int(payload.get('user_id')); pid=int(payload.get('product_id'))
    except Exception: raise HTTPException(400,'Неверные данные заказа')
    username=str(payload.get('username') or '')[:64]
    with db() as c:
        p=c.execute('SELECT id,price FROM products WHERE id=? AND active=1',(pid,)).fetchone()
        if not p: raise HTTPException(404,'Товар не найден')
        exists=c.execute('SELECT id FROM grants WHERE user_id=? AND product_id=?',(uid,pid)).fetchone()
        if exists: raise HTTPException(409,'У вас уже есть доступ к этому товару')
        oid=uuid.uuid4().hex[:16]
        c.execute('INSERT INTO orders(id,user_id,username,product_id,price,status,created_at) VALUES(?,?,?,?,?,?,?)',(oid,uid,username,pid,p['price'],'pending',iso()))
    return {'order_id':oid,'price':p['price']}
@app.post('/api/order/{order_id}/receipt')
async def upload_receipt(order_id:str,user_id:int=Form(...),file:UploadFile=File(...)):
    with db() as c: r=c.execute('SELECT * FROM orders WHERE id=?',(order_id,)).fetchone()
    if not r or r['user_id']!=user_id: raise HTTPException(404,'Заказ не найден')
    if r['status']!='pending': raise HTTPException(409,'Заявка уже обработана')
    if not (file.content_type or '').startswith(('image/','application/pdf')): raise HTTPException(400,'Пришлите изображение или PDF-чек')
    saved=await save_upload(file,RECEIPT_DIR,15*1024*1024)
    with db() as c: c.execute('UPDATE orders SET receipt_file=? WHERE id=? AND status=\'pending\'',(saved,order_id))
    return {'ok':True}
@app.get('/api/admin/orders')
def admin_orders(x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    with db() as c: rows=c.execute('SELECT o.*,p.name product_name FROM orders o JOIN products p ON p.id=o.product_id ORDER BY o.created_at DESC LIMIT 200').fetchall()
    return [dict(x) for x in rows]
@app.get('/api/admin/receipt/{order_id}')
def admin_receipt(order_id:str,x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    with db() as c: r=c.execute('SELECT receipt_file FROM orders WHERE id=?',(order_id,)).fetchone()
    if not r or not r['receipt_file']: raise HTTPException(404,'Чек не найден')
    p=RECEIPT_DIR/r['receipt_file']
    if not p.is_file(): raise HTTPException(404,'Файл чека отсутствует')
    return FileResponse(p,filename=p.name)
@app.post('/api/admin/orders/{order_id}/review')
def review_order(order_id:str,payload:dict,x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token); action=payload.get('action'); admin_id=int(payload.get('admin_id') or 0)
    if action not in ('approve','reject'): raise HTTPException(400,'Неизвестное действие')
    with db() as c:
        o=c.execute('SELECT * FROM orders WHERE id=?',(order_id,)).fetchone()
        if not o: raise HTTPException(404,'Заказ не найден')
        if o['status']!='pending': return {'ok':True,'status':o['status'],'user_id':o['user_id'],'product_id':o['product_id'],'message':'Заказ уже обработан'}
        if action=='approve':
            if not o['receipt_file']: raise HTTPException(400,'Сначала дождитесь загрузки чека')
            c.execute('INSERT INTO grants(user_id,product_id,order_id,expires_at,created_at,created_by) VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,product_id) DO NOTHING',(o['user_id'],o['product_id'],order_id,None,iso(),admin_id))
            c.execute('UPDATE orders SET status=\'approved\',reviewed_at=?,reviewed_by=? WHERE id=?',(iso(),admin_id,order_id))
        else: c.execute('UPDATE orders SET status=\'rejected\',reviewed_at=?,reviewed_by=? WHERE id=?',(iso(),admin_id,order_id))
    return {'ok':True,'status':'approved' if action=='approve' else 'rejected','user_id':o['user_id'],'product_id':o['product_id']}
@app.post('/api/admin/products')
async def add_product(name:str=Form(...),description:str=Form(''),price:int=Form(...),file:UploadFile=File(...),x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    if not name.strip() or price<0 or price>10000000: raise HTTPException(400,'Проверьте название и цену')
    saved=await save_upload(file,UPLOAD_DIR,50*1024*1024)
    with db() as c: cur=c.execute('INSERT INTO products(name,description,price,file,created_at) VALUES(?,?,?,?,?)',(name.strip()[:100],description.strip()[:1000],price,saved,iso())); pid=cur.lastrowid
    return {'ok':True,'id':pid}
@app.get('/api/admin/products')
def admin_products(x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    with db() as c: rows=c.execute('SELECT id,name,description,price,active,created_at FROM products ORDER BY id DESC').fetchall()
    return [dict(x) for x in rows]
@app.put('/api/admin/products/{pid}')
def update_product(pid:int,payload:ProductUpdate,x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    with db() as c:
        cur=c.execute('UPDATE products SET name=?,description=COALESCE(?,description),price=? WHERE id=?',(payload.name.strip(),payload.description.strip()[:1000] if payload.description is not None else None,payload.price,pid))
        if not cur.rowcount: raise HTTPException(404,'Товар не найден')
    return {'ok':True}
@app.delete('/api/admin/products/{pid}')
def delete_product(pid:int,x_admin_token:str|None=Header(default=None)):
    require_admin(x_admin_token)
    with db() as c: c.execute('UPDATE products SET active=0 WHERE id=?',(pid,))
    return {'ok':True}
@app.post('/api/admin/grant')
def manual_grant(payload:ManualGrant,x_admin_token:str|None=Header(default=None),x_owner_id:str|None=Header(default=None)):
    require_admin(x_admin_token)
    if not OWNER_ID or str(OWNER_ID)!=(x_owner_id or ''): raise HTTPException(403,'Только владелец может выдавать бессрочный доступ')
    expiry=None if payload.permanent or payload.days==0 else (now()+timedelta(days=payload.days)).isoformat()
    with db() as c:
        if not c.execute('SELECT id FROM products WHERE id=?',(payload.product_id,)).fetchone(): raise HTTPException(404,'Товар не найден')
        c.execute('INSERT INTO grants(user_id,product_id,expires_at,created_at,created_by) VALUES(?,?,?,?,?) ON CONFLICT(user_id,product_id) DO UPDATE SET expires_at=excluded.expires_at,created_at=excluded.created_at,created_by=excluded.created_by',(payload.user_id,payload.product_id,expiry,iso(),0))
    return {'ok':True,'expires_at':expiry}
@app.post('/api/bot/link-code')
def bot_link_code(payload:dict,x_admin_token:str|None=Header(default=None)):
    if not ADMIN_SECRET or ADMIN_SECRET=='CHANGE_ME' or not secrets.compare_digest(x_admin_token or '',ADMIN_SECRET): raise HTTPException(401,'Unauthorized')
    uid=int(payload.get('user_id') or 0)
    if uid<=0: raise HTTPException(400,'Bad user ID')
    code=secrets.token_hex(3).upper()
    with db() as c:
        c.execute('DELETE FROM link_codes WHERE expires_at<? OR used=1',(iso(),))
        c.execute('INSERT INTO link_codes(code,user_id,expires_at) VALUES(?,?,?)',(code,uid,(now()+timedelta(minutes=10)).isoformat()))
    return {'code':code,'expires_in':600}
