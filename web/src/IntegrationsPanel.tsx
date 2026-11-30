import { useEffect, useState } from "react";
import { ApiError, api } from "./api";

type Style = "short" | "zarya";
type Integration = {
  id: string;
  name: string;
  description: string;
  configured: boolean;
  enabled: boolean;
  style: Style;
  revision: number;
  received?: number | null;
  fresh?: boolean;
  main?: string | null;
  health?: "up" | "down" | "unknown" | null;
  writable?: boolean | null;
};
type Example = { text: string; button: string | null; mode: "zarya" | "short" | "fallback" };

function connectionLabel(item: Integration) {
  if (!item.configured) return "Требуется подключение";
  if (!item.received) return "Ожидаем первый обмен";
  return item.fresh ? "Данные актуальны" : "Данные устарели";
}

export function IntegrationsPanel({
  csrf, onUnauthorized, onDirty,
}: {
  csrf: string | null;
  onUnauthorized: () => void;
  onDirty: (dirty: boolean) => void;
}) {
  const [items, setItems] = useState<Integration[] | null>(null);
  const [selected, setSelected] = useState<Integration | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [style, setStyle] = useState<Style>("zarya");
  const [sample, setSample] = useState("recovery");
  const [example, setExample] = useState<Example | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const dirty = Boolean(selected && (enabled !== selected.enabled || style !== selected.style));

  useEffect(() => { onDirty(dirty); }, [dirty, onDirty]);
  useEffect(() => { void load(); }, []);

  function showError(failure: unknown) {
    if (failure instanceof ApiError && failure.status === 401) onUnauthorized();
    setError(failure instanceof Error ? failure.message : "Не удалось выполнить запрос.");
  }

  async function load() {
    setError("");
    try {
      setItems(await api<Integration[]>("integrations"));
    } catch (failure) {
      showError(failure);
    }
  }

  function open(item: Integration) {
    setSelected(item);
    setEnabled(item.enabled);
    setStyle(item.style);
    setExample(null);
    setMessage("");
    setError("");
  }

  async function save() {
    if (!selected || busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const saved = await api<Integration>(`integrations/${selected.id}`, "PUT", {
        revision: selected.revision, enabled, style,
      }, csrf);
      setSelected(saved);
      setItems((old) => old?.map((item) => item.id === saved.id ? saved : item) ?? [saved]);
      setMessage("Настройки сохранены.");
    } catch (failure) {
      showError(failure);
    } finally {
      setBusy(false);
    }
  }

  async function preview() {
    if (!selected || previewing) return;
    setPreviewing(true);
    setExample(null);
    setError("");
    try {
      setExample(await api<Example>(`integrations/${selected.id}/preview`, "POST", {
        sample, style,
      }, csrf));
    } catch (failure) {
      showError(failure);
    } finally {
      setPreviewing(false);
    }
  }

  return (
    <>
      {error && <p className="notice" role="alert">{error}</p>}
      {!selected ? (
        <>
          {!items && (error
            ? <button onClick={() => void load()}>Повторить</button>
            : <p role="status">Загружаем интеграции…</p>)}
          {items?.length === 0 && <p>Интеграции пока не добавлены.</p>}
          <div className="cards">
            {items?.map((item) => (
              <section className="card" key={item.id}>
                <h2>{item.name}</h2>
                <p>{item.description}</p>
                <p className="muted">{item.enabled ? "Включена" : "Выключена"} · {connectionLabel(item)}</p>
                {item.received && <p className="muted">Последний обмен {new Date(item.received * 1000).toLocaleString("ru")}</p>}
                <button onClick={() => open(item)}>Настроить</button>
              </section>
            ))}
          </div>
        </>
      ) : (
        <div className="integration-settings">
          <div className="action-bar">
            <button disabled={busy || previewing} onClick={() => {
              if (!dirty || window.confirm("Отменить несохранённые изменения?")) {
                setSelected(null);
                void load();
              }
            }}>Все интеграции</button>
          </div>
          <section className="card">
            <h2>{selected.name}</h2>
            <p>{selected.enabled ? "Включена" : "Выключена"} · {connectionLabel(selected)}</p>
            {selected.main && <p>{selected.fresh ? "Основной сервер" : "Последний известный сервер"} — {selected.main}</p>}
            {selected.enabled && selected.fresh && selected.writable != null && (
              <p>{selected.writable ? "Подтверждение переключений доступно" : "ПК работает в режиме наблюдения"}</p>
            )}
            <p className="muted">Уведомления и предложения приходят в личный чат владельца.</p>
            <label className="integration-toggle">
              <input type="checkbox" checked={enabled} disabled={busy}
                onChange={(event) => setEnabled(event.target.checked)} />
              Включить интеграцию
            </label>
            <p className="muted">При отключении Заря приостанавливает уведомления и подтверждения. Проверки на ПК продолжаются.</p>
            <label>
              Текст уведомлений
              <select aria-label="Текст уведомлений" value={style} disabled={busy || previewing} onChange={(event) => {
                setStyle(event.target.value as Style);
                setExample(null);
              }}>
                <option value="zarya">В стиле Зари</option>
                <option value="short">Короткий</option>
              </select>
            </label>
            <div className="action-bar">
              <button className="primary" disabled={busy || !dirty} onClick={() => void save()}>
                {busy ? "Сохраняем…" : "Сохранить"}
              </button>
              <span role="status">{message}</span>
            </div>
          </section>
          <section className="card">
            <h2>Предпросмотр уведомления</h2>
            <label>
              Событие
              <select aria-label="Событие" value={sample} disabled={previewing} onChange={(event) => {
                setSample(event.target.value);
                setExample(null);
              }}>
                <option value="recovery">Маршрут восстановлен</option>
                <option value="failure">Маршрут недоступен</option>
                <option value="offer">Доступен избранный сервер</option>
                <option value="status">Ответ на /vpn</option>
              </select>
            </label>
            <p className="muted">Используются вымышленные данные. В Telegram ничего не отправится.
              {style === "zarya" && " В этом режиме возможен платный вызов модели."}</p>
            <button disabled={previewing} onClick={() => void preview()}>
              {previewing ? "Формируем…" : "Сформировать пример"}
            </button>
            {example && <div className="notice" role="status">
              <p>{example.text}</p>
              {example.button && <button disabled>{example.button}</button>}
              {example.mode === "fallback" && <p>Показан короткий вариант.</p>}
            </div>}
          </section>
        </div>
      )}
    </>
  );
}
