// Front door: username/password sign-in, then proxy (HTTP + the control WebSocket) to the FastAPI container.
import { Container, getContainer } from "@cloudflare/containers";

interface Env {
  APP: DurableObjectNamespace<LiveLab>;
  OPENAI_API_KEY: string;
  ELEVENLABS_API_KEY?: string;
  LANGFUSE_BASE_URL: string;
  LANGFUSE_PUBLIC_KEY?: string;
  LANGFUSE_SECRET_KEY?: string;
  LANGFUSE_TRACING_ENVIRONMENT: string;
  LIVE_LAB_CLIENT: string;
  LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED?: string;
  SESSION_SECRET: string;
  LAB_USERS: string;
  SLEEP_AFTER?: string;
  LIVE_LAB_BUILD_SHA?: string;
}

export class LiveLab extends Container<Env> {
  defaultPort = 8080;
  sleepAfter = "30m";
  pingEndpoint = "localhost/healthz";

  constructor(ctx: DurableObjectState<{}>, env: Env) {
    super(ctx, env);
    this.sleepAfter = env.SLEEP_AFTER || "30m";
    this.envVars = {
      LIVE_LAB_TRUST_USER_HEADER: "1",
      ...(env.OPENAI_API_KEY ? { OPENAI_API_KEY: env.OPENAI_API_KEY } : {}),
      ...(env.ELEVENLABS_API_KEY ? { ELEVENLABS_API_KEY: env.ELEVENLABS_API_KEY } : {}),
      LANGFUSE_BASE_URL: env.LANGFUSE_BASE_URL,
      LANGFUSE_TRACING_ENVIRONMENT: env.LANGFUSE_TRACING_ENVIRONMENT,
      LIVE_LAB_CLIENT: env.LIVE_LAB_CLIENT,
      ...(env.LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED
        ? { LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED: env.LIVE_LAB_REALTIME_AUDIO_RECORDING_ENABLED }
        : {}),
      ...(env.LANGFUSE_PUBLIC_KEY ? { LANGFUSE_PUBLIC_KEY: env.LANGFUSE_PUBLIC_KEY } : {}),
      ...(env.LANGFUSE_SECRET_KEY ? { LANGFUSE_SECRET_KEY: env.LANGFUSE_SECRET_KEY } : {}),
      ...(env.LIVE_LAB_BUILD_SHA ? { LIVE_LAB_BUILD_SHA: env.LIVE_LAB_BUILD_SHA } : {}),
    };
  }
}

const SESSION = "lab_session";
const SESSION_TTL = 7 * 24 * 3600;
const USER_HEADER = "X-Lab-User";

const enc = new TextEncoder();
const b64url = (b: ArrayBuffer | Uint8Array) =>
  btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const fromB64url = (s: string) => atob(s.replace(/-/g, "+").replace(/_/g, "/"));
const bytes = (s: string) => Uint8Array.from(fromB64url(s), (c) => c.charCodeAt(0));

function safeEqual(a: string, b: string) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

async function hmac(secret: string, data: string) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [
    "sign",
  ]);
  return b64url(await crypto.subtle.sign("HMAC", key, enc.encode(data)));
}

export async function sign(secret: string, payload: object) {
  const body = b64url(enc.encode(JSON.stringify(payload)));
  return `${body}.${await hmac(secret, body)}`;
}

export async function verify<T extends { exp: number }>(secret: string, token: string | undefined): Promise<T | null> {
  if (!token) return null;
  const [body, sig] = token.split(".");
  if (!body || !sig || !safeEqual(sig, await hmac(secret, body))) return null;
  try {
    const p = JSON.parse(fromB64url(body)) as T;
    return p.exp > Date.now() / 1000 ? p : null;
  } catch {
    return null;
  }
}

// Entry format (scripts/add_user.py): pbkdf2-sha256$<iterations>$<salt b64url>$<hash b64url>
export async function checkPassword(entry: string | undefined, password: string) {
  const [scheme, iters, salt, hash] = (entry || "pbkdf2-sha256$1$AA$").split("$");
  const key = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt: bytes(salt || "AA"), iterations: Math.min(Number(iters) || 1, 100_000) },
    key,
    256,
  );
  return scheme === "pbkdf2-sha256" && !!entry && safeEqual(b64url(bits), hash || "");
}

function users(env: Env): Record<string, string> {
  try {
    return JSON.parse(env.LAB_USERS || "{}");
  } catch {
    return {};
  }
}

function cookie(req: Request, name: string) {
  for (const part of (req.headers.get("Cookie") || "").split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return v.join("=");
  }
}

const setCookie = (name: string, value: string, maxAge: number) =>
  `${name}=${value}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${maxAge}`;
const safeNext = (n: string | null) => (n && n.startsWith("/") && !n.startsWith("//") ? n : "/live");
const esc = (t: string) => t.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

function page(status: number, next: string, error = "") {
  return new Response(
    `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GPT-Live Lab</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f7f9;
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;color:#1f2328}
form{background:#fff;border:1px solid #e3e6ea;border-radius:12px;padding:36px 40px;width:300px;
box-shadow:0 1px 3px rgba(0,0,0,.04)}h1{font-size:20px;margin:0 0 20px}
label{display:block;font-size:13px;color:#59636e;margin:12px 0 4px}
input{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d0d7de;border-radius:6px;font:inherit}
button{margin-top:20px;width:100%;background:#1f2328;color:#fff;border:0;border-radius:8px;padding:10px;font-weight:600;cursor:pointer}
.err{color:#cf222e;font-size:13px;margin:12px 0 0}
</style>
<form method="post" action="/auth/login"><h1>GPT-Live Lab</h1>
<input type="hidden" name="next" value="${esc(next)}">
<label for="u">Username</label><input id="u" name="username" autocomplete="username" required autofocus>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
${error ? `<p class="err">${esc(error)}</p>` : ""}<button type="submit">Sign in</button></form></html>`,
    { status, headers: { "Content-Type": "text/html; charset=utf-8" } },
  );
}

async function login(req: Request, env: Env) {
  const form = await req.formData();
  const name = String(form.get("username") || "").trim().toLowerCase();
  const next = safeNext(String(form.get("next") || ""));
  if (!env.SESSION_SECRET || !(await checkPassword(users(env)[name], String(form.get("password") || "")))) {
    return page(401, next, "Wrong username or password.");
  }
  const token = await sign(env.SESSION_SECRET, { sub: name, exp: Math.floor(Date.now() / 1000) + SESSION_TTL });
  return new Response(null, { status: 303, headers: { Location: next, "Set-Cookie": setCookie(SESSION, token, SESSION_TTL) } });
}

async function handle(req: Request, env: Env): Promise<Response> {
  const url = new URL(req.url);
  if (url.pathname === "/auth/login" && req.method === "POST") return login(req, env);
  if (url.pathname === "/auth/logout") {
    return new Response(null, { status: 303, headers: { Location: "/live", "Set-Cookie": setCookie(SESSION, "", 0) } });
  }
  const session = env.SESSION_SECRET ? await verify<{ sub: string; exp: number }>(env.SESSION_SECRET, cookie(req, SESSION)) : null;
  // Accounts are re-read on every request, so removing a user from LAB_USERS signs them out.
  if (!session || !users(env)[session.sub]) {
    if (url.pathname.startsWith("/api/")) return Response.json({ detail: "sign in required" }, { status: 401 });
    return page(401, url.pathname + url.search);
  }
  const fwd = new Request(req);
  fwd.headers.delete("Cookie");
  fwd.headers.set(USER_HEADER, session.sub);
  // One instance per deployed revision: a deploy gets fresh env/secrets, and calls on the old one finish.
  return getContainer(env.APP, env.LIVE_LAB_BUILD_SHA || "main").fetch(fwd);
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    const response = await handle(req, env);
    if (!env.LIVE_LAB_BUILD_SHA || response.webSocket) return response;
    const headers = new Headers(response.headers);
    headers.set("X-Lab-Revision", env.LIVE_LAB_BUILD_SHA);
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
  },
};
