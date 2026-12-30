import os, re, json, math, time, shutil, hashlib, subprocess, threading, unicodedata
from collections import Counter, deque
from difflib import SequenceMatcher
from fastapi import FastAPI, UploadFile, File, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse, Response
import jwt

DATA = "/data"  # tmpfs: vive en memoria, no en el volumen
TTL = 60 * 60
MAX_MB, MAX_PAG = 50, 1000
TENANT_ID = os.environ.get("TENANT_ID", "").strip()
CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
JWKS = jwt.PyJWKClient(f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys")
ENV = dict(os.environ, OMP_THREAD_LIMIT="1")
DPI, DESKEW, TESSDIR = "220", False, "/opt/tess"
TURNOS, TRABAJOS = deque(), {}  # los documentos se turnan página por página
HAY = threading.Condition()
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
    run("pdftoppm", "-r", DPI, "-gray", "-png", "-f", str(n), "-l", str(n), "-singlefile", pdf, base)
    png = base + ".png"
    run("convert", png, *(["-deskew", "40%"] if DESKEW else []), "-normalize", png)
    tsv = run("tesseract", png, "stdout", "--tessdata-dir", TESSDIR, "-l", "spa", "--psm", "3",
              "-c", "tessedit_create_tsv=1")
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


def leer_pagina(i, n):
    pdf = dp(i, "in.pdf")
    texto = run("pdftotext", "-layout", "-f", str(n), "-l", str(n), pdf, "-")
    conf = 100
    if sum(ch.isalnum() for ch in texto) < 200 or es_escaneada(pdf, n):
        texto, conf = ocr(pdf, n, dp(i))
    run("pdftoppm", "-r", "100", "-jpeg", "-f", str(n), "-l", str(n), "-singlefile", pdf, dp(i, f"pg-{n}"))
    return texto, conf


def clave_linea(linea):
    return re.sub(r"[^a-záéíóúñ]", "", linea.lower())


def quitar_membretes(textos):
    paginas = [t.splitlines() for t in textos]
    bordes, activos = [], []
    for p, lineas in enumerate(paginas):
        # olvida las líneas que salieron en una sola página hace más de 10
        activos = [g for g in activos if len(g[1]) > 1 or p - g[2] <= 10]
        llenas = [k for k, l in enumerate(lineas) if l.strip()]
        borde = {}
        for k in set(llenas[:14] + llenas[-10:]):
            c = clave_linea(lineas[k])
            if len(c) < 6 or ART.match(lineas[k]):
                borde[k] = None
                continue
            lc = len(c)
            for g in activos:
                lg = len(g[0])
                if 2 * min(lc, lg) < 0.8 * (lc + lg):
                    continue
                sm = g[3]
                sm.set_seq1(c)
                if sm.quick_ratio() >= 0.8 and sm.ratio() >= 0.8:
                    break
            else:
                g = [c, set(), p, SequenceMatcher(None, "", c)]
                activos.append(g)
            g[1].add(p)
            borde[k] = g
        bordes.append(borde)
    minimo = max(3, int(len(paginas) * 0.4))
    salida = []
    for p, lineas in enumerate(paginas):
        buenas = []
        for k, l in enumerate(lineas):
            if k in bordes[p]:
                g, t = bordes[p][k], l.strip()
                if g and len(g[1]) >= minimo:
                    continue
                if t and not any(ch.isalnum() for ch in t):
                    continue
                if t.isdigit() and abs(int(t) - (p + 1)) <= 5:
                    continue
            buenas.append(l)
        salida.append("\n".join(buenas))
    return salida


def terminar(i, resultados):
    textos = quitar_membretes([resultados[n][0] for n in sorted(resultados)])
    paginas = [(n, textos[n - 1], resultados[n][1]) for n in sorted(resultados)]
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
    m = leer_json(i, "meta.json")
    m.update(fase="listo", baja_confianza=[n for n, _, c in paginas if c < 80])
    m["segundos"] = round(time.time() - m["creado"])
    guardar(i, "meta.json", m)
    os.remove(dp(i, "in.pdf"))


def fallar(i, error):
    with HAY:
        TRABAJOS.pop(i, None)
    m = leer_json(i, "meta.json")
    if m:
        m.update(fase="error", error=str(error)[:300])
        guardar(i, "meta.json", m)


def worker():
    while True:
        with HAY:
            while not TURNOS:
                HAY.wait()
            i = TURNOS[0]
            t = TRABAJOS.get(i)
            if not t or not t["pendientes"]:
                TURNOS.popleft()
                continue
            n = t["pendientes"].popleft()
            if not t["pendientes"]:
                TURNOS.popleft()  # ya se repartieron todas sus páginas
            else:
                TURNOS.rotate(-1)  # pasa al siguiente documento: se leen todos a la vez
        try:
            resultado = leer_pagina(i, n)
            with HAY:
                if TRABAJOS.get(i) is not t:
                    continue
                t["listas"][n] = resultado
                completo = len(t["listas"]) == t["total"]
                m = leer_json(i, "meta.json")
                m["hecho"] = len(t["listas"])
                guardar(i, "meta.json", m)
                if completo:
                    del TRABAJOS[i]
            if completo:
                terminar(i, t["listas"])
        except Exception as e:
            fallar(i, e)


def limpiar():
    while True:
        for i in os.listdir(DATA):
            m = leer_json(i, "meta.json")
            if m and m["fase"] in ("listo", "error") and time.time() - m["creado"] > TTL:
                shutil.rmtree(dp(i), ignore_errors=True)
        time.sleep(300)


os.makedirs(DATA, exist_ok=True)
for _ in range(os.cpu_count() or 2):  # uno por CPU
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


def buscar_palabras(bloques, pedido):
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
TEMAS = [(r"industria y comercio|\bica\b", r"industria y comercio"), (r"bomber", r"bomber"),
         (r"avisos|tableros", r"avisos y tableros"), (r"retenci", r"retenci"), (r"sancion", r"sancion")]
ENCABEZADO = re.compile(r"^\s*(LIBRO|PARTE|T[IÍ]TULO|CAP[IÍ]TULO)\b")


def llano(t):
    t = unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode()
    return " ".join(t.split())


def por_capitulos(bloques):
    nivel, pendiente, pag, salida, actual = {}, [], 1, [], None
    for b in bloques:
        lineas = b["texto"].splitlines()
        corte = next((k for k, l in enumerate(lineas) if ENCABEZADO.match(l)), len(lineas))
        cuerpo, cola = lineas[:corte], lineas[corte:]
        if any(l.strip() for l in cuerpo):
            salida.append({**b, "texto": "\n".join(pendiente + cuerpo),
                           "pagina_ini": min(pag, b["pagina_ini"]) if pendiente else b["pagina_ini"],
                           "titulo": " ".join(cuerpo[:2]),
                           "ruta": " ".join(nivel[k] for k in "lptc" if k in nivel)})
            pendiente = []
        for l in cola:  # título o capítulo: pertenece a los artículos que siguen
            m = ENCABEZADO.match(l)
            if m:
                actual = llano(m[1])[0]
                for menor in "lptc"["lptc".index(actual):]:
                    nivel.pop(menor, None)
                nivel[actual] = l.strip()
            elif l.strip():
                nivel[actual] = (nivel[actual] + " " + l.strip())[:200]
        if cola:
            pendiente += cola
            pag = b["pagina_fin"]
    return salida


def buscar(bloques, pedido):
    temas = [titulo for clave, titulo in TEMAS if re.search(clave, llano(pedido))]
    if not temas:
        return buscar_palabras(bloques, pedido)
    return [a for a in por_capitulos(bloques)
            if any(re.search(t, llano(a["ruta"] + " " + a["titulo"])) for t in temas)]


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
    try:
        total = int(re.search(r"Pages:\s+(\d+)", run("pdfinfo", dp(i, "in.pdf"))).group(1))
        assert total <= MAX_PAG
    except Exception:
        shutil.rmtree(dp(i), ignore_errors=True)
        raise HTTPException(400, f"PDF dañado, protegido o de más de {MAX_PAG} páginas")
    guardar(i, "meta.json", {"dueno": request.state.uid, "creado": time.time(),
                             "fase": "leyendo", "hecho": 0, "total": total})
    with HAY:
        TRABAJOS[i] = {"total": total, "pendientes": deque(range(1, total + 1)), "listas": {}}
        TURNOS.append(i)
        HAY.notify_all()
    return {"id": i}


@app.get("/api/docs")
def docs():
    return []  # nadie ve documentos de otros


@app.get("/api/docs/{i}")
def estado(i: str, request: Request):
    m = propio(i, request)
    return {**{k: m.get(k) for k in ("fase", "hecho", "total", "error")},
            "segundos": m.get("segundos") or round(time.time() - m["creado"])}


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