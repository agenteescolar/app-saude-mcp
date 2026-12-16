// Passkey (WebAuthn) das páginas /entrar e /admin. Sem dependências externas.
"use strict";

const b64 = {
  paraBytes(s) {
    const base = s.replace(/-/g, "+").replace(/_/g, "/");
    const bin = atob(base + "===".slice((base.length + 3) % 4));
    return Uint8Array.from(bin, (c) => c.charCodeAt(0));
  },
  deBytes(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (const b of bytes) bin += String.fromCharCode(b);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  },
};

function mensagem(texto) {
  const el = document.getElementById("mensagem");
  if (el) el.textContent = texto;
}

async function postar(caminho, corpo) {
  const r = await fetch(caminho, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    body: JSON.stringify(corpo || {}),
  });
  const dados = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(dados.erro || "Algo deu errado (" + r.status + ").");
  return dados;
}

function opcoesCriar(o) {
  return {
    ...o,
    challenge: b64.paraBytes(o.challenge),
    user: { ...o.user, id: b64.paraBytes(o.user.id) },
    excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: b64.paraBytes(c.id) })),
  };
}

function opcoesObter(o) {
  return {
    ...o,
    challenge: b64.paraBytes(o.challenge),
    allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: b64.paraBytes(c.id) })),
  };
}

function credencialCriada(c) {
  return {
    id: c.id,
    rawId: b64.deBytes(c.rawId),
    type: c.type,
    response: {
      clientDataJSON: b64.deBytes(c.response.clientDataJSON),
      attestationObject: b64.deBytes(c.response.attestationObject),
      transports: c.response.getTransports ? c.response.getTransports() : [],
    },
    clientExtensionResults: c.getClientExtensionResults(),
  };
}

function credencialObtida(c) {
  return {
    id: c.id,
    rawId: b64.deBytes(c.rawId),
    type: c.type,
    response: {
      clientDataJSON: b64.deBytes(c.response.clientDataJSON),
      authenticatorData: b64.deBytes(c.response.authenticatorData),
      signature: b64.deBytes(c.response.signature),
      userHandle: c.response.userHandle ? b64.deBytes(c.response.userHandle) : null,
    },
    clientExtensionResults: c.getClientExtensionResults(),
  };
}

async function entrar(caminhoOpcoes, caminhoVerificar, extra) {
  const { desafio, opcoes } = await postar(caminhoOpcoes, extra);
  const cred = await navigator.credentials.get({ publicKey: opcoesObter(opcoes) });
  return postar(caminhoVerificar, { ...extra, desafio, credencial: credencialObtida(cred) });
}

async function cadastrar(corpo) {
  const { desafio, opcoes } = await postar("/admin/cadastro/opcoes", corpo);
  const cred = await navigator.credentials.create({ publicKey: opcoesCriar(opcoes) });
  const nome = (document.getElementById("nome-passkey") || {}).value || "";
  return postar("/admin/cadastro/concluir", { desafio, credencial: credencialCriada(cred), nome });
}

function ligar(id, acao) {
  const el = document.getElementById(id);
  if (!el) return;
  el.addEventListener("click", async () => {
    el.disabled = true;
    mensagem("");
    try {
      await acao();
    } catch (erro) {
      mensagem(erro.name === "NotAllowedError" ? "A passkey foi cancelada ou não respondeu." : erro.message);
    } finally {
      el.disabled = false;
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  const acoes = document.getElementById("acoes");
  const pedido = acoes ? acoes.dataset.pedido : null;

  ligar("entrar-passkey", async () => {
    const r = await entrar("/entrar/opcoes", "/entrar/verificar", { pedido });
    window.location.assign(r.redirect);
  });
  ligar("cancelar", async () => {
    const r = await postar("/entrar/cancelar", { pedido });
    window.location.assign(r.redirect);
  });
  ligar("admin-entrar", async () => {
    await entrar("/admin/entrar/opcoes", "/admin/entrar/verificar", {});
    window.location.reload();
  });
  ligar("cadastrar-primeira", async () => {
    await cadastrar({ codigo: document.getElementById("codigo").value });
    window.location.reload();
  });
  ligar("cadastrar-outra", async () => {
    await cadastrar({});
    window.location.reload();
  });
  ligar("admin-sair", async () => {
    await postar("/admin/sair", {});
    window.location.reload();
  });
  ligar("google-iniciar", async () => {
    const r = await postar("/admin/google/iniciar", {});
    const link = document.getElementById("google-link");
    link.href = r.url;
    document.getElementById("google-passos").hidden = false;
  });
  ligar("google-concluir", async () => {
    const r = await postar("/admin/google/concluir", { url: document.getElementById("google-url").value });
    mensagem(r.mensagem);
  });
});
