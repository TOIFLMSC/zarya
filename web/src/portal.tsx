import { useEffect, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { Portrait } from "./Brand";
import {
  api,
  check,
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
  const [error, setError] = useState("");
  const first = useRef<HTMLInputElement>(null);
  useEffect(() => first.current?.focus(), []);
  const full = mode === "login" || mode === "expired";
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = Object.fromEntries(new FormData(form));
    setBusy(true);
    setError("");
    try {
      await login(full ? "login" : mode, values);
    } catch (error) {
      form.reset();
      setError(errorText(error));
      setBusy(false);
      await check();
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
              maxLength={6}
              pattern="[0-9]{6}"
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

type Activity = {
  minutes: { time: number; requests: number; attachments: number }[];
};

function Overview({ revision }: ReadProps) {
  const [period, setPeriod] = useState(60);
  const [activity, setActivity] = useState<Activity>();
  const [error, setError] = useState("");
  useEffect(() => {
    let current = true;
    setError("");
    setActivity(undefined);
    api<Activity>("/api/overview/activity?period=" + period)
      .then((value) => {
        if (current) setActivity(value);
      })
      .catch((e) => {
        if (current) setError(errorText(e));
      });
    return () => {
      current = false;
    };
  }, [period, revision]);
  const points = activity?.minutes ?? [];
  return (
    <section>
      <h1>Активность</h1>
      <label>
        Период
        <select
          value={period}
          onChange={(e) => setPeriod(Number(e.target.value))}
        >
          <option value={30}>30 минут</option>
          <option value={60}>1 час</option>
          <option value={180}>3 часа</option>
          <option value={720}>12 часов</option>
          <option value={1440}>24 часа</option>
        </select>
      </label>
      {error && <p role="alert">{error}</p>}
      {activity && (
        <>
          <div className="totals">
            <div>
              Запросы
              <strong>{points.reduce((sum, p) => sum + p.requests, 0)}</strong>
            </div>
            <div>
              Вложения
              <strong>
                {points.reduce((sum, p) => sum + p.attachments, 0)}
              </strong>
            </div>
          </div>
          {points.some((p) => p.requests || p.attachments) && (
            <table>
              <thead>
                <tr>
                  <th>Время</th>
                  <th>Запросы</th>
                  <th>Вложения</th>
                </tr>
              </thead>
              <tbody>
                {points
                  .filter((p) => p.requests || p.attachments)
                  .reverse()
                  .map((p) => (
                    <tr key={p.time}>
                      <td>{date(p.time)}</td>
                      <td>{p.requests}</td>
                      <td>{p.attachments}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </section>
  );
}

type Item = {
  id: number;
  chat_title: string | null;
  chat_id: string;
  created_at: string;
  input: string | null;
};
type Journal = { items: Item[]; total: number };
type Detail = {
  messages: string[];
  response: string | null;
  created_at: string;
};

function Dialogues({ revision }: ReadProps) {
  const [filter, setFilter] = useState({ query: "", scope: "all", page: 0 });
  const [list, setList] = useState<Journal>();
  const [selected, setSelected] = useState<Item>();
  const [detail, setDetail] = useState<Detail>();
  const [error, setError] = useState("");
  useEffect(() => {
    let current = true;
    setError("");
    if (selected) {
      setDetail(undefined);
      api<Detail>("/api/dialogues/" + selected.id)
        .then((value) => {
          if (current) setDetail(value);
        })
        .catch((e) => {
          if (current) setError(errorText(e));
        });
    } else {
      setList(undefined);
      api<Journal>("/api/dialogues/search", filter)
        .then((value) => {
          if (current) setList(value);
        })
        .catch((e) => {
          if (current) setError(errorText(e));
        });
    }
    return () => {
      current = false;
    };
  }, [filter, selected, revision]);
  if (selected)
    return (
      <section>
        <button onClick={() => setSelected(undefined)}>К журналу</button>
        <h1>{selected.chat_title || selected.chat_id}</h1>
        <p className="muted">{date(selected.created_at)}</p>
        {error && <p role="alert">{error}</p>}
        {detail && (
          <>
            <h2>Сообщения</h2>
            {detail.messages.map((text, index) => (
              <p key={index} className="message">
                {text || "Без текста"}
              </p>
            ))}
            <h2>Ответ Зари</h2>
            <p className="message">{detail.response || "Нет ответа"}</p>
          </>
        )}
      </section>
    );
  return (
    <section>
      <h1>Журнал диалогов</h1>
      <form
        className="search"
        onSubmit={(event) => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          setFilter({
            query: String(data.get("query")),
            scope: String(data.get("scope")),
            page: 0,
          });
        }}
      >
        <label>
          Поиск
          <input
            type="search"
            name="query"
            maxLength={120}
            defaultValue={filter.query}
          />
        </label>
        <label>
          Чаты
          <select name="scope" defaultValue={filter.scope}>
            <option value="all">Все</option>
            <option value="group">Группы</option>
            <option value="private">Личные</option>
          </select>
        </label>
        <button className="primary">Найти</button>
      </form>
      {error && <p role="alert">{error}</p>}
      {list && (
        <>
          {!list.items.length && <p className="muted">Диалогов нет</p>}
          {list.items.map((item) => (
            <button
              className="entry"
              key={item.id}
              onClick={() => setSelected(item)}
            >
              <strong>{item.chat_title || item.chat_id}</strong>
              <span className="muted">{date(item.created_at)}</span>
              <span>{item.input || "Без текста"}</span>
            </button>
          ))}
          {list.total > 20 && (
            <div className="action-bar">
              <button
                disabled={filter.page === 0}
                onClick={() => setFilter({ ...filter, page: filter.page - 1 })}
              >
                Назад
              </button>
              <span>
                {filter.page + 1} из {Math.ceil(list.total / 20)}
              </span>
              <button
                disabled={(filter.page + 1) * 20 >= list.total}
                onClick={() => setFilter({ ...filter, page: filter.page + 1 })}
              >
                Далее
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function Panel({ revision }: ReadProps) {
  const [tab, setTab] = useState("Обзор");
  useEffect(() => {
    let last = 0;
    function activity(event: Event) {
      if (!event.isTrusted || document.hidden || Date.now() - last < 15_000)
        return;
      const target = event.target;
      if (!(target instanceof Element) || !target.closest(".portal")) return;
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
    return () => {
      for (const event of events)
        document.removeEventListener(event, activity, true);
    };
  }, []);
  return (
    <main className="portal">
      <header>
        <Brand />
        <button onClick={() => void lock()}>Заблокировать</button>
      </header>
      <nav aria-label="Разделы">
        {["Обзор", "Диалоги", "Устройства"].map((name) => (
          <button
            key={name}
            aria-current={tab === name ? "page" : undefined}
            onClick={() => setTab(name)}
          >
            {name}
          </button>
        ))}
      </nav>
      {tab === "Обзор" ? (
        <Overview revision={revision} />
      ) : tab === "Диалоги" ? (
        <Dialogues revision={revision} />
      ) : (
        <Devices revision={revision} />
      )}
    </main>
  );
}

function App({ mode, revision }: { mode: Access; revision: number }) {
  if (mode === "open") return <Panel revision={revision} />;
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
start((mode, revision) =>
  flushSync(() => root.render(<App mode={mode} revision={revision} />)),
);
