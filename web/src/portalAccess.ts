type Mode = "login" | "pin" | "open";
export type Access =
  Mode | "confirm" | "expired" | "loading" | "offline" | "pending";

let grant = "";
let device = "";
let step: { id: string; window: string } | undefined;
let expired = false;
type Session = { window: string; device: string };
let requests = new AbortController();
let show: (mode: Access, revision: number) => void;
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
  document.documentElement.dataset.closed = "true";
  requests.abort();
  requests = new AbortController();
  revision++;
}

function reveal(mode: Access) {
  if (document.hidden) return;
  show(mode, revision);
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
    const state = await send<{ mode: Mode }>("/access/state");
    if (version !== revision) return;
    if (state.mode !== "login") step = undefined;
    if (grant && state.mode === "open") reveal("open");
    else {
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
  reveal("open");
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
  hide();
  sessionStorage.removeItem(resumeKey);
  sessionStorage.setItem(logoutKey, device);
  grant = "";
  device = "";
  reveal("loading");
  await check();
}

export function start(set: (mode: Access, revision: number) => void) {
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
