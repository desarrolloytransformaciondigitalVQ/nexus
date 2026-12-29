import os, re, json, math, time, shutil, hashlib, subprocess, threading, queue, unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, UploadFile, File, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse, Response
import jwt

DATA = "/data"  # tmpfs: vive en memoria, no en el volumen
TTL = 60 * 60
MAX_MB, MAX_PAG = 50, 400
TENANT_ID = os.environ.get("TENANT_ID", "").strip()
CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
JWKS = jwt.PyJWKClient(f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys")
ENV = dict(os.environ, OMP_THREAD_LIMIT="1")
Q = queue.Queue()
ID = re.compile(r"^[0-9a-f]{16}$")
ART = re.compile(
    r"^\W{0,3}(?:art[ií1l]culo|art\.)\s*"
    r"(\d{1,4}(?:-\d+)?|(?:(?:vig[eé]simo|d[eé]cimo)\s*)?(?:primero|segundo|tercero|cuarto|quinto|"
    r"sexto|s[eé]ptimo|octavo|noveno)|vig[eé]simo|d[eé]cimo|[uú]nico)\s*[°ºo]?\s*[\.\:\-–—]", re.I)
PUBLICAS = {"/", "/health", "/api/auth-config", "/favicon.ico", "/logo-vq.png", "/app.js"}
app = FastAPI()


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path not in PUBLICAS:
        h = request.headers.get("authorization", "")
        try:
            token = h.split(" ", 1)[1]
            c = jwt.decode(token, JWKS.get_signing_key_from_jwt(token).key, algorithms=["RS256"],
                           audience=CLIENT_ID,
                           issuer=f"https://login.microsoftonline.com/{TENANT_ID}/v2.0")
            request.state.uid = c["oid"]
        except Exception:
            return JSONResponse({"error": "no autorizado"}, status_code=401)
    return await call_next(request)


def dp(i, *a):
    return os.path.join(DATA, i, *a)


def leer_json(i, nombre):
    try:
        with open(dp(i, nombre), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def guardar(i, nombre, obj):
    tmp = dp(i, nombre + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, dp(i, nombre))


def propio(i, request):
    m = leer_json(i, "meta.json") if ID.match(i) else None
    if not m or m["dueno"] != request.state.uid:
        raise HTTPException(404, "El documento venció o no existe, súbelo otra vez")
    return m


def run(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, env=ENV, check=True).stdout


def es_escaneada(pdf, n):
    for linea in run("pdfimages", "-list", "-f", str(n), "-l", str(n), pdf).splitlines()[2:]:
        c = linea.split()
        if len(c) > 4 and int(c[3]) >= 1000 and int(c[4]) >= 1000:
            return True
    return False


def ocr(pdf, n, d):
    base = f"{d}/ocr-{n}"
    run("pdftoppm", "-r", "300", "-gray", "-png", "-f", str(n), "-l", str(n), "-singlefile", pdf, base)
    png = base + ".png"
    run("convert", png, "-deskew", "40%", "-normalize", png)
    tsv = run("tesseract", png, "stdout", "-l", "spa", "--psm", "3", "tsv")
    os.remove(png)
    lineas, confs, clave = [], [], None
    for r in tsv.splitlines()[1:]:
        c = r.split("\t", 11)
        if len(c) < 12 or c[0] != "5" or not c[11].strip():
            continue
        k = (c[2], c[3], c[4])
        if k != clave:
            if clave and k[:2] != clave[:2]:
                lineas.append("")
            lineas.append(c[11])
            clave = k
        else:
            lineas[-1] += " " + c[11]
        confs.append(float(c[10]))
    return "\n".join(lineas), (sum(confs) / len(confs) if confs else 0)


def procesar(i):
    d, pdf = dp(i), dp(i, "in.pdf")
    m = leer_json(i, "meta.json")
    total = int(re.search(r"Pages:\s+(\d+)", run("pdfinfo", pdf)).group(1))
    if total > MAX_PAG:
        raise Exception(f"Máximo {MAX_PAG} páginas")
    m.update(fase="leyendo", total=total)
    guardar(i, "meta.json", m)
    candado = threading.Lock()

    def pagina_texto(n):
        texto = run("pdftotext", "-layout", "-f", str(n), "-l", str(n), pdf, "-")
        conf = 100
        if sum(ch.isalnum() for ch in texto) < 200 or es_escaneada(pdf, n):
            texto, conf = ocr(pdf, n, d)
        run("pdftoppm", "-r", "100", "-jpeg", "-f", str(n), "-l", str(n), "-singlefile", pdf, f"{d}/pg-{n}")
        with candado:
            m["hecho"] += 1
            guardar(i, "meta.json", m)
        return n, texto, conf

    with ThreadPoolExecutor(max_workers=2) as ex:
        paginas = list(ex.map(pagina_texto, range(1, total + 1)))

    bloques, actual = [], None
    for n, texto, _ in paginas:
        for linea in texto.splitlines():
            hallado = ART.match(linea)
            if hallado or actual is None:
                num = hallado.group(1).upper() if hallado else "Encabezado"
                actual = {"num": num, "pagina_ini": n, "pagina_fin": n, "texto": ""}
                bloques.append(actual)
            actual["texto"] += linea + "\n"
            actual["pagina_fin"] = n
    if len(bloques) < 3:  # sin artículos reconocibles: se busca por página
        bloques = [{"num": f"(página {n})", "pagina_ini": n, "pagina_fin": n, "texto": t}
                   for n, t, _ in paginas]
    guardar(i, "bloques.json", bloques)
    m.update(fase="listo", baja_confianza=[n for n, _, c in paginas if c < 80])
    guardar(i, "meta.json", m)
    os.remove(pdf)


def worker():
    while True:
        i = Q.get()
        try:
            procesar(i)
        except Exception as e:
            m = leer_json(i, "meta.json")
            if m:
                m.update(fase="error", error=str(e)[:300])
                guardar(i, "meta.json", m)
            if os.path.exists(dp(i, "in.pdf")):
                os.remove(dp(i, "in.pdf"))


def limpiar():
    while True:
        for i in os.listdir(DATA):
            m = leer_json(i, "meta.json")
            if m and m["fase"] in ("listo", "error") and time.time() - m["creado"] > TTL:
                shutil.rmtree(dp(i), ignore_errors=True)
        time.sleep(300)


os.makedirs(DATA, exist_ok=True)
threading.Thread(target=worker, daemon=True).start()
threading.Thread(target=limpiar, daemon=True).start()

# ---------- búsqueda local (BM25) ----------
VACIAS = set("de del la el los las y o en para por con que un una al se su sus sobre cual cuales es son "
             "dame quiero necesito informacion todo".split())
SINONIMOS = {"ica": "industria comercio", "reteica": "retencion industria comercio",
             "bomberil": "bomberos", "predial": "predial unificado"}


def tokens(t):
    t = unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode()
    return [w[:6] for w in re.findall(r"[a-z0-9]+", t) if w not in VACIAS and len(w) > 1]


def buscar(bloques, pedido):
    docs = [Counter(tokens(b["texto"])) for b in bloques]
    media = sum(sum(d.values()) for d in docs) / len(docs) or 1
    df = Counter(w for d in docs for w in d)
    mejores = {}
    for tema in re.split(r"[,;\n]+", pedido.lower()):
        extra = " ".join(v for k, v in SINONIMOS.items() if k in tema.split())
        q = set(tokens(tema + " " + extra))
        if not q:
            continue
        puntajes = []
        for k, d in enumerate(docs):
            comunes = q & d.keys()
            if len(comunes) * 2 < len(q):
                continue
            largo = sum(d.values())
            s = sum(math.log(1 + (len(docs) - df[w] + .5) / (df[w] + .5)) * d[w] * 2.2 /
                    (d[w] + 1.2 * (.25 + .75 * largo / media)) for w in comunes)
            puntajes.append((s, k))
        for s, k in sorted(puntajes, reverse=True)[:12]:
            mejores[k] = max(s, mejores.get(k, 0))
    return [bloques[k] for k in sorted(mejores, key=mejores.get, reverse=True)]


# ---------- rutas ----------
@app.get("/health")
def health():
    return {"ok": True}


@app.get("/")
def home():
    return FileResponse("/app/index.html")


@app.get("/app.js")
def app_js():
    return FileResponse("/app/app.js", media_type="application/javascript")


@app.get("/logo-vq.png")
def logo():
    return FileResponse("/app/logo-vq.png", media_type="image/png")


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


@app.get("/api/auth-config")
def auth_config():
    return {"tenantId": TENANT_ID, "clientId": CLIENT_ID}


@app.post("/api/ingest")
def ingest(request: Request, file: UploadFile = File(...)):
    data = file.file.read(MAX_MB * 1024 * 1024 + 1)
    if len(data) > MAX_MB * 1024 * 1024 or not data.startswith(b"%PDF"):
        raise HTTPException(400, f"Sube un PDF de máximo {MAX_MB} MB")
    i = hashlib.sha256(request.state.uid.encode() + data).hexdigest()[:16]
    m = leer_json(i, "meta.json")
    if m and m["fase"] != "error":
        return {"id": i}
    os.makedirs(dp(i), exist_ok=True)
    with open(dp(i, "in.pdf"), "wb") as f:
        f.write(data)
    guardar(i, "meta.json", {"dueno": request.state.uid, "creado": time.time(),
                             "fase": "en cola", "hecho": 0, "total": 0})
    Q.put(i)
    return {"id": i}


@app.get("/api/docs")
def docs():
    return []  # nadie ve documentos de otros


@app.get("/api/docs/{i}")
def estado(i: str, request: Request):
    m = propio(i, request)
    return {k: m.get(k) for k in ("fase", "hecho", "total", "error")}


@app.get("/api/pagina/{i}/{n}")
def pagina(i: str, n: int, request: Request):
    propio(i, request)
    p = dp(i, f"pg-{n}.jpg")
    if not os.path.exists(p):
        raise HTTPException(404, "no existe")
    return FileResponse(p, media_type="image/jpeg")


@app.post("/api/consulta")
async def consulta(request: Request):
    b = await request.json()
    i, pedido = str(b.get("doc_id", "")), str(b.get("pedido", "")).strip()
    m = propio(i, request)
    if m["fase"] != "listo":
        raise HTTPException(409, "El documento todavía se está leyendo")
    baja = set(m["baja_confianza"])
    return {"articulos": [
        {**a, "baja_confianza": [p for p in range(a["pagina_ini"], a["pagina_fin"] + 1) if p in baja]}
        for a in buscar(leer_json(i, "bloques.json"), pedido)]}