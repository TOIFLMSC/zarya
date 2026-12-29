import type { MediaDetail, PhotoDetail } from "./api";

type Mode = "login" | "pin" | "open";
export type Access =
  Mode | "confirm" | "expired" | "loading" | "offline" | "pending";

let grant = "";
let csrf = "";
let grants = new Set<string>();
const images = new Map<string, string>();

function clearImages() {
  for (const url of images.values()) URL.revokeObjectURL(url);
  images.clear();
}
let client: { script: string; style: string } | undefined;
let device = "";
let step: { id: string; window: string } | undefined;
let expired = false;
type Session = { window: string; device: string };
let requests = new AbortController();
let show: (mode: Access, revision: number) => void | false;
let revision = 0;
const resumeKey = "zarya.resume";
const lockKey = "zarya.pendingLock";
const logoutKey = "zarya.pendingLogout";

export class AccessError extends Error {
  constructor(readonly status: number) {
    super(
      status === 429
        ? "Слишком много попыток. Подождите минуту."
        : status === 403
          ? "Проверьте PIN и повторите попытку."
          : status === 401
            ? "Проверьте данные для входа."
            : "Сервис недоступен. Повторите попытку.",
    );
  }
}

async function send<T>(
  path: string,
  body?: object,
  token = grant,
  keepalive = false,
): Promise<T> {
  const headers: Record<string, string> = {};
  if (token) headers["X-Zarya-Window"] = token;
  if (body) {
    headers["X-Zarya"] = "1";
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    body: body && JSON.stringify(body),
    headers,
    cache: "no-store",
    redirect: "error",
    signal: keepalive ? undefined : requests.signal,
    keepalive,
  });
  if (!response.ok) throw new AccessError(response.status);
  return response.json() as Promise<T>;
}

function hide() {
  csrf = "";
  grants.clear();
  client = undefined;
  document.documentElement.dataset.closed = "true";
  document.getElementById("root")!.hidden = true;
  requests.abort();
  requests = new AbortController();
  revision++;
}

function reveal(mode: Access) {
  if (document.hidden) return;
  if (show(mode, revision) === false) return;
  document.getElementById("root")!.hidden = false;
  delete document.documentElement.dataset.closed;
}

async function flushLock() {
  const id = sessionStorage.getItem(logoutKey);
  if (id) {
    await send("/access/logout", { id }, "", true);
    if (sessionStorage.getItem(logoutKey) === id)
      sessionStorage.removeItem(logoutKey);
    sessionStorage.removeItem(lockKey);
    return;
  }
  const pending = sessionStorage.getItem(lockKey);
  if (!pending) return;
  try {
    await send("/access/lock", {}, pending, true);
  } catch (error) {
    if (!(error instanceof AccessError && error.status === 401)) throw error;
  }
  if (sessionStorage.getItem(lockKey) === pending)
    sessionStorage.removeItem(lockKey);
}

export async function check() {
  hide();
  if (document.hidden) return;
  const version = revision;
  try {
    await flushLock();
    const state = await send<{ mode: Mode; csrf?: string; client?: typeof client; permissions?: string[] }>("/access/state");
    if (version !== revision) return;
    if (state.mode !== "login") step = undefined;
    if (grant && state.mode === "open") {
      csrf = state.csrf ?? "";
      client = state.client;
      grants = new Set(state.permissions);
      reveal("open");
    }
    else {
      clearImages();
      grant = "";
      reveal(
        step
          ? "confirm"
          : expired && state.mode === "login"
            ? "expired"
            : state.mode,
      );
    }
  } catch (error) {
    if (version !== revision) return;
    if (error instanceof AccessError && error.status === 401) {
      grant = "";
      void check();
    } else {
      reveal(
        sessionStorage.getItem(lockKey) || sessionStorage.getItem(logoutKey)
          ? "pending"
          : "offline",
      );
    }
  }
}

export async function lock() {
  clearImages();
  hide();
  sessionStorage.removeItem(resumeKey);
  if (grant) sessionStorage.setItem(lockKey, grant);
  grant = "";
  reveal("loading");
  await check();
}

export async function login(mode: "login" | "pin" | "confirm", body: object) {
  const version = revision;
  expired = false;
  if (mode === "pin") {
    await accept(await send<Session>("/access/unlock", body), version);
    return;
  }
  if (!navigator.locks) {
    throw new Error("Для входа нужен браузер с поддержкой Web Locks и HTTPS.");
  }
  await navigator.locks.request(
    "zarya.full-login",
    { mode: "exclusive", ifAvailable: true },
    async (lock) => {
      if (!lock) {
        throw new Error(
          "В другой вкладке уже идёт вход. Дождитесь его завершения.",
        );
      }
      const state = await send<{ mode: Mode }>("/access/state", undefined, "");
      if (version !== revision)
        throw new Error("Проверьте состояние входа и повторите попытку.");
      if (state.mode !== "login") {
        step = undefined;
        reveal("pin");
        return;
      }
      // Keep the lock until the response and its cookie have been processed,
      // even if a visibility change cancels ordinary reads during login.
      if (mode === "login") {
        const nonce = crypto.getRandomValues(new Uint8Array(32));
        const window = btoa(String.fromCharCode(...nonce))
          .replaceAll("+", "-")
          .replaceAll("/", "_")
          .replaceAll("=", "");
        const result = await send<{ step: string }>(
          "/access/login",
          body,
          window,
          true,
        );
        if (version !== revision) throw new Error("Повторите вход.");
        step = { id: result.step, window };
        reveal("confirm");
        return;
      }
      if (!step) throw new Error("Повторите вход.");
      try {
        const result = await send<Session>(
          "/access/confirm",
          { ...body, step: step.id },
          step.window,
          true,
        );
        step = undefined;
        await accept(result, version);
      } catch (error) {
        if (error instanceof AccessError && error.status === 401) {
          step = undefined;
          expired = true;
        }
        throw error;
      }
    },
  );
}

async function accept(result: Session, version: number) {
  if (version !== revision) {
    // The form's error handler clears the credentials and refreshes visible access.
    sessionStorage.setItem(lockKey, result.window);
    throw new Error("Проверьте состояние входа и повторите попытку.");
  }
  grant = result.window;
  device = result.device;
  await check();
}

// The shipped client uses /api/session and /api/logout, and sends all JSON
// requests through fetch. Keep its bundle intact and bind only that transport
// to the current portal window. No local admin session or cookie is created.
export function mountClient() {
  if (!client || !/^\/assets\/index-[\w-]+\.js$/.test(client.script) ||
      !/^\/assets\/index-[\w-]+\.css$/.test(client.style)) {
    throw new Error("Сборка панели недоступна");
  }
  const sendRequest = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    if (typeof input !== "string" || !input.startsWith("/api/"))
      return sendRequest(input, init);
    const url = new URL(input, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/") ||
        !grant || document.hidden || document.documentElement.dataset.closed)
      return new Response(null, { status: 401 });
    const method = init?.method ?? "GET";
    if (url.pathname === "/api/session" && method === "GET")
      return Response.json({ authenticated: true, setup_required: false, csrf });
    if (url.pathname === "/api/logout" && method === "POST") {
      await logout();
      return Response.json({ ok: true });
    }
    const headers = new Headers(init?.headers);
    headers.set("X-Zarya", "1");
    headers.set("X-Zarya-Window", grant);
    const version = revision;
    const response = await sendRequest("/panel/" + url.pathname.slice(5) + url.search, {
      ...init, headers, credentials: "same-origin", redirect: "error",
      cache: "no-store", signal: requests.signal,
    });
    if (version !== revision) throw new DOMException("Панель закрыта", "AbortError");
    if (response.status === 401) {
      grant = "";
      void check();
    }
    if (!response.ok && !response.headers.get("content-type")?.startsWith("application/json"))
      return Response.json({ detail: "Действие недоступно" }, { status: response.status });
    if (response.ok && method === "GET" &&
        /^\/api\/(?:photos|media)\/[1-9][0-9]*$/.test(url.pathname)) {
      const detail = await response.json() as PhotoDetail | MediaDetail;
      const entries = "frames" in detail ? detail.frames : detail.items;
      for (const entry of entries) {
        const path = "url" in entry ? entry.url : entry.image_url;
        if (!path) continue;
        const image = grants.has("originals") ? await imageUrl(path, version) : null;
        if ("url" in entry) entry.url = image ?? "";
        else entry.image_url = image;
      }
      return Response.json(detail);
    }
    return response;
  };
  document.addEventListener("click", downloadVault, true);
  for (const sheet of document.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]'))
    sheet.disabled = true;
  const style = document.createElement("link");
  style.rel = "stylesheet";
  style.href = client.style;
  document.head.append(style);
  const script = document.createElement("script");
  script.type = "module";
  script.src = client.script;
  document.head.append(script);
}

async function imageUrl(path: string, version: number) {
  if (!/^\/api\/(?:photos\/images\/[1-9][0-9]*|media\/[1-9][0-9]*\/frames\/[0-9]+)$/.test(path))
    return null;
  const existing = images.get(path);
  if (existing) return existing;
  const response = await fetch(path);
  if (!response.ok || !/^image\/(jpeg|png|webp)$/.test(response.headers.get("Content-Type") ?? ""))
    return null;
  const blob = await response.blob();
  if (version !== revision || !grant) return null;
  const url = URL.createObjectURL(blob);
  if (images.size >= 64) {
    const oldest = images.keys().next().value;
    if (oldest) {
      URL.revokeObjectURL(images.get(oldest)!);
      images.delete(oldest);
    }
  }
  images.set(path, url);
  return url;
}

async function downloadVault(event: MouseEvent) {
  if (!(event.target instanceof Element)) return;
  const link = event.target.closest("a");
  const path = link?.getAttribute("href");
  if (!path || !/^\/api\/memory\/chats\/-?[1-9][0-9]*\/graph\/vault$/.test(path)) return;
  event.preventDefault();
  const version = revision;
  if (!grants.has("export")) return;
  const response = await fetch(path);
  if (!response.ok || response.headers.get("Content-Type") !== "application/zip") return;
  const blob = await response.blob();
  if (version !== revision || !grant) return;
  const download = document.createElement("a");
  download.href = URL.createObjectURL(blob);
  download.download = "zarya-memory-vault.zip";
  download.click();
  window.setTimeout(() => URL.revokeObjectURL(download.href), 1000);
}

export async function api<T>(path: string, body?: object): Promise<T> {
  const version = revision;
  try {
    return await send<T>(path, body);
  } catch (error) {
    if (
      version === revision &&
      error instanceof AccessError &&
      error.status === 401
    ) {
      grant = "";
      void check();
    }
    throw error;
  }
}

export async function logout() {
  clearImages();
  hide();
  sessionStorage.removeItem(resumeKey);
  sessionStorage.setItem(logoutKey, device);
  grant = "";
  device = "";
  reveal("loading");
  await check();
}

export function start(set: (mode: Access, revision: number) => void | false) {
  show = set;
  const ticket = sessionStorage.getItem(resumeKey);
  sessionStorage.removeItem(resumeKey);
  const navigation = performance.getEntriesByType(
    "navigation",
  )[0] as PerformanceNavigationTiming;
  if (
    ticket &&
    navigation?.type === "reload" &&
    !sessionStorage.getItem(lockKey) &&
    !sessionStorage.getItem(logoutKey)
  ) {
    hide();
    const version = revision;
    void send<Session>("/access/resume", {}, ticket)
      .then((result) => {
        if (version === revision) {
          grant = result.window;
          device = result.device;
        }
      })
      .catch(() => undefined)
      .finally(() => {
        if (version === revision) void check();
      });
  } else {
    if (ticket) sessionStorage.setItem(lockKey, ticket);
    void check();
  }

  window.addEventListener("pagehide", () => {
    hide();
    step = undefined;
    // A live tab never stores its grant, so duplicating it cannot copy access.
    if (grant) sessionStorage.setItem(resumeKey, grant);
    grant = "";
  });
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    const old = sessionStorage.getItem(resumeKey);
    sessionStorage.removeItem(resumeKey);
    if (old) sessionStorage.setItem(lockKey, old);
    void check();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) hide();
    else void check();
  });
  window.addEventListener("online", () => void check());
  window.addEventListener("offline", () => {
    hide();
    reveal("offline");
  });
  window.setInterval(() => {
    if (document.hidden || !grant) return;
    if (document.documentElement.dataset.closed) {
      void check();
      return;
    }
    const version = revision;
    void send<{ mode: Mode }>("/access/state")
      .then((state) => {
        if (version === revision && state.mode !== "open") void check();
      })
      .catch(() => {
        if (version === revision) void check();
      });
  }, 30_000);
}
