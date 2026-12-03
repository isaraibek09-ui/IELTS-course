"""BandLab account routes. No password or session secret is stored in plaintext."""
import os, re, secrets, hashlib, hmac, json, time, threading
from http.cookies import SimpleCookie
from datetime import datetime, timedelta, timezone
DB_URL=os.getenv("DATABASE_URL","")
try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:
    psycopg=None
lock=threading.Lock()
initialized=False
attempts={}
def db():
    global initialized
    if not DB_URL or psycopg is None:
        raise RuntimeError("Account database not configured")
    c=psycopg.connect(DB_URL,connect_timeout=5)
    if not initialized:
        with lock:
            if not initialized:
                with c.cursor() as q:
                    q.execute("CREATE TABLE IF NOT EXISTS bandlab_users (id BIGSERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL, password_hash TEXT NOT NULL, progress JSONB, created_at TIMESTAMPTZ DEFAULT NOW())")
                    q.execute("CREATE TABLE IF NOT EXISTS bandlab_sessions (token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES bandlab_users(id) ON DELETE CASCADE, expires_at TIMESTAMPTZ NOT NULL)")
                c.commit()
                initialized=True
    return c
def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()
def password_hash(password,salt=None):
    salt=salt or secrets.token_hex(16)
    return salt+":"+hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),600000).hex()
def cookie_token(h):
    try:
        c=SimpleCookie();c.load(h.headers.get("Cookie",""))
        t=c.get("bandlab_session")
        return t.value if t and re.fullmatch(r"[A-Za-z0-9_-]{40,100}",t.value) else ""
    except Exception:return ""
def user_for(c,h):
    token=cookie_token(h)
    if not token:return None
    with c.cursor() as q:
        q.execute("SELECT u.id,u.username,u.name,u.progress FROM bandlab_sessions s JOIN bandlab_users u ON s.user_id=u.id WHERE s.token_hash=%s AND s.expires_at>NOW()", (digest(token),))
        return q.fetchone()
def public(u):
    return {"username":u[1],"name":u[2]}
def make_session(c,h,user_id):
    token=secrets.token_urlsafe(32)
    with c.cursor() as q:
        if cookie_token(h):q.execute("DELETE FROM bandlab_sessions WHERE token_hash=%s",(digest(cookie_token(h)),))
        q.execute("DELETE FROM bandlab_sessions WHERE expires_at<NOW()")
        q.execute("INSERT INTO bandlab_sessions VALUES (%s,%s,%s)",(digest(token),user_id,datetime.now(timezone.utc)+timedelta(days=14)))
    return "bandlab_session="+token+"; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=1209600"
def allowed(h):
    ip=h.headers.get("X-Forwarded-For",h.client_address[0]).split(",")[-1].strip()
    now=time.monotonic()
    with lock:
        for k,v in list(attempts.items()):
            if now-v[0]>600: attempts.pop(k,None)
        start,n=attempts.get(ip,(now,0))
        if n>=20:return False
        attempts[ip]=(start,n+1)
        return True
def get_account(h):
    if not DB_URL or psycopg is None:return h.send_data(200,{"available":False,"user":None})
    try:
        with db() as c:
            u=user_for(c,h)
            return h.send_data(200,{"available":True,"user":public(u) if u else None,"progress":u[3] if u else None})
    except Exception:return h.send_data(503,{"error":"Account storage temporarily unavailable"})
def post_account(h):
    action=h.path.rsplit("/",1)[-1]
    if action not in ("register","login","logout","save","rename"):
        return h.send_data(404,{"error":"Not found"})
    if not DB_URL or psycopg is None:return h.send_data(503,{"error":"Account database not connected yet"})
    if action in ("register","login") and not allowed(h):return h.send_data(429,{"error":"Too many attempts. Try again later."})
    try:
        n=int(h.headers.get("Content-Length","0"))
        if not 0<n<=500000:return h.send_data(413,{"error":"Request too large"})
        data=json.loads(h.rfile.read(n))
        if not isinstance(data,dict):raise ValueError()
        with db() as c:
            if action in ("register","login"):
                username=data.get("username","").strip().lower()
                password=data.get("password","")
                if not isinstance(password,str) or not re.fullmatch(r"[a-z0-9_.-]{3,32}",username) or not 8<=len(password)<=128:
                    return h.send_data(400,{"error":"Login: 3-32 Latin letters/digits/._-; password: 8-128 characters."})
                if action=="register":
                    name=data.get("name","").strip()
                    if not 1<=len(name)<=80:return h.send_data(400,{"error":"Enter a display name (1-80 characters)."})
                    with c.cursor() as q:
                        q.execute("INSERT INTO bandlab_users(username,name,password_hash) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id,username,name,progress",(username,name,password_hash(password)))
                        u=q.fetchone()
                    if not u:return h.send_data(409,{"error":"Username is already taken"})
                else:
                    with c.cursor() as q:
                        q.execute("SELECT id,username,name,progress,password_hash FROM bandlab_users WHERE username=%s",(username,))
                        u=q.fetchone()
                    stored=u[4] if u else "0"*32+":"+"0"*64
                    candidate=password_hash(password,stored.split(":")[0])
                    if not hmac.compare_digest(stored,candidate) or not u:return h.send_data(401,{"error":"Invalid username or password"})
                cookie=make_session(c,h,u[0]);c.commit()
                return h.send_data(200,{"user":public(u),"progress":u[3]},headers={"Set-Cookie":cookie})
            if action=="logout":
                with c.cursor() as q:q.execute("DELETE FROM bandlab_sessions WHERE token_hash=%s",(digest(cookie_token(h)),))
                c.commit()
                return h.send_data(200,{"ok":True},headers={"Set-Cookie":"bandlab_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"})
            u=user_for(c,h)
            if not u:return h.send_data(401,{"error":"Sign in first"})
            if action=="rename":
                name=data.get("name","").strip()
                if not 1<=len(name)<=80:return h.send_data(400,{"error":"Enter a name (1-80 characters)."})
                with c.cursor() as q:q.execute("UPDATE bandlab_users SET name=%s WHERE id=%s",(name,u[0]))
                c.commit();return h.send_data(200,{"user":{"username":u[1],"name":name}})
            progress=data.get("progress")
            if not isinstance(progress,dict) or progress.get("version")!=1 or not isinstance(progress.get("profile"),dict):
                return h.send_data(400,{"error":"Invalid progress"})
            with c.cursor() as q:q.execute("UPDATE bandlab_users SET progress=%s WHERE id=%s",(Jsonb(progress),u[0]))
            c.commit();return h.send_data(200,{"ok":True})
    except (TypeError,ValueError,AttributeError,KeyError):return h.send_data(400,{"error":"Invalid request"})
    except Exception:return h.send_data(503,{"error":"Account storage temporarily unavailable"})
