import { ConfigurationPanel } from "./ConfigurationPanel";
import {
  StrictMode,
  useLayoutEffect,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { createRoot } from "react-dom/client";
import {
  api,
  ApiError,
  type Session,
  type Settings,
  type Snapshot,
  type Status,
} from "./api";
import { SegmentedControl, Theme } from "@radix-ui/themes";
import {
  DashboardIcon,
  ChatBubbleIcon,
  BarChartIcon,
  MixerHorizontalIcon,
  PaperPlaneIcon,
  FaceIcon,
  ReaderIcon,
  GlobeIcon,
  ImageIcon,
  ComponentInstanceIcon,
  ExitIcon,
} from "@radix-ui/react-icons";
import "@radix-ui/themes/src/components/segmented-control.css";
import "./style.css";
import { TelegramPanel } from "./TelegramPanel";
import { DialoguePanel } from "./DialoguePanel";
import { MemoryPanel } from "./MemoryPanel";
import { ResearchPanel } from "./ResearchPanel";
import { MediaPanel } from "./MediaPanel";
import { BehaviorPanel } from "./BehaviorPanel";
import { PilotPanel } from "./PilotPanel";
import { OverviewActivity } from "./OverviewActivity";
import { SettingsSection, revealInvalidField } from "./SettingsSection";
import { IntegrationsPanel } from "./IntegrationsPanel";

import "./panel.css";

function Mark() {
  return (
    <svg className="mark" viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <circle cx="20" cy="20" r="16" stroke="currentColor" strokeWidth="1" />
      <path
        d="M20 3L23.5 16.5L37 20L23.5 23.5L20 37L16.5 23.5L3 20L16.5 16.5Z"
        fill="currentColor"
      />
    </svg>
  );
}
const portraitUrl = new URL("./assets/zarya-avatar-v1.png", import.meta.url)
  .href;
function Portrait({ className = "" }: { className?: string }) {
  return (
    <img
      className={`portrait ${className}`}
      src={portraitUrl}
      alt=""
      width={256}
      height={256}
    />
  );
}
const errorText = (error: unknown) =>
  error instanceof Error ? error.message : "Нет связи с сервером";

function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [connectionError, setConnectionError] = useState("");
  async function loadSession() {
    setConnectionError("");
    try {
      setSession(await api<Session>("session"));
    } catch (error) {
      setConnectionError(errorText(error));
    }
  }
  useEffect(() => {
    void loadSession();
  }, []);
  if (connectionError)
    return (
      <div className="login-wrap">
        <div className="login-card">
          <Mark />
          <h1>Нет связи с Зарёй</h1>
          <p>{connectionError}</p>
          <button onClick={() => void loadSession()}>Повторить</button>
        </div>
      </div>
    );
  if (!session) return <div className="loading">Подключаемся к панели…</div>;
  if (!session.authenticated)
    return <Login session={session} onLogin={setSession} />;
  return <Panel session={session} onExit={() => void loadSession()} />;
}

function Login({
  session,
  onLogin,
}: {
  session: Session;
  onLogin: (session: Session) => void;
}) {
  const [password, setPassword] = useState("");
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      onLogin(
        await api<Session>(
          session.setup_required ? "setup" : "login",
          "POST",
          session.setup_required
            ? { password, token: token.trim() }
            : { password },
        ),
      );
    } catch (error) {
      setError(errorText(error));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="login-wrap">
      <section className="login-card">
        <div className="brand">
          <Portrait className="portrait-small" />
          <span>Заря</span>
        </div>
        <h1>
          {session.setup_required ? "Настройка доступа" : "Вход в панель"}
        </h1>
        <p className="muted">
          {session.setup_required
            ? "Создай пароль администратора для доступа к панели."
            : "Доступ для администратора"}
        </p>
        <form onSubmit={submit}>
          {session.setup_required && (
            <label>
              Одноразовый ключ
              <input
                value={token}
                onChange={(e) => setToken(e.target.value)}
                type="password"
                required
                autoComplete="off"
              />
              <small>
                Открой <code>bootstrap-token.txt</code> в каталоге данных Зари.
                После настройки файл удалится.
              </small>
            </label>
          )}
          <label>
            {session.setup_required ? "Новый пароль администратора" : "Пароль"}
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              minLength={12}
              maxLength={128}
              required
              autoComplete={
                session.setup_required ? "new-password" : "current-password"
              }
            />
            {session.setup_required && (
              <small>
                От 12 символов. Это пароль панели, отдельно от Telegram.
              </small>
            )}
          </label>
          {error && (
            <p className="notice error" role="alert">
              {error}
            </p>
          )}
          <button className="primary full" disabled={busy}>
            {busy
              ? "Проверяем…"
              : session.setup_required
                ? "Создать доступ →"
                : "Войти →"}
          </button>
        </form>
      </section>
    </div>
  );
}

const sections = {
  overview: { title: "Обзор", icon: <DashboardIcon />, description: "" },
  settings: {
    title: "Настройки",
    icon: <MixerHorizontalIcon />,
    description: "Характер, модели и обработка сообщений.",
  },
  telegram: {
    title: "Telegram и доступ",
    icon: <PaperPlaneIcon />,
    description: "Подключение бота и разрешения групп и личных разговоров.",
  },
  integrations: {
    title: "Интеграции",
    icon: <ComponentInstanceIcon />,
    description: "",
  },
  dialogues: {
    title: "Диалоги",
    icon: <ChatBubbleIcon />,
    description: "Сообщения, ответы и доставка.",
  },
  memory: {
    title: "Память",
    icon: <ReaderIcon />,
    description: "Сведения о собеседниках, источники и сводки обсуждений.",
  },
  research: {
    title: "Интернет",
    icon: <GlobeIcon />,
    description: "Источники и результаты проверки утверждений.",
  },
  media: {
    title: "Медиа",
    icon: <ImageIcon />,
    description: "Обработка фото, речи и видео.",
  },
  behavior: {
    title: "Поведение",
    icon: <FaceIcon />,
    description: "Настроение, реакции и самостоятельное участие в чатах.",
  },
  pilot: {
    title: "Эксплуатация",
    icon: <BarChartIcon />,
    description: "Расходы, задержки и очереди.",
  },
};

const navigation = [
  "overview",
  "dialogues",
  "pilot",
  "settings",
  "telegram",
  "behavior",
  "memory",
  "research",
  "media",
  "integrations",
] as const;

function Panel({ session, onExit }: { session: Session; onExit: () => void }) {
  const [dialogId, setDialogId] = useState<number | null>(null);
  const [page, rawSetPage] = useState<keyof typeof sections>("overview");
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const pageHeading = useRef<HTMLHeadingElement>(null);
  const [memoryDirty, setMemoryDirty] = useState(false);
  const [promptDirty, setPromptDirty] = useState(false);
  function setPage(value: typeof page) {
    if (value !== page) {
      if (
        (memoryDirty || promptDirty) &&
        !window.confirm("Отменить несохранённые изменения?")
      )
        return;
      setMemoryDirty(false);
      setPromptDirty(false);
      if (value !== "dialogues") setDialogId(null);
      rawSetPage(value);
      window.scrollTo(0, 0);
    }
    if (mobileMenuOpen) {
      setMobileMenuOpen(false);
      requestAnimationFrame(() => pageHeading.current?.focus());
    }
  }
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [draft, setDraft] = useState<Settings | null>(null);
  const [status, setStatus] = useState<Status | null>(null);
  const form = useRef<HTMLFormElement>(null);
  const [term, setTerm] = useState("");
  const [changedOnly, setChangedOnly] = useState(false);
  const [conflict, setConflict] = useState<Snapshot | null>(null);
  const [saveMessage, setSaveMessage] = useState("");
  const [saveError, setSaveError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  function handleError(error: unknown) {
    if (error instanceof ApiError && error.status === 401) onExit();
    setError(errorText(error));
  }
  async function load() {
    setError("");
    setSaveError("");
    setSaveMessage("");
    try {
      const [saved, state] = await Promise.all([
        api<Snapshot>("settings"),
        api<Status>("status"),
      ]);
      setConflict(null);
      setSnapshot(saved);
      setDraft(saved.settings);
      setStatus(state);
    } catch (error) {
      handleError(error);
    }
  }
  useEffect(() => {
    void load();
  }, []);
  const dirty = Boolean(
    draft &&
    snapshot &&
    JSON.stringify(draft) !== JSON.stringify(snapshot.settings),
  );
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (dirty || memoryDirty || promptDirty) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, memoryDirty, promptDirty]);
  const keys = Object.keys(draft ?? {}) as (keyof Settings)[];
  const changed = keys.filter(
    (key) => draft?.[key] !== snapshot?.settings[key],
  );
  useLayoutEffect(() => {
    if (!form.current) return;
    for (const field of form.current.querySelectorAll<
      HTMLInputElement | HTMLTextAreaElement
    >("input:invalid,textarea:invalid")) {
      if (field.validity.customError && field.value.trim())
        field.setCustomValidity("");
    }
    const needle = term.trim().toLocaleLowerCase();
    for (const label of form.current.querySelectorAll<HTMLLabelElement>(
      "label[data-field]",
    )) {
      const key = label.dataset.field as keyof Settings;
      const section = label.closest(".settings-section");
      const text = [
        key,
        label.textContent,
        section?.querySelector(".settings-section-title")?.textContent,
        section?.querySelector(".settings-section-body > div:first-child p")
          ?.textContent,
      ].join(" ");
      label.hidden =
        (changedOnly && !changed.includes(key)) ||
        !text.toLocaleLowerCase().includes(needle);
      if (!label.hidden && (needle || changedOnly)) {
        for (
          let parent = label.parentElement;
          parent && parent !== form.current;
          parent = parent.parentElement
        ) {
          if (parent instanceof HTMLDetailsElement) parent.open = true;
        }
      }
    }
  }, [term, changedOnly, draft, snapshot, page]);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !snapshot || !draft) return;
    if (revealInvalidField(event.currentTarget)) {
      setTerm("");
      setChangedOnly(false);
      return;
    }
    setBusy(true);
    setConflict(null);
    setError("");
    setSaveError("");
    setSaveMessage("");
    try {
      const saved = await api<Snapshot>(
        "settings",
        "PUT",
        { expected_version: snapshot.version, settings: draft },
        session.csrf,
      );
      setSnapshot(saved);
      setDraft(saved.settings);
      setSaveMessage(
        "Выпуск настроек активирован. Новые операции используют его конфигурацию.",
      );
      try {
        setStatus(await api<Status>("status"));
      } catch (statusError) {
        if (statusError instanceof ApiError && statusError.status === 401)
          onExit();
        setSaveMessage(
          "Настройки сохранены; состояние подключения не обновилось.",
        );
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) onExit();
      setSaveError(errorText(error));
      if (error instanceof ApiError && error.status === 409) {
        try {
          setConflict(await api<Snapshot>("settings"));
        } catch (cause) {
          handleError(cause);
        }
      }
    } finally {
      setBusy(false);
    }
  }
  async function logout() {
    if (
      (dirty || memoryDirty || promptDirty) &&
      !window.confirm("Выйти без сохранения изменений?")
    )
      return;
    try {
      await api("logout", "POST", {}, session.csrf);
      onExit();
    } catch (error) {
      handleError(error);
    }
  }
  function change<K extends keyof Settings>(key: K, value: Settings[K]) {
    if (draft) setDraft({ ...draft, [key]: value });
    setSaveMessage("");
  }
  function sectionChanged(...keys: (keyof Settings)[]) {
    return Boolean(
      draft &&
      snapshot &&
      keys.some((key) => draft[key] !== snapshot.settings[key]),
    );
  }
  const modelName = (model: Settings["model"]) =>
    ({
      "gpt-6-luna": "GPT-6 Luna",
      "gpt-6.1-sol": "GPT-6.1 Sol",
      "gpt-6.2-sol": "GPT-6.2 Sol",
    })[model];
  const effortName = (effort: string) =>
    ({ low: "низкая", medium: "средняя", high: "высокая" })[effort] ?? effort;
  return (
    <div className="shell">
      <aside
        className="sidebar"
        onKeyDown={(event) => {
          if (event.key === "Escape" && mobileMenuOpen) {
            event.preventDefault();
            setMobileMenuOpen(false);
            menuButton.current?.focus();
          }
        }}
      >
        <div className="sidebar-heading">
          <div className="brand">
            <Mark />
            <span>Заря</span>
          </div>
          <button
            type="button"
            className="mobile-nav-toggle"
            ref={menuButton}
            aria-label={`Разделы. Текущий раздел: ${sections[page].title}`}
            aria-expanded={mobileMenuOpen}
            aria-controls="main-navigation"
            onClick={() => setMobileMenuOpen(!mobileMenuOpen)}
          >
            {sections[page].title}{" "}
            <span aria-hidden="true">{mobileMenuOpen ? "−" : "+"}</span>
            {dirty && <span className="mobile-dirty">Есть изменения</span>}
          </button>
        </div>
        <nav
          id="main-navigation"
          className={mobileMenuOpen ? "is-open" : ""}
          aria-label="Основная навигация"
        >
          {navigation.map((id) => (
            <button
              key={id}
              data-section={id}
              className={page === id ? "active" : ""}
              aria-current={page === id ? "page" : undefined}
              onClick={() => setPage(id)}
            >
              <span aria-hidden="true">{sections[id].icon}</span>
              {sections[id].title}
              {id === "settings" && dirty && (
                <i
                  className="unsaved"
                  role="img"
                  aria-label="Есть несохранённые изменения"
                />
              )}
            </button>
          ))}
          <button
            className="logout"
            onClick={() => void logout()}
            aria-label="Выйти ↗"
          >
            <ExitIcon aria-hidden="true" /> Выйти
          </button>
        </nav>
        {status && (
          <div className="sidebar-bottom">Версия {status.version}</div>
        )}
      </aside>
      <main>
        <div className="content" data-page={page}>
          <div className="page-heading">
            <h1 ref={pageHeading} tabIndex={-1}>
              {sections[page].title}
            </h1>
            {sections[page].description && (
              <p className="muted">{sections[page].description}</p>
            )}
          </div>
          {error && (
            <div className="notice error" role="alert">
              {error}{" "}
              <button
                className="text-button"
                onClick={() => {
                  if (
                    !dirty ||
                    window.confirm(
                      "Загрузить сохранённые настройки и отменить свои изменения?",
                    )
                  )
                    void load();
                }}
              >
                Загрузить заново
              </button>
            </div>
          )}
          {page === "telegram" ? (
            <TelegramPanel csrf={session.csrf} onUnauthorized={onExit} />
          ) : page === "integrations" ? (
            <IntegrationsPanel
              csrf={session.csrf}
              onUnauthorized={onExit}
              onDirty={setMemoryDirty}
            />
          ) : page === "dialogues" ? (
            <DialoguePanel
              initialId={dialogId}
              csrf={session.csrf}
              onUnauthorized={onExit}
            />
          ) : page === "memory" ? (
            <MemoryPanel
              csrf={session.csrf}
              onUnauthorized={onExit}
              onDirty={setMemoryDirty}
            />
          ) : page === "research" ? (
            <ResearchPanel onUnauthorized={onExit} />
          ) : page === "media" ? (
            <MediaPanel onUnauthorized={onExit} />
          ) : page === "behavior" ? (
            <BehaviorPanel
              csrf={session.csrf}
              onUnauthorized={onExit}
              onDirtyChange={setMemoryDirty}
            />
          ) : page === "pilot" ? (
            <PilotPanel
              csrf={session.csrf}
              onUnauthorized={onExit}
              onDirtyChange={setMemoryDirty}
            />
          ) : !status || !draft || !snapshot ? (
            <p>Загружаем настройки…</p>
          ) : page === "overview" ? (
            <OverviewActivity
              onUnauthorized={onExit}
              onAccess={() => setPage("telegram")}
              onSettings={() => setPage("settings")}
              onDialog={(id) => {
                setDialogId(id);
                setPage("dialogues");
              }}
              portrait={<Portrait />}
            />
          ) : (
            <>
              <form
                ref={form}
                onSubmit={save}
                noValidate
                className="settings-form"
              >
                <fieldset disabled={busy}>
                  <div
                    className={`save-bar settings-save-bar${dirty || busy ? " is-sticky" : ""}`}
                  >
                    <input
                      type="search"
                      placeholder="Найти настройку"
                      aria-label="Найти настройку"
                      value={term}
                      onChange={(e) => setTerm(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") e.preventDefault();
                      }}
                    />
                    <SegmentedControl.Root
                      aria-label="Показать поля"
                      value={changedOnly ? "changed" : "all"}
                      onValueChange={(value) =>
                        setChangedOnly(value === "changed")
                      }
                    >
                      <SegmentedControl.Item value="all">
                        Все
                      </SegmentedControl.Item>
                      <SegmentedControl.Item value="changed">
                        Изменённые · {changed.length}
                      </SegmentedControl.Item>
                    </SegmentedControl.Root>
                    <button
                      type="button"
                      disabled={!dirty}
                      onClick={() => {
                        if (
                          !window.confirm("Отменить все изменения параметров?")
                        )
                          return;
                        setDraft(snapshot.settings);
                        setChangedOnly(false);
                        setConflict(null);
                        setSaveError("");
                        setSaveMessage("");
                      }}
                    >
                      Отменить
                    </button>
                    <div
                      className="save-caption"
                      aria-live="polite"
                      aria-atomic="true"
                    >
                      <strong>
                        {busy
                          ? "Сохраняем…"
                          : dirty
                            ? "Есть несохранённые изменения"
                            : `Сохранено · версия ${snapshot.version}`}
                      </strong>
                      <small>
                        {saveError && dirty
                          ? "Сохранение не завершено. Изменения остались в черновике."
                          : dirty
                            ? "Сохраняются изменения во всех разделах."
                            : "Можно раскрыть нужный раздел и изменить параметры."}
                      </small>
                    </div>
                    <button className="primary" disabled={busy || !dirty}>
                      {busy ? "Сохраняем…" : "Сохранить настройки"}
                    </button>
                    {saveError && (
                      <div
                        className="notice error settings-save-feedback"
                        role="alert"
                      >
                        {saveError} Черновик остался в этой форме.{" "}
                        <button
                          type="button"
                          className="text-button"
                          onClick={() => {
                            if (
                              !dirty ||
                              window.confirm(
                                "Загрузить сохранённые настройки и отменить свои изменения?",
                              )
                            )
                              void load();
                          }}
                        >
                          Загрузить сохранённые настройки
                        </button>
                      </div>
                    )}
                    {saveMessage && (
                      <div
                        className="notice success settings-save-feedback"
                        role="status"
                      >
                        {saveMessage}
                      </div>
                    )}
                  </div>
                  {conflict && (
                    <section className="card comparison">
                      <h2>Сравнение с версией {conflict.version}</h2>
                      {keys
                        .filter((k) => conflict.settings[k] !== draft[k])
                        .map((k) => (
                          <div key={k}>
                            <strong>{k}</strong>
                            <p>На сервере · {String(conflict.settings[k])}</p>
                            <p>В черновике · {String(draft[k])}</p>
                          </div>
                        ))}
                    </section>
                  )}
                  <p className="empty-fields">Нет подходящих параметров</p>
                  <div className="settings-column">
                    <SettingsSection
                      title="Личность"
                      summary={`${draft.display_name} · ${{ balanced: "сбалансированный", warm: "тёплый", reserved: "сдержанный" }[draft.tone]} тон`}
                      changed={sectionChanged(
                        "display_name",
                        "tone",
                        "persona",
                      )}
                      initiallyOpen
                    >
                      <div>
                        <p>
                          Базовая манера общения. <br />
                          Применяется к новым операциям.
                        </p>
                      </div>
                      <div className="fields">
                        <label
                          data-field="display_name"
                          data-changed={
                            draft.display_name !==
                            snapshot.settings.display_name
                          }
                        >
                          Имя собеседницы
                          <input
                            value={draft.display_name}
                            onChange={(e) =>
                              change("display_name", e.target.value)
                            }
                            required
                            maxLength={40}
                          />
                        </label>
                        <label
                          data-field="tone"
                          data-changed={draft.tone !== snapshot.settings.tone}
                        >
                          Тон общения
                          <select
                            value={draft.tone}
                            onChange={(e) =>
                              change("tone", e.target.value as Settings["tone"])
                            }
                          >
                            <option value="balanced">Сбалансированный</option>
                            <option value="warm">Тёплый</option>
                            <option value="reserved">Сдержанный</option>
                          </select>
                        </label>
                        <label
                          data-field="persona"
                          data-changed={
                            draft.persona !== snapshot.settings.persona
                          }
                        >
                          Основа характера
                          <textarea
                            rows={5}
                            value={draft.persona}
                            onChange={(e) => change("persona", e.target.value)}
                            required
                            maxLength={4000}
                          />
                          <small>
                            Любопытство, привычки речи и отношение к
                            собеседникам. До 4000 символов. Полные инструкции
                            доступны в разделе «Промпты Зари». Сохранение формы
                            активирует новый выпуск.
                          </small>
                        </label>
                      </div>
                    </SettingsSection>
                    <SettingsSection
                      title="Близкий человек"
                      summary={
                        draft.owner_telegram_id
                          ? `${draft.owner_name || "Владелец"} · ID ${draft.owner_telegram_id}`
                          : "Владелец не указан"
                      }
                      changed={sectionChanged(
                        "owner_telegram_id",
                        "owner_username",
                        "owner_name",
                      )}
                    >
                      <div>
                        <p>
                          Кого Заря узнает как владельца. <br />
                          Это не пароль администратора.
                        </p>
                      </div>
                      <div className="fields">
                        <label
                          data-field="owner_telegram_id"
                          data-changed={
                            draft.owner_telegram_id !==
                            snapshot.settings.owner_telegram_id
                          }
                        >
                          Telegram ID
                          <input
                            value={draft.owner_telegram_id}
                            onChange={(e) =>
                              change("owner_telegram_id", e.target.value)
                            }
                            inputMode="numeric"
                            pattern="[1-9][0-9]{0,15}"
                            placeholder="Пока можно оставить пустым"
                          />
                          <small>
                            Постоянный числовой ID для узнавания владельца.
                            Разрешения на общение задаются отдельно.
                          </small>
                        </label>
                        <div className="field-row">
                          <label
                            data-field="owner_username"
                            data-changed={
                              draft.owner_username !==
                              snapshot.settings.owner_username
                            }
                          >
                            Ник в Telegram
                            <input
                              value={draft.owner_username}
                              onChange={(e) =>
                                change("owner_username", e.target.value)
                              }
                              placeholder="@username"
                              maxLength={33}
                              pattern="@?[A-Za-z0-9_]{1,32}"
                            />
                          </label>
                          <label
                            data-field="owner_name"
                            data-changed={
                              draft.owner_name !== snapshot.settings.owner_name
                            }
                          >
                            Как к тебе обращаться
                            <input
                              value={draft.owner_name}
                              onChange={(e) =>
                                change("owner_name", e.target.value)
                              }
                              placeholder="Твоё имя"
                              maxLength={80}
                            />
                          </label>
                        </div>
                      </div>
                    </SettingsSection>
                    <SettingsSection
                      title="Фото"
                      summary={`${draft.photo_enabled ? "Фоновый анализ включён" : "Фоновый анализ выключен"} · ${modelName(draft.photo_model)}`}
                      changed={sectionChanged("photo_enabled", "photo_model")}
                    >
                      <div>
                        <p>
                          Фото из разрешённых чатов пополняют контекст. Ответ в
                          группе появляется при обращении.
                        </p>
                        <small>
                          Настройки применяются к новым фото. Сохранённые
                          результаты остаются в журнале.
                        </small>
                      </div>
                      <div className="fields">
                        <label
                          data-field="photo_enabled"
                          data-changed={
                            draft.photo_enabled !==
                            snapshot.settings.photo_enabled
                          }
                        >
                          Фоновый анализ фото
                          <select
                            value={draft.photo_enabled ? "on" : "off"}
                            onChange={(e) =>
                              change("photo_enabled", e.target.value === "on")
                            }
                          >
                            <option value="on">Включён</option>
                            <option value="off">Выключен</option>
                          </select>
                          <small>
                            Выключение диалогов также останавливает новые
                            запросы анализа.
                          </small>
                        </label>
                        <label
                          data-field="photo_model"
                          data-changed={
                            draft.photo_model !== snapshot.settings.photo_model
                          }
                        >
                          Модель анализа фото
                          <select
                            value={draft.photo_model}
                            onChange={(e) =>
                              change(
                                "photo_model",
                                e.target.value as Settings["photo_model"],
                              )
                            }
                          >
                            <option value="gpt-6-luna">GPT-6 Luna</option>
                            <option value="gpt-6.1-sol">GPT-6.1 Sol</option>
                          </select>
                          <small>
                            Высокая глубина обработки фото и стикеров. Модель
                            диалога настраивается отдельно.
                          </small>
                        </label>
                      </div>
                    </SettingsSection>
                    <SettingsSection
                      title="Интернет"
                      summary={`${draft.research_enabled ? "Включён" : "Выключен"} · ${modelName(draft.research_model)} · ${effortName(draft.research_reasoning)} глубина`}
                      changed={sectionChanged(
                        "research_enabled",
                        "research_model",
                        "research_reasoning",
                      )}
                    >
                      <div>
                        <p>
                          Вопросы и содержательные просьбы по умолчанию проходят
                          через интернет, независимо от темы и свежести данных.
                          Приветствия, личная память и простые вычисления
                          остаются в диалоге. Явная просьба «без интернета»
                          отключает внешние обращения для этого вопроса.
                        </p>
                      </div>
                      <div className="fields">
                        <label
                          data-field="research_enabled"
                          data-changed={
                            draft.research_enabled !==
                            snapshot.settings.research_enabled
                          }
                        >
                          Поиск и проверка в интернете
                          <select
                            value={draft.research_enabled ? "on" : "off"}
                            onChange={(e) =>
                              change(
                                "research_enabled",
                                e.target.value === "on",
                              )
                            }
                          >
                            <option value="on">Включены</option>
                            <option value="off">Выключены</option>
                          </select>
                        </label>
                        <label
                          data-field="research_model"
                          data-changed={
                            draft.research_model !==
                            snapshot.settings.research_model
                          }
                        >
                          Модель исследования
                          <select
                            value={draft.research_model}
                            onChange={(e) =>
                              change(
                                "research_model",
                                e.target.value as Settings["research_model"],
                              )
                            }
                          >
                            <option value="gpt-6-luna">GPT-6 Luna</option>
                            <option value="gpt-6.1-sol">GPT-6.1 Sol</option>
                          </select>
                        </label>
                        <label
                          data-field="research_reasoning"
                          data-changed={
                            draft.research_reasoning !==
                            snapshot.settings.research_reasoning
                          }
                        >
                          Глубина обработки исследования
                          <select
                            value={draft.research_reasoning}
                            onChange={(e) =>
                              change(
                                "research_reasoning",
                                e.target
                                  .value as Settings["research_reasoning"],
                              )
                            }
                          >
                            <option value="low">Низкая</option>
                            <option value="medium">Средняя</option>
                            <option value="high">Высокая</option>
                          </select>
                          <small>
                            До трёх действий поиска. Модель финального ответа
                            задаётся отдельно. Более частый поиск добавляет
                            время и расход на ответы.
                          </small>
                        </label>
                      </div>
                    </SettingsSection>
                  </div>
                  <div className="settings-column">
                    <SettingsSection
                      initiallyOpen
                      title="Модель и диалог"
                      summary={`${draft.dialogue_enabled ? "Включены" : "Выключены"} · ${modelName(draft.model)} · ${effortName(draft.reasoning)} глубина`}
                      changed={sectionChanged(
                        "dialogue_enabled",
                        "model",
                        "reasoning",
                        "max_output_tokens",
                      )}
                    >
                      <div>
                        <p>
                          Применяется к новым операциям. Ключ хранится на
                          стороне Зари, отдельно от настроек.
                        </p>
                        <small>
                          {status.integrations.openai === "configured"
                            ? "Ключ настроен"
                            : "Ключ не настроен"}
                        </small>
                      </div>
                      <div className="fields">
                        <label
                          data-field="dialogue_enabled"
                          data-changed={
                            draft.dialogue_enabled !==
                            snapshot.settings.dialogue_enabled
                          }
                        >
                          Диалоги
                          <select
                            value={draft.dialogue_enabled ? "on" : "off"}
                            onChange={(e) =>
                              change(
                                "dialogue_enabled",
                                e.target.value === "on",
                              )
                            }
                          >
                            <option value="on">
                              Включены в разрешённых чатах
                            </option>
                            <option value="off">Выключены</option>
                          </select>
                        </label>
                        <label
                          data-field="model"
                          data-changed={draft.model !== snapshot.settings.model}
                        >
                          Модель
                          <select
                            value={draft.model}
                            onChange={(e) => {
                              const model = e.target.value as Settings["model"];
                              setDraft({
                                ...draft,
                                model,
                                reasoning:
                                  model === "gpt-6.2-sol"
                                    ? "low"
                                    : draft.reasoning,
                              });
                              setSaveMessage("");
                            }}
                          >
                            <option value="gpt-6-luna">GPT-6 Luna</option>
                            <option value="gpt-6.1-sol">GPT-6.1 Sol</option>
                            <option value="gpt-6.2-sol">GPT-6.2 Sol</option>
                          </select>
                        </label>
                        <label
                          data-field="reasoning"
                          data-changed={
                            draft.reasoning !== snapshot.settings.reasoning
                          }
                        >
                          Глубина обработки
                          <select
                            value={draft.reasoning}
                            onChange={(e) =>
                              change(
                                "reasoning",
                                e.target.value as Settings["reasoning"],
                              )
                            }
                          >
                            <option value="low">Низкая · обычный диалог</option>
                            <option value="medium">Средняя</option>
                            <option value="high">Высокая</option>
                          </select>
                        </label>
                        <details className="settings-advanced">
                          <summary>Лимиты обработки</summary>
                          <label
                            data-field="max_output_tokens"
                            data-changed={
                              draft.max_output_tokens !==
                              snapshot.settings.max_output_tokens
                            }
                          >
                            Предел выходных токенов
                            <input
                              type="number"
                              min={1000}
                              max={6000}
                              step={100}
                              required
                              value={draft.max_output_tokens}
                              onChange={(e) =>
                                change(
                                  "max_output_tokens",
                                  Number(e.target.value),
                                )
                              }
                            />
                            <small>
                              Включает скрытые reasoning tokens и текст ответа.
                              От 1000 до 6000. Этот предел резервируется при
                              проверке вместимости входа. Диагностика собранного
                              контекста показана в «Диалогах».
                            </small>
                          </label>
                        </details>
                      </div>
                    </SettingsSection>
                    <SettingsSection
                      title="Память"
                      summary={`${draft.memory_enabled ? "Фоновая включена" : "Фоновая выключена"} · окно ${draft.participant_context_messages} · сводки ${draft.memory_enabled && draft.participant_summaries_enabled ? "включены" : "выключены"}`}
                      changed={sectionChanged(
                        "memory_enabled",
                        "memory_model",
                        "memory_retrieval",
                        "participant_context_messages",
                        "topic_context_chat_id",
                        "participant_summaries_enabled",
                        "participant_summary_prompt",
                      )}
                    >
                      <div>
                        <p>
                          Общая для топиков группы, отдельная для лички.
                          Контекст — 90 дней, факты — до удаления с переоценкой.
                          Недавние сообщения подбираются отдельно по текущему
                          собеседнику и участникам цепочки ответов.
                        </p>
                      </div>
                      <div className="fields">
                        <label
                          data-field="participant_context_messages"
                          data-changed={
                            draft.participant_context_messages !==
                            snapshot.settings.participant_context_messages
                          }
                        >
                          Последних человеческих сообщений на собеседника
                          <input
                            type="number"
                            min={1}
                            max={100}
                            step={1}
                            required
                            value={draft.participant_context_messages}
                            onChange={(e) =>
                              change(
                                "participant_context_messages",
                                Number(e.target.value),
                              )
                            }
                          />
                          <small>
                            От 1 до 100, в каждом чате отдельно. Текущее
                            сообщение входит в предел; связанные ответы Зари
                            учитываются отдельно. Работает и при выключенной
                            фоновой памяти.
                          </small>
                        </label>
                        <label
                          data-field="topic_context_chat_id"
                          data-changed={
                            draft.topic_context_chat_id !==
                            snapshot.settings.topic_context_chat_id
                          }
                        >
                          Хронология топика · ID тестовой группы
                          <input
                            type="text"
                            pattern="-[1-9][0-9]{0,15}"
                            value={draft.topic_context_chat_id}
                            onChange={(e) =>
                              change(
                                "topic_context_chat_id",
                                e.target.value.trim(),
                              )
                            }
                          />
                          <small>
                            Оставьте пустым, чтобы выключить хронологию темы. В
                            разрешённой тестовой группе Заря учитывает до восьми
                            реплик текущего топика за сутки, в том числе без
                            реплая. Фоновая память для этого не нужна.
                          </small>
                        </label>
                        <label
                          data-field="participant_summaries_enabled"
                          data-changed={
                            draft.participant_summaries_enabled !==
                            snapshot.settings.participant_summaries_enabled
                          }
                        >
                          Персональные сводки сообщений
                          <select
                            value={
                              draft.participant_summaries_enabled ? "on" : "off"
                            }
                            disabled={!draft.memory_enabled}
                            onChange={(e) =>
                              change(
                                "participant_summaries_enabled",
                                e.target.value === "on",
                              )
                            }
                          >
                            <option value="on">Включены</option>
                            <option value="off">Выключены</option>
                          </select>
                          <small>
                            Фоновая модель сокращает независимые блоки из пяти
                            оригинальных сообщений одного человека в одном чате.
                            Используется только целый блок внутри окна; свежий
                            хвост и важные детали остаются оригиналами. Диалог
                            не ждёт обработки. Выключение сводок или фоновой
                            памяти сохраняет окно и возвращает оригиналы в новых
                            запросах.
                          </small>
                        </label>
                        <label
                          data-field="memory_enabled"
                          data-changed={
                            draft.memory_enabled !==
                            snapshot.settings.memory_enabled
                          }
                        >
                          Фоновая память
                          <select
                            value={draft.memory_enabled ? "on" : "off"}
                            onChange={(e) =>
                              change("memory_enabled", e.target.value === "on")
                            }
                          >
                            <option value="on">Включена</option>
                            <option value="off">Выключена</option>
                          </select>
                          <small>
                            Выключение останавливает новые разборы и
                            использование долговременных записей и персональных
                            сводок.
                          </small>
                        </label>
                        <label
                          data-field="memory_retrieval"
                          data-changed={
                            draft.memory_retrieval !==
                            snapshot.settings.memory_retrieval
                          }
                        >
                          Подбор долговременной памяти
                          <select
                            value={draft.memory_retrieval}
                            disabled={!draft.memory_enabled}
                            onChange={(e) =>
                              change(
                                "memory_retrieval",
                                e.target.value as Settings["memory_retrieval"],
                              )
                            }
                          >
                            <option value="legacy">Прежний</option>
                            <option value="shadow">Теневое сравнение</option>
                            <option value="graph">Графовый</option>
                            <option value="e5">Семантический (E5)</option>
                          </select>
                          <small>
                            Теневой режим сохраняет прежний ответ и сравнивает
                            подбор локально, без второго запроса к модели.
                            Графовый учитывает тему, проверенные реплаи и связи
                            памяти. E5 ищет по смыслу в доступной истории до 90
                            дней. Пока индекс готовится, работает графовый
                            подбор. Текущий результат и запасной режим видны в
                            «Диалоги».
                          </small>
                        </label>
                        <label
                          data-field="memory_model"
                          data-changed={
                            draft.memory_model !==
                            snapshot.settings.memory_model
                          }
                        >
                          Модель памяти
                          <select
                            value={draft.memory_model}
                            onChange={(e) =>
                              change(
                                "memory_model",
                                e.target.value as Settings["memory_model"],
                              )
                            }
                          >
                            <option value="gpt-6-luna">GPT-6 Luna</option>
                            <option value="gpt-6.1-sol">GPT-6.1 Sol</option>
                          </select>
                          <small>
                            Низкая глубина обработки. Пакет извлечения фактов —
                            до 20 сообщений; глубина персонального окна задаётся
                            отдельно. Сводки используют ту же модель с низкой
                            глубиной; их создание оплачивается отдельно,
                            повторное использование — без вызова модели.
                          </small>
                        </label>
                      </div>
                      <details className="timing-diagnostics">
                        <summary>Инструкция персональной саммаризации</summary>
                        <label
                          data-field="participant_summary_prompt"
                          data-changed={
                            draft.participant_summary_prompt !==
                            snapshot.settings.participant_summary_prompt
                          }
                        >
                          Инструкция для сводок
                          <textarea
                            rows={6}
                            maxLength={4000}
                            required
                            value={draft.participant_summary_prompt}
                            onChange={(e) =>
                              change(
                                "participant_summary_prompt",
                                e.target.value,
                              )
                            }
                          />
                          <small>
                            Применяется к новым блокам; готовые не
                            пересоздаются.
                          </small>
                        </label>
                      </details>
                    </SettingsSection>
                    <SettingsSection
                      title="Голос и видео"
                      summary={`${draft.media_enabled ? "Включены" : "Выключены"} · до ${draft.video_max_frames} кадров`}
                      changed={sectionChanged(
                        "media_enabled",
                        "asr_model",
                        "media_model",
                        "media_reasoning",
                        "voice_max_seconds",
                        "video_max_seconds",
                        "video_max_frames",
                      )}
                    >
                      <div>
                        <p className="muted">
                          Разбор по обращению. Длинные и внешние видео пока не
                          загружаются.
                        </p>
                      </div>
                      <div className="fields">
                        <label
                          data-field="media_enabled"
                          data-changed={
                            draft.media_enabled !==
                            snapshot.settings.media_enabled
                          }
                        >
                          Разбор медиа
                          <select
                            value={draft.media_enabled ? "on" : "off"}
                            onChange={(e) =>
                              change("media_enabled", e.target.value === "on")
                            }
                          >
                            <option value="on">Включён</option>
                            <option value="off">Выключен</option>
                          </select>
                        </label>
                        <label
                          data-field="asr_model"
                          data-changed={
                            draft.asr_model !== snapshot.settings.asr_model
                          }
                        >
                          Распознавание речи
                          <select
                            value={draft.asr_model}
                            onChange={(e) =>
                              change(
                                "asr_model",
                                e.target.value as Settings["asr_model"],
                              )
                            }
                          >
                            <option value="gpt-4o-mini-transcribe">
                              GPT-4o Mini Transcribe
                            </option>
                            <option value="gpt-4o-transcribe">
                              GPT-4o Transcribe
                            </option>
                          </select>
                        </label>
                        <label
                          data-field="media_model"
                          data-changed={
                            draft.media_model !== snapshot.settings.media_model
                          }
                        >
                          Модель анализа кадров
                          <select
                            value={draft.media_model}
                            onChange={(e) =>
                              change(
                                "media_model",
                                e.target.value as Settings["media_model"],
                              )
                            }
                          >
                            <option value="gpt-6-luna">GPT-6 Luna</option>
                            <option value="gpt-6.1-sol">GPT-6.1 Sol</option>
                          </select>
                        </label>
                        <label
                          data-field="media_reasoning"
                          data-changed={
                            draft.media_reasoning !==
                            snapshot.settings.media_reasoning
                          }
                        >
                          Глубина обработки кадров
                          <select
                            value={draft.media_reasoning}
                            onChange={(e) =>
                              change(
                                "media_reasoning",
                                e.target.value as Settings["media_reasoning"],
                              )
                            }
                          >
                            <option value="low">Низкая</option>
                            <option value="medium">Средняя</option>
                            <option value="high">Высокая</option>
                          </select>
                          <small>
                            Применяется к новым разборам видео, GIF и кружочков.
                          </small>
                        </label>
                        <details className="settings-advanced">
                          <summary>Лимиты обработки</summary>
                          <label
                            data-field="voice_max_seconds"
                            data-changed={
                              draft.voice_max_seconds !==
                              snapshot.settings.voice_max_seconds
                            }
                          >
                            Голосовые и аудио: предел, секунд
                            <input
                              type="number"
                              min={10}
                              max={300}
                              value={draft.voice_max_seconds}
                              onChange={(e) =>
                                change(
                                  "voice_max_seconds",
                                  Number(e.target.value),
                                )
                              }
                            />
                          </label>
                          <label
                            data-field="video_max_seconds"
                            data-changed={
                              draft.video_max_seconds !==
                              snapshot.settings.video_max_seconds
                            }
                          >
                            Видео: предел, секунд
                            <input
                              type="number"
                              min={5}
                              max={120}
                              value={draft.video_max_seconds}
                              onChange={(e) =>
                                change(
                                  "video_max_seconds",
                                  Number(e.target.value),
                                )
                              }
                            />
                          </label>
                          <label
                            data-field="video_max_frames"
                            data-changed={
                              draft.video_max_frames !==
                              snapshot.settings.video_max_frames
                            }
                          >
                            Максимум кадров
                            <input
                              type="number"
                              min={1}
                              max={32}
                              value={draft.video_max_frames}
                              onChange={(e) =>
                                change(
                                  "video_max_frames",
                                  Number(e.target.value),
                                )
                              }
                            />
                            <small>
                              Кадры примерно через 2 секунды с учётом лимита,
                              включая начало и конец при лимите от двух. 20 МиБ
                              на файл, до трёх вложений на запрос. Применяется к
                              новым разборам.
                            </small>
                          </label>
                        </details>
                      </div>
                    </SettingsSection>
                  </div>
                </fieldset>
              </form>
              <ConfigurationPanel
                csrf={session.csrf}
                dirty={dirty}
                currentVersion={snapshot.version}
                onUnauthorized={onExit}
                onChanged={() => void load()}
                onPromptDirtyChange={setPromptDirty}
              />
            </>
          )}
        </div>
      </main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Theme accentColor="crimson" grayColor="mauve" radius="large">
      <App />
    </Theme>
  </StrictMode>,
);
