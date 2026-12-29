import os, re, glob, json, shutil, hashlib, subprocess, threading, queue, secrets, base64
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, UploadFile, File, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse, Response
import httpx
import jwt

DATA = "/data"
USER = os.environ.get("APP_USER", "admin")
PASS = os.environ.get("APP_PASS", "")
KEY = os.environ.get("OPENAI_API_KEY", "")
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TENANT_ID = os.environ.get("TENANT_ID", "").strip()
CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
JWKS_URL = f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys" if TENANT_ID else ""
_JWKS_CLIENT = None
_JWKS_LOCK = threading.Lock()

ENV = dict(os.environ, OMP_THREAD_LIMIT="1")
LOCK = threading.RLock()
Q = queue.Queue()
ART = re.compile(r'^\s*art[ií1l]culo\s+(\d{1,4})\s*[\.\:\-º°]', re.I)
ID = re.compile(r'^[0-9a-f]{16}$')
app = FastAPI()


def _get_jwks_client():
    global _JWKS_CLIENT
    if not JWKS_URL:
        return None
    if _JWKS_CLIENT is None:
        with _JWKS_LOCK:
            if _JWKS_CLIENT is None:
                _JWKS_CLIENT = jwt.PyJWKClient(JWKS_URL)
    return _JWKS_CLIENT


def _verify_entra_bearer(auth_header: str):
    if not TENANT_ID or not CLIENT_ID:
        return None
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header.split(" ", 1)[1].strip()
    try:
        client = _get_jwks_client()
        signing_key = client.get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=CLIENT_ID,
            issuer=f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
        )
    except Exception:
        return None



@app.get("/logo-vq.png")
def logo_vq():
    return FileResponse("/app/logo-vq.png", media_type="image/png")

@app.get("/api/auth-config")
def auth_config():
    return {"tenantId": TENANT_ID, "clientId": CLIENT_ID}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.middleware("http")
async def auth(request: Request, call_next):
    path = request.url.path
    if path in ("/health", "/", "/api/auth-config", "/favicon.ico") or path.endswith(".png"):
        return await call_next(request)
    if TENANT_ID and CLIENT_ID:
        claims = _verify_entra_bearer(request.headers.get("authorization", ""))
        if not claims:
            return JSONResponse({"error": "no autorizado (Entra ID)"}, status_code=401)
        request.state.user = claims
        return await call_next(request)

    ok = False
    h = request.headers.get("authorization", "")
    if h.lower().startswith("basic "):
        try:
            u, _, p = base64.b64decode(h[6:]).decode().partition(":")
            ok = secrets.compare_digest(u, USER) and secrets.compare_digest(p, PASS)
        except Exception:
            pass
    if not PASS or not ok:
        return JSONResponse({"error": "no autorizado"}, status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="acuerdos"'})
    return await call_next(request)


def dp(i, *a):
    return os.path.join(DATA, i, *a)


def getmeta(i):
    try:
        with open(dp(i, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def setmeta(i, **kw):
    with LOCK:
        m = getmeta(i) or {}
        m.update(kw)
        with open(dp(i, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False)


def cargar(i):
    if not ID.match(i):
        raise HTTPException(400, "id invalido")
    try:
        with open(dp(i, "articulos.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        raise HTTPException(404, "documento no listo")


def gs(pdf, dev, dpi, out):
    r = subprocess.run(["gs", "-q", "-dNOPAUSE", "-dBATCH", f"-sDEVICE={dev}",
                        f"-r{dpi}", f"-sOutputFile={out}", pdf],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise Exception(r.stderr[-400:])


def tsv_a_texto(tsv):
    lineas, cur, key, confs = [], None, None, []
    for r in tsv.splitlines()[1:]:
        c = r.split("\t", 11)
        if len(c) < 12 or c[0] != "5" or not c[11].strip():
            continue
        k = (c[2], c[3], c[4])
        if k != key:
            if cur is not None:
                lineas.append(" ".join(cur))
                if k[:2] != key[:2]:
                    lineas.append("")
            cur, key = [], k
        cur.append(c[11].strip())
        confs.append(float(c[10]))
    if cur:
        lineas.append(" ".join(cur))
    return "\n".join(lineas), (sum(confs) / len(confs) if confs else 0.0)


def procesar(i):
    d, pdf, pg = dp(i), dp(i, "in.pdf"), dp(i, "pages")
    os.makedirs(pg, exist_ok=True)
    setmeta(i, fase="convirtiendo", hecho=0, total=0, error="")
    gs(pdf, "pnggray", 300, f"{d}/ocr-%04d.png")
    gs(pdf, "jpeg", 110, f"{pg}/pg-%04d.jpg")
    files = sorted(glob.glob(f"{d}/ocr-*.png"))
    setmeta(i, fase="leyendo", total=len(files))

    def leer(a):
        n, p = a
        out = subprocess.run(["tesseract", p, "stdout", "-l", "spa", "--psm", "3", "tsv"],
                             capture_output=True, text=True, env=ENV).stdout
        texto, conf = tsv_a_texto(out)
        os.remove(p)
        with LOCK:
            setmeta(i, hecho=(getmeta(i) or {}).get("hecho", 0) + 1)
        return n + 1, texto, conf

    with ThreadPoolExecutor(max_workers=3) as ex:
        paginas = list(ex.map(leer, enumerate(files)))

    arts, actual = [], None
    for pn, texto, _ in paginas:
        for linea in texto.splitlines():
            m = ART.match(linea)
            if m:
                actual = {"num": m.group(1), "pagina_ini": pn, "pagina_fin": pn, "texto": ""}
                arts.append(actual)
            if actual is not None:
                actual["texto"] += linea + "\n"
                actual["pagina_fin"] = pn
    with open(dp(i, "articulos.json"), "w", encoding="utf-8") as f:
        json.dump(arts, f, ensure_ascii=False)
    nums = sorted({int(a["num"]) for a in arts})
    saltos = [n for n in range(nums[0], nums[-1] + 1) if n not in set(nums)] if nums else []
    baja = [pn for pn, _, c in paginas if c < 75]
    setmeta(i, fase="listo", articulos=len(arts), saltos=saltos[:50], baja_confianza=baja)
    try:
        os.remove(pdf)
    except Exception:
        pass


def worker():
    while True:
        i = Q.get()
        try:
            procesar(i)
        except Exception as e:
            setmeta(i, fase="error", error=str(e)[:400])


threading.Thread(target=worker, daemon=True).start()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse("/app/index.html")


@app.post("/api/ingest")
def ingest(file: UploadFile = File(...)):
    data = file.file.read()
    i = hashlib.sha256(data).hexdigest()[:16]
    m = getmeta(i)
    if m and m.get("fase") != "error":
        return {"id": i, "repetido": True}
    os.makedirs(dp(i), exist_ok=True)
    with open(dp(i, "in.pdf"), "wb") as f:
        f.write(data)
    setmeta(i, nombre=file.filename, fase="en cola", hecho=0, total=0, error="")
    Q.put(i)
    return {"id": i, "repetido": False}


@app.get("/api/docs")
def docs():
    out = []
    for i in sorted(os.listdir(DATA)) if os.path.isdir(DATA) else []:
        m = getmeta(i)
        if m:
            out.append({"id": i, **m})
    return out


@app.get("/api/indice/{i}")
def indice(i: str):
    return [{"num": a["num"], "paginas": f'{a["pagina_ini"]}-{a["pagina_fin"]}',
             "inicio": " ".join(a["texto"].split())[:100]} for a in cargar(i)]


@app.get("/api/pagina/{i}/{n}")
def pagina(i: str, n: int):
    if not ID.match(i):
        raise HTTPException(400, "id invalido")
    p = dp(i, "pages", f"pg-{n:04d}.jpg")
    if not os.path.exists(p):
        raise HTTPException(404, "no existe")
    return FileResponse(p, media_type="image/jpeg")


SYS = ("Recibes el PEDIDO de un contador y el ÍNDICE de un acuerdo municipal (número: primeras palabras "
       "de cada artículo). Responde SOLO un JSON {\"articulos\": [números]} con los números de TODOS los "
       "artículos relevantes al pedido, incluidos los que desarrollan tarifas, bases, plazos, "
       "sanciones y parágrafos del tema. Si dudas, inclúyelo. No escribas texto de artículos.")


@app.post("/api/consulta")
async def consulta(req: Request):
    b = await req.json()
    i, pedido = str(b.get("doc_id", "")), str(b.get("pedido", "")).strip()
    arts = cargar(i)
    if not pedido:
        raise HTTPException(400, "falta el pedido")
    if not KEY:
        raise HTTPException(500, "falta OPENAI_API_KEY")
    indice_txt = "\n".join(f'{a["num"]}: {" ".join(a["texto"].split())[:90]}' for a in arts)
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post("https://api.openai.com/v1/chat/completions",
                         headers={"Authorization": f"Bearer {KEY}"},
                         json={"model": MODEL, "temperature": 0,
                               "response_format": {"type": "json_object"},
                               "messages": [{"role": "system", "content": SYS},
                                            {"role": "user", "content": f"PEDIDO:\n{pedido}\n\nÍNDICE:\n{indice_txt}"}]})
    if r.status_code != 200:
        raise HTTPException(502, f"OpenAI: {r.text[:200]}")
    try:
        nums = [str(x) for x in json.loads(r.json()["choices"][0]["message"]["content"])["articulos"]]
    except Exception:
        raise HTTPException(502, "respuesta del modelo no valida")
    baja = set((getmeta(i) or {}).get("baja_confianza", []))
    sel = [a for a in arts if a["num"] in nums]
    return {"articulos": [{"num": a["num"], "pagina_ini": a["pagina_ini"], "pagina_fin": a["pagina_fin"],
                           "texto": a["texto"],
                           "baja_confianza": [p for p in range(a["pagina_ini"], a["pagina_fin"] + 1) if p in baja]}
                          for a in sel],
            "no_existen": [n for n in nums if n not in {a["num"] for a in arts}]}