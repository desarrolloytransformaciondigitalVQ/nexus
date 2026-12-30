const $ = id => document.getElementById(id);
const boton = $("consultaForm").querySelector("button");
let docId = "";

// Pide un token vigente en cada llamada (el anterior vencía y todo dejaba de funcionar)
async function api(url, opts = {}) {
  await window.__nexusAuth.ready;
  const { pca, account } = window.__nexusAuth;
  const pedido = { scopes: ["openid", "profile", "email"], account };
  let r;
  try {
    r = await pca.acquireTokenSilent(pedido);
    if (r.idTokenClaims.exp * 1000 < Date.now() + 300000)
      r = await pca.acquireTokenSilent({ ...pedido, forceRefresh: true });
  } catch (e) {
    await pca.acquireTokenRedirect(pedido);
    throw e;
  }
  const resp = await fetch(url, { ...opts, headers: { ...opts.headers, Authorization: `Bearer ${r.idToken}` } });
  if (!resp.ok) {
    const d = await resp.json().catch(() => ({}));
    throw new Error(d.detail || d.error || `HTTP ${resp.status}`);
  }
  return resp;
}

function crear(tag, clase, texto) {
  const e = document.createElement(tag);
  if (clase) e.className = clase;
  if (texto) e.textContent = texto;
  return e;
}

boton.disabled = true;

$("ingestForm").onsubmit = async e => {
  e.preventDefault();
  const archivo = $("fileInput").files[0];
  const estado = $("ingestStatus");
  const subir = e.target.querySelector("button");
  if (!archivo) { estado.textContent = "Selecciona un PDF."; return; }
  docId = ""; boton.disabled = subir.disabled = true; $("out").replaceChildren();
  try {
    const fd = new FormData();
    fd.append("file", archivo);
    estado.textContent = "Subiendo...";
    const { id } = await (await api("/api/ingest", { method: "POST", body: fd })).json();
    for (;;) {
      const d = await (await api(`/api/docs/${id}`)).json();
      if (d.fase === "listo") break;
      if (d.fase === "error") throw new Error(d.error);
            estado.textContent = d.antes > 0 ? `En cola: hay ${d.antes} documento(s) antes del tuyo...` : `Leyendo página ${d.hecho} de ${d.total}... (${Math.floor(d.segundos / 60)} min ${d.segundos % 60} s)`;      estado.textContent = d.antes > 0 ? `En cola: hay ${d.antes} documento(s) antes del tuyo...` : `Leyendo página ${d.hecho} de ${d.total}... (${Math.floor(d.segundos / 60)} min ${d.segundos % 60} s)`;
      await new Promise(ok => setTimeout(ok, 2000));
    }
    docId = id; boton.disabled = false;
    estado.textContent = "Listo. Se borra solo en 60 minutos.";
  } catch (err) {
    estado.textContent = `Error: ${err.message}`;
  } finally {
    subir.disabled = false;
  }
};

$("consultaForm").onsubmit = async e => {
  e.preventDefault();
  const pedido = $("p").value.trim();
  if (!pedido || !docId) return;
  const out = $("out");
  const id = docId;
  out.replaceChildren(crear("div", "box", "Buscando..."));
  try {
    const { articulos } = await (await api("/api/consulta", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doc_id: id, pedido })
    })).json();
    out.replaceChildren();
    if (!articulos.length) out.append(crear("div", "box", "No encontré eso en el documento. Prueba con otras palabras."));
    for (const a of articulos) {
      const box = crear("div", "box");
      box.append(crear("b", "", `Artículo ${a.num} · páginas ${a.pagina_ini} a ${a.pagina_fin}`));
      if (a.baja_confianza.length)
        box.append(crear("div", "bad", `Revisa contra la imagen las páginas: ${a.baja_confianza.join(", ")}`));
      box.append(crear("pre", "", a.texto));
      const acciones = crear("div", "page-actions");
      for (let n = a.pagina_ini; n <= a.pagina_fin; n++) {
        const b = crear("button", "btn btn-secondary", `Ver página ${n}`);
        let img = null;
        b.onclick = async () => {
          if (img) { URL.revokeObjectURL(img.src); img.remove(); img = null; return; }
          try {
            const blob = await (await api(`/api/pagina/${id}/${n}`)).blob();
            img = crear("img", "page-img");
            img.src = URL.createObjectURL(blob);
            box.append(img);
          } catch (err) {
            box.append(crear("div", "bad", err.message));
          }
        };
        acciones.append(b);
      }
      box.append(acciones);
      out.append(box);
    }
  } catch (err) {
    out.replaceChildren(crear("div", "box", `Error: ${err.message}`));
  }
};