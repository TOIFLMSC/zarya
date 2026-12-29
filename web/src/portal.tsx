import { useEffect, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { Portrait } from "./Brand";
import {
  api,
  check,
  mountClient,
  lock,
  login,
  logout,
  start,
  type Access,
} from "./portalAccess";
import "./style.css";
import "./portal.css";

const date = (value: string | number) =>
  new Date(typeof value === "number" ? value * 1000 : value).toLocaleString(
    "ru-RU",
  );
const errorText = (error: unknown) =>
  error instanceof Error && error.name === "Error"
    ? error.message
    : "Нет связи с сервером";

function Brand() {
  return (
    <div className="brand">
      <Portrait className="portrait-small" />
      Заря
    </div>
  );
}

function Login({ mode }: { mode: "login" | "pin" | "confirm" | "expired" }) {
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const [error, setError] = useState("");
  const first = useRef<HTMLInputElement>(null);
  useEffect(() => first.current?.focus(), []);
  const full = mode === "login" || mode === "expired";
  function submitPin(event: FormEvent<HTMLInputElement>) {
    const input = event.currentTarget;
    if (!submitting.current && /^[0-9]{6}$/.test(input.value))
      input.form?.requestSubmit();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    if (submitting.current || !form.isConnected || document.hidden ||
        document.documentElement.dataset.closed) return;
    if (!full && !/^[0-9]{6}$/.test(first.current?.value ?? "")) return;
    submitting.current = true;
    const values = Object.fromEntries(new FormData(form));
    if (!full) form.reset();
    setBusy(true);
    setError("");
    try {
      await login(full ? "login" : mode, values);
    } catch (error) {
      form.reset();
      setError(errorText(error));
      await check();
      submitting.current = false;
      setBusy(false);
      first.current?.focus();
    }
  }
  return (
    <>
      <h1>
        {full
          ? "Вход в панель"
          : mode === "confirm"
            ? "Подтверждение входа"
            : "Разблокировка"}
      </h1>
      {mode === "expired" && !error && (
        <p role="alert">
          Срок подтверждения истёк или вход отменён. Введите логин и пароль
          заново.
        </p>
      )}
      <form onSubmit={submit}>
        {full && (
          <>
            <label>
              Логин
              <input
                name="login"
                ref={first}
                autoComplete="username"
                required
                maxLength={96}
              />
            </label>
            <label>
              Пароль
              <input
                name="password"
                type="password"
                autoComplete="current-password"
                required
                minLength={14}
                maxLength={512}
              />
            </label>
          </>
        )}
        {!full && (
          <label>
            PIN из шести цифр
            <input
              name="pin"
              ref={first}
              type="password"
              inputMode="numeric"
              autoComplete="off"
              required
              pattern="[0-9]{6}"
              readOnly={busy}
              onInput={submitPin}
              onChange={submitPin}
            />
          </label>
        )}
        {error && <p role="alert">{error}</p>}
        <button className="primary full" disabled={busy}>
          {full ? "Войти" : "Разблокировать"}
        </button>
      </form>
    </>
  );
}

type Device = {
  id: string;
  current: boolean;
  last_active: number;
  name: string;
};

type ReadProps = { revision: number };

function Devices({ revision }: ReadProps) {
  const [devices, setDevices] = useState<Device[]>([]);
  const [target, setTarget] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let current = true;
    setError("");
    api<Device[]>("/access/devices")
      .then((data) => {
        if (current) setDevices(data);
      })
      .catch((e) => {
        if (current) setError(errorText(e));
      });
    return () => {
      current = false;
    };
  }, [revision, refresh]);
  async function revoke(id: string) {
    setError("");
    setBusy(true);
    try {
      await api("/access/revoke", { id });
      setTarget("");
      setRefresh((value) => value + 1);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <section>
      <h1>Устройства</h1>
      {error && <p role="alert">{error}</p>}
      {devices.map((device) => (
        <article key={device.id} className="device">
          <div>
            <strong>
              {device.name}
              {device.current && " · Это устройство"}
            </strong>
            <div className="muted">
              Последняя активность {date(device.last_active)}
            </div>
          </div>
          {device.current ? (
            <button onClick={() => void logout()}>Выйти</button>
          ) : target === device.id ? (
            <div className="action-bar">
              <button
                disabled={busy}
                className="primary"
                onClick={() => void revoke(device.id)}
              >
                Подтвердить отзыв
              </button>
              <button disabled={busy} onClick={() => setTarget("")}>
                Отмена
              </button>
            </div>
          ) : (
            <button disabled={busy} onClick={() => setTarget(device.id)}>
              Отозвать
            </button>
          )}
        </article>
      ))}
    </section>
  );
}

function trackActivity() {
  let last = 0;
  function activity(event: Event) {
    if (!event.isTrusted || document.hidden || Date.now() - last < 15_000)
      return;
    const target = event.target;
    if (!(target instanceof Element) || !target.closest(".shell, .portal")) return;
    if (event.type === "click" && !target.closest("button, input, select"))
      return;
    if (event instanceof KeyboardEvent) {
      if (
        event.repeat ||
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        event.shiftKey
      )
        return;
      if (
        !target.closest("input, select, button") ||
        !["Enter", " ", "ArrowUp", "ArrowDown"].includes(event.key)
      )
        return;
    }
    if (event.type === "wheel" || event.type === "touchmove") {
      const page = document.scrollingElement;
      if (!page || page.scrollHeight <= page.clientHeight) return;
    }
    last = Date.now();
    void api("/access/active", {}).catch((error) => {
      if (!(error instanceof DOMException && error.name === "AbortError"))
        void check();
    });
  }
  const events = [
    "click",
    "keydown",
    "input",
    "change",
    "wheel",
    "touchmove",
  ];
  for (const event of events)
    document.addEventListener(event, activity, true);
}

function App({ mode, revision }: { mode: Access; revision: number }) {
  if (mode === "open") return (
    <main className="portal">
      <header>
        <Brand />
        <button onClick={() => void lock()}>Заблокировать</button>
      </header>
      <Devices revision={revision} />
    </main>
  );
  return (
    <main className="login-wrap">
      <section className="login-card">
        <Brand />
        {mode === "login" ||
        mode === "pin" ||
        mode === "confirm" ||
        mode === "expired" ? (
          <Login mode={mode} key={mode} />
        ) : mode === "loading" ? (
          <p role="status">Проверяем доступ…</p>
        ) : (
          <>
            <p role="alert">
              {mode === "pending"
                ? "Сервер ещё не подтвердил блокировку или выход. Восстановите соединение."
                : "Нет связи с сервером"}
            </p>
            <button className="primary full" onClick={() => void check()}>
              Повторить
            </button>
          </>
        )}
      </section>
    </main>
  );
}

const root = createRoot(document.getElementById("root")!);
let mounted = false;
trackActivity();
window.addEventListener("hashchange", () => {
  if (mounted || location.hash !== "#devices") location.reload();
});
start((mode, revision) => {
  if (mode === "open" && location.hash !== "#devices") {
    if (!mounted) {
      mounted = true;
      root.unmount();
      mountClient();
    }
    return;
  }
  if (mounted) {
    // Keep a draft hidden through disconnection, until the window is revalidated.
    if (mode === "offline" || mode === "pending") return false;
    // Discard the original client's in-memory state when access ends.
    document.getElementById("root")!.replaceChildren();
    location.reload();
    return false;
  }
  flushSync(() => root.render(<App mode={mode} revision={revision} />));
});
