// Run against a temporary local database. Does not touch the owner's credentials or settings.
const { chromium } = require(
  process.env.ZARYA_PLAYWRIGHT_MODULE || "playwright",
);
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs/promises");
const path = require("node:path");
const crypto = require("node:crypto");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "..");
const output = path.join(root, "test-results", process.env.ZARYA_BROWSER_OUTPUT || ".");
const origin = "http://127.0.0.1:8791";
const password = crypto.randomBytes(24).toString("hex");
let server;
let browser;
let stderr = "";
const errors = [];

async function start(data) {
  server = spawn(
    process.env.ZARYA_PYTHON || path.join(
      root,
      ".venv",
      process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
    ),
    [path.join(root, "tests", "telegram_fixture_server.py")],
    {
      cwd: root,
      windowsHide: true,
      env: {
        ...process.env,
        ZARYA_DATA_DIR: data,
        ZARYA_PORT: "8791",
        ZARYA_DEV_UI: "0",
      },
      stdio: ["ignore", "ignore", "pipe"],
    },
  );
  server.stderr.on("data", (chunk) => {
    stderr += chunk.toString();
  });
  for (let i = 0; i < 80; i++) {
    if (server.exitCode !== null) throw new Error(`Server exited: ${stderr}`);
    try {
      if ((await fetch(`${origin}/healthz`)).ok) return;
    } catch {}
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Server timeout: ${stderr}`);
}
async function stop() {
  if (server && server.exitCode === null) {
    const ended = once(server, "exit");
    server.kill();
    await ended;
  }
}

async function navigate(page, name) {
  await page.locator("#main-navigation").waitFor({ state: "attached" });
  const toggle = page.locator(".mobile-nav-toggle");
  if (
    (await toggle.isVisible()) &&
    (await toggle.getAttribute("aria-expanded")) === "false"
  ) {
    await toggle.click();
  }
  await page
    .getByRole("navigation", { name: "Основная навигация" })
    .getByRole("button", { name: new RegExp("^" + name) })
    .click();
}
async function openSettingsSection(page, title) {
  const section = page.locator(".settings-section").filter({
    has: page.locator(".settings-section-title", { hasText: title }),
  });
  if ((await section.getAttribute("open")) === null)
    await section.locator("summary").first().click();
  return section;
}

(async () => {
  await fs.mkdir(output, { recursive: true });
  await fs.mkdir(path.join(root, "data"), { recursive: true });
  const data = await fs.mkdtemp(path.join(root, "data", "browser-smoke-"));
  await start(data);
  browser = await chromium.launch({
    headless: true,
    channel: process.env.ZARYA_BROWSER_CHANNEL || undefined,
  });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
  });
  const page = await context.newPage();
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(origin);
  await page.getByRole("heading", { name: "Настройка доступа" }).waitFor();
  await page.screenshot({
    path: path.join(output, "setup.png"),
    fullPage: true,
  });
  const token = (
    await fs.readFile(path.join(data, "bootstrap-token.txt"), "utf8")
  ).trim();
  await page.getByLabel("Одноразовый ключ").fill(token);
  await page.getByLabel("Новый пароль администратора").fill(password);
  await page.getByRole("button", { name: "Создать доступ →" }).click();
  await page.getByRole("heading", { name: "Обзор", exact: true }).waitFor();
  await navigate(page, "Интеграции");
  await page.getByRole("heading", { name: "VPN Switcher" }).waitFor();
  await page.getByRole("button", { name: "Настроить", exact: true }).click();
  await page.getByRole("checkbox", { name: "Включить интеграцию" }).setChecked(false);
  await page.getByRole("combobox", { name: "Текст уведомлений" }).selectOption("short");
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await page.getByText("Настройки сохранены.").waitFor();
  await page.getByRole("combobox", { name: "Событие" }).selectOption("offer");
  await page.getByRole("button", { name: "Сформировать пример" }).click();
  await page.getByText("Сервер в Польше доступен.", { exact: false }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Подтвердить переход" }).isDisabled(), true);
  await page.getByRole("button", { name: "Все интеграции" }).click();
  await page.getByText("Выключена · Требуется подключение", { exact: true }).waitFor();
  await navigate(page, "Обзор");
  assert.equal(await page.getByText(/Перенос на VPS|Локальный режим|ЭТАП 09/).count(), 0);
  await page.locator(".profile-end").getByText("Версии").click();
  await page.locator(".profile-end").getByText(/схема.*настройки/).waitFor();
  const period = page.locator(".activity-heading button");
  await period.first().click();
  await page.keyboard.press("ArrowRight");
  await period.nth(1).evaluate(b => { if (b !== document.activeElement) throw Error("Period focus"); });
  await page.keyboard.press("Space");
  await page.locator('.activity-heading button[data-state="on"]').filter({hasText:"1 ч"}).waitFor();
  for (const width of [375, 403, 428, 472, 768, 1280, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    assert.deepEqual(await period.evaluateAll(buttons => buttons.map(b => {
      const text = b.querySelector(".rt-SegmentedControlItemLabelActive");
      const range = document.createRange();
      range.selectNodeContents(text);
      return range.getClientRects().length === 1 && text.scrollWidth <= b.clientWidth;
    })), [true,true,true,true,true]);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  }
  await page.setViewportSize({width:1440,height:1000});
  await page.locator(".profile-art img").evaluate((img) => img.decode());
  await page.screenshot({
    path: path.join(output, "overview.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "overview-mobile.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Telegram и доступ");
  await page.getByText("Тестовый собеседник", { exact: true }).waitFor();
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: /^Разрешить:/ }).click();
  await page.getByText("Разрешён", { exact: true }).waitFor();
  await page.screenshot({
    path: path.join(output, "telegram-access.png"),
    fullPage: true,
  });
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: /^Отозвать доступ:/ }).click();
  await page.getByText("Отозван", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Группы", exact: true }).click();
  await page.getByText("Тестовая группа друзей", { exact: true }).waitFor();
  page.once("dialog", dialog => dialog.accept());
  await page.getByRole("button", { name: /^Разрешить:/ }).click();
  await page.getByText("Разрешён", { exact: true }).waitFor();
  const batches = page.getByRole("checkbox", { name: /^Серии сообщений в группе/ });
  assert.equal(await batches.isChecked(), true);
  await batches.click();
  await page.getByText("Серии в этой группе выключены.", { exact: true }).waitFor();
  await page.getByRole("checkbox", { name: /^Серии сообщений в группе/, checked: false }).waitFor();
  await page.setViewportSize({ width: 360, height: 800 });
  await page.screenshot({
    path: path.join(output, "telegram-mobile.png"),
    fullPage: true,
  });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Настройки");
  await navigate(page, "Диалоги");
  await page.getByText("Ответ готов", { exact: true }).waitFor();
  const journalSearch = page.getByLabel("Поиск по журналу");
  await journalSearch.fill("нет такого диалога 564487");
  await journalSearch.press("Enter");
  await page.getByText("Совпадений нет", { exact: true }).waitFor();
  await journalSearch.fill("");
  await page.locator("button.entry").first().waitFor();
  const avatarDetailRoute = /\/api\/dialogues\/\d+$/;
  await page.route(avatarDetailRoute, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    assert.equal(typeof body.timing.stages.model_ms, "number");
    // Numeric visual fixture: backend timing boundaries have separate Python tests.
    body.timing = {
      status: "complete", attempts: 2,
      stages: { queue_ms: 0, claim_ms: 340, model_ms: 2100, telegram_ms: 75,
                outbox_wait_ms: 1800, total_first_reply_ms: 4321 },
    };
    body.snapshot.avatar_profile = {
      user_id: "77",
      name: "Тестовый профиль",
      available_count: 12,
      analysed_indices: [1, 2],
      has_more: true,
      list_changed: true,
      listing_truncated: false,
      state: "completed",
      error: null,
      observations: {
        descriptions: ["Красный геометрический рисунок", "Иллюстрация кота"],
        uncertainty: "",
      },
    };
    assert.equal(body.snapshot.retrieval.mode, "shadow");
    // Synthetic populated comparison verifies the rendered metadata states.
    body.snapshot.retrieval.graph = {
      facts: [{ id: 7, version: 2, reasons: ["accepted_reply", "query_match"] }],
      episodes: [{ id: 9, reasons: ["related_episode"] }],
      conflicts: [3], reply_messages: [1000], chars: 640,
    };
    body.snapshot.topic_context = [
      {
        message_id: 1001, event_id: 10, name: "Тестовый участник",
        text: "Встречу перенесли на 20:00", forwarded: false, received_at: 1800000000,
      },
    ];
    body.snapshot.task_state = {
      fields: [
        { kind: "constraint", message_id: 1002, quote: "Документов для поездки нет" },
        { kind: "status", message_id: 1003, quote: "Гостиницу забронировали" },
      ],
    };
    await route.fulfill({ response, json: body });
  });
  await page
    .locator(".dialog-item")
    .filter({ has: page.getByText("Ответ готов", { exact: true }) })
    .first()
    .locator("button.entry")
    .click();
  await page
    .getByText("Части ответа и доставка", { exact: true })
    .waitFor();
  await page.getByText("Контекст и источники", { exact: true }).click();
  await page.getByText("Состав персональных окон", { exact: true }).click();
  await page.getByText(/Текущее сообщение входит в предел/).waitFor();
  await page.getByText("Хронология топика", { exact: true }).click();
  await page.getByText("Встречу перенесли на 20:00", { exact: true }).waitFor();
  const taskState = page.locator("details").filter({
    has: page.locator("summary").filter({ hasText: /^Состояние задачи$/ }),
  }).last();
  await taskState.locator("summary").click();
  await taskState.getByText("Ограничение · сообщение 1002", { exact: true }).waitFor();
  await taskState.getByText("Документов для поездки нет", { exact: true }).waitFor();
  await taskState.getByText("Текущий статус · сообщение 1003", { exact: true }).waitFor();
  await taskState.getByText("Гостиницу забронировали", { exact: true }).waitFor();
  const budgetSummary = page.getByText(/^Вместимость контекста ·/);
  await budgetSummary.click();
  await page.getByText("Состав входа", { exact: true }).click();
  await page.getByText("Не выполнялся", { exact: true }).waitFor();
  await budgetSummary.scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "budget-fit-desktop.png") });
  await page.setViewportSize({ width: 360, height: 800 });
  await budgetSummary.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "budget-fit-mobile.png") });
  await page.getByText("Подсчёт API", { exact: true }).evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(output, "budget-fit-mobile-composition.png") });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({ path: path.join(output, "participant-dialogue-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "participant-dialogue-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByText("Показать этапы времени", { exact: true }).click();
  await page.getByText("4,3 с", { exact: true }).waitFor();
  await page.getByText(/Были повторные попытки/).waitFor();
  assert.ok(await page.getByText("Нет измерения", { exact: true }).count());
  await page.screenshot({ path: path.join(output, "timings-dialogue-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  await page.screenshot({ path: path.join(output, "timings-dialogue-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page
    .getByText("Аватарки выбранного собеседника", { exact: true })
    .click();
  await page
    .getByText("№ 1: Красный геометрический рисунок", { exact: true })
    .waitFor();
  await page.screenshot({
    path: path.join(output, "avatar-context.png"),
    fullPage: true,
  });
  await page.unroute(avatarDetailRoute);
  await page.getByText("Подбор памяти · теневое сравнение", { exact: true }).click();
  await page.getByText(/Ответ использует прежний подбор/).waitFor();
  await page.getByText("Причины выбора", { exact: true }).last().click();
  await page.getByText(/Факт #7: связь с проверенным реплаем/).waitFor();
  await page.screenshot({ path: path.join(output, "retrieval-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
  await page.screenshot({ path: path.join(output, "retrieval-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page
    .getByText("Показать использованные сообщения", { exact: true })
    .click();
  const [recordedResponse] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().endsWith("/api/dialogues/replay") &&
        r.request().method() === "POST",
    ),
    page
      .getByRole("button", { name: "Проверить сохранённый ответ", exact: true })
      .click(),
  ]);
  assert.equal(recordedResponse.status(), 200);
  const recordedData = await recordedResponse.json();
  assert.equal(recordedData.mode, "recorded");
  await page.getByRole("status").filter({ hasText: "Тест №" }).waitFor();
  await page.screenshot({
    path: path.join(output, "dialogues.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "dialogues-mobile.png"),
    fullPage: true,
  });
  await page
    .getByRole("button", {
      name: "Новый запрос к модели (платно)",
      exact: true,
    })
    .click();
  await page.getByText(/предел: 2500 токенов/).waitFor();
  const [paidResponse] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().endsWith("/api/dialogues/replay") &&
        r.request().method() === "POST",
    ),
    page
      .getByRole("button", { name: "Выполнить платный запрос", exact: true })
      .click(),
  ]);
  assert.equal(paidResponse.status(), 200);
  const paidData = await paidResponse.json();
  assert.equal(paidData.mode, "paid");
  assert.notEqual(paidData.id, recordedData.id);
  assert.equal(
    paidData.parts.every((p) => p.state === "test_only"),
    true,
  );
  await page.getByRole("status").filter({ hasText: "Тест №" }).waitFor();
  await page.route("**/api/dialogues/replay", (route) =>
    route.fulfill({
      status: 409,
      contentType: "application/json",
      body: JSON.stringify({ detail: "Тестовая ошибка replay" }),
    }),
  );
  await page
    .getByRole("button", { name: "Проверить сохранённый ответ", exact: true })
    .click();
  await page
    .getByRole("alert")
    .filter({ hasText: "Тестовая ошибка replay" })
    .waitFor();
  await page.waitForTimeout(5500);
  assert.equal(
    await page
      .getByRole("alert")
      .filter({ hasText: "Тестовая ошибка replay" })
      .count(),
    1,
  );
  await page.unroute("**/api/dialogues/replay");
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Обзор");
  await page.route(avatarDetailRoute, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    body.snapshot.verbatim_quote = true;
    body.call = null;
    await route.fulfill({ response, json: body });
  });
  await navigate(page, "Диалоги");
  await page.locator(".dialog-item").first()
    .locator("button.entry").click();
  await page.getByText("Цитата копируется напрямую.", { exact: false }).waitFor();
  await page.getByText("Модель и расход", { exact: true }).click();
  await page.getByText("Без вызова модели", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Новый запрос к модели (платно)", exact: true }).isDisabled(), true);
  await page.unroute(avatarDetailRoute);
  // Hold the previous listing until a newer detail poll has reported invalidation.
  let releaseList;
  const gate = new Promise(resolve => { releaseList = resolve; });
  await page.route("**/api/dialogues?*", async route => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({response});
  });
  await page.route(avatarDetailRoute, async route => {
    const response = await route.fetch();
    const body = await response.json();
    body.snapshot.invalidated = true;
    body.response = null;
    body.snapshot.incoming.text = "";
    await route.fulfill({response, json:body});
  });
  const invalidation = page.waitForResponse(avatarDetailRoute);
  await page.getByLabel("Обновить список").click();
  await invalidation;
  releaseList();
  await page.locator(".dialog-trace").getByText(/Содержимое этой записи очищено/).waitFor();
  assert.equal(await page.locator(".entry[aria-expanded=true] .dialogue-preview").innerText(),
    "Содержимое очищено");
  await page.unroute("**/api/dialogues?*");
  await page.unroute(avatarDetailRoute);
  await navigate(page, "Медиа");
  await page.getByLabel("Тип материала", { exact: true }).selectOption("photo");
  await page.getByText("Готово", { exact: true }).first().waitFor();
  await page.locator(".media-row").first().click();
  assert.equal(
    await page
      .locator(".media-entry")
      .first()
      .locator(".media-inline-detail")
      .count(),
    1,
  );
  await page.getByRole("heading", { name: "Что видно", exact: true }).waitFor();
  await page.getByText("Книжный клуб", { exact: true }).waitFor();
  await page.locator(".photo-grid img").evaluate((img) => img.decode());
  await page.screenshot({
    path: path.join(output, "photos.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "photos-mobile.png"),
    fullPage: true,
  });
  await page.getByLabel("Область", { exact: true }).selectOption("private");
  await page
    .getByText("По этим фильтрам материалов пока нет.", { exact: true })
    .waitFor();
  assert.equal(
    await page.getByRole("heading", { name: "Что видно", exact: true }).count(),
    0,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Интернет");
  await page.getByText("Завершено", { exact: true }).first().waitFor();
  await page.locator(".photo-row").first().click();
  await page
    .getByRole("heading", { name: "Результат проверки", exact: true })
    .waitFor();
  await page
    .getByText("Проверяемое утверждение · Подтверждается", { exact: true })
    .waitFor();
  assert.equal(
    await page
      .getByRole("link", { name: "Источник 1 ↗", exact: true })
      .getAttribute("href"),
    "https://example.org/evidence",
  );
  await page.screenshot({
    path: path.join(output, "research.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page
    .locator("summary")
    .filter({ hasText: "Поисковые действия и расход" })
    .click();
  await page.screenshot({
    path: path.join(output, "research-mobile.png"),
    fullPage: true,
  });
  // UI-only YouTube evidence fixture; actual retrieval/routing is covered in Python tests.
  await page.route(/\/api\/research\/\d+$/, async (route) => {
    const response = await route.fetch();
    const detail = await response.json();
    detail.sources.push({
      id: 77,
      url: "https://www.youtube.com/watch?v=eXcLD3We2tw",
      title: "Тестовый YouTube-ролик",
      coverage: "youtube_transcript",
      text: "Описание автора и сохранённый фрагмент речи.",
      error: null,
      youtube: {
        channel: "Тестовый канал",
        duration_seconds: 3661,
        chapters: [
          { seconds: 0, title: "Вступление" },
          { seconds: 70, title: "Обсуждение" },
        ],
        transcript_status: "available",
        transcript_language: "ru",
        transcript_automatic: true,
        transcript_truncated: true,
        description_truncated: true,
        diagnostics: [{ step: "captions", code: "captions_empty" }],
      },
    });
    detail.sources.push(
      {
        id: 78,
        url: "https://x.com/i/status/1000000000000000001",
        title: "Тестовый пост X",
        coverage: "x_post_text",
        text: "Выбранный пост и цитата",
        error: null,
        x_post: {
          post_id: "1000000000000000001",
          quote_status: "available",
          parent_ids: ["1000000000000000002", "1000000000000000003"],
          thread_status: "partial",
        },
      },
      {
        id: 79,
        url: "https://x.com/i/status/1000000000000000004",
        title: "Превью X",
        coverage: "metadata_only",
        text: "Публичное описание",
        error: null,
        x_post: { post_id: "1000000000000000004" },
      },
      {
        id: 80,
        url: "https://x.com/i/status/1000000000000000005",
        title: "Сохранённое превью X",
        coverage: "metadata_only",
        text: "Ранее сохранённое описание",
        error: null,
      },
    );
    await route.fulfill({ response, json: detail });
  });
  await page
    .getByText("Субтитры: автоматические, ru", { exact: false })
    .waitFor();
  await page.getByText("Главы и таймкоды", { exact: true }).click();
  await page.getByText("1:10 — Обсуждение", { exact: true }).waitFor();
  await page.getByText("Диагностика загрузки YouTube", { exact: true }).click();
  await page.getByText("Цитата загружена · Предыдущих сообщений: 2 · ветка неполная").waitFor();
  await page.getByText("По ссылке X доступны только заголовок или описание страницы.").waitFor();
  await page.getByText("По ссылке доступны только заголовок или описание страницы.").waitFor();
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "youtube-mobile.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({
    path: path.join(output, "youtube.png"),
    fullPage: true,
  });
  await page.unroute(/\/api\/research\/\d+$/);
  const fixtureResearch = await page.request.get(`${origin}/fixture-research`);
  assert.equal(fixtureResearch.ok(), true);
  const lookupRow = page.locator(".photo-row").filter({ hasText: "о тестовом пропуске" });
  await lookupRow.getByText("Завершено", { exact: true }).waitFor();
  await lookupRow.click();
  await page.getByText("Найден официальный раздел · Вопрос 4", { exact: true }).waitFor();
  await page.locator("summary").filter({ hasText: "Поисковые действия и расход" }).click();
  await page.getByText("Дополнительная проверка · Завершено", { exact: true }).waitFor();
  assert.equal(
    await page.getByRole("link", { name: "Источник 2 ↗", exact: true }).getAttribute("href"),
    "https://example.org/agency/faq",
  );
  await page.screenshot({ path: path.join(output, "research-source-followup.png"), fullPage: true });
  await page.getByLabel("Область", { exact: true }).selectOption("private");
  await page
    .getByText("Для выбранных чатов исследований пока нет.", { exact: true })
    .waitFor();
  assert.equal(
    await page
      .getByRole("heading", { name: "Результат проверки", exact: true })
      .count(),
    0,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Медиа");
  await context.request.get(`${origin}/fixture-media`);
  const mediaLimits = page.getByText("Модели и ограничения обработки", { exact: true });
  await mediaLimits.click();
  await page.getByText(/до 3 вложений на обычный запрос/).waitFor();
  await page.getByText(/платно разобрать до 10 новых вложений/).waitFor();
  await mediaLimits.click();
  for (let attempt = 0; attempt < 80; attempt++) {
    const response = await context.request.get(
      `${origin}/api/media?scope=group`,
    );
    const listing = await response.json();
    if (listing.items?.some((item) => item.state === "completed")) break;
    await page.waitForTimeout(100);
  }
  await page.getByLabel("Тип материала", { exact: true }).selectOption("video");
  await page.getByRole("button", { name: "Обновить", exact: true }).click();
  await page.getByText("Видео · № 1", { exact: true }).waitFor();
  await page.locator(".media-row").first().click();
  await page
    .getByRole("heading", { name: "Расшифровка речи", exact: true })
    .waitFor();
  await page
    .getByText("Привет, это короткий ролик из книжного клуба.", { exact: true })
    .waitFor();
  await page.getByText("Выбранные кадры · 2", { exact: true }).click();
  await page
    .locator(".photo-grid img")
    .first()
    .evaluate((img) => img.decode());
  assert.equal(await page.locator(".photo-grid img").count(), 2);
  await page
    .getByText("События по выбранным кадрам · 2", { exact: true })
    .click();
  await page.getByText("В начале видна вывеска", { exact: true }).waitFor();
  await page.getByText("В конце — вход в магазин", { exact: true }).waitFor();
  await page.waitForTimeout(3200);
  assert.equal(
    await page
      .getByText("В конце — вход в магазин", { exact: true })
      .isVisible(),
    true,
  );
  await page.screenshot({
    path: path.join(output, "media.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "media-mobile.png"),
    fullPage: true,
  });
  await page.getByLabel("Область", { exact: true }).selectOption("private");
  await page
    .getByText("По этим фильтрам материалов пока нет.", { exact: true })
    .waitFor();
  assert.equal(
    await page
      .getByRole("heading", { name: "Расшифровка речи", exact: true })
      .count(),
    0,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Память");
  for (let n = 0; n < 80; n++) {
    const result = await page.request.get(`${origin}/fixture-summaries`);
    if ((await result.json()).ready) break;
    if (n === 79) throw new Error("Personal summary worker did not complete");
    await page.waitForTimeout(100);
  }
  const vaultCopy = page.getByText(/^Заметки памяти и предложенные правки/);
  await vaultCopy.waitFor();
  await page.getByText("Папка Obsidian не подключена на стороне Зари.", { exact: false }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Обновить синхронизацию" }).count(), 0);
  await vaultCopy.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(output, "summary-vault-copy-desktop.png") });
  await page.setViewportSize({ width: 360, height: 800 });
  await vaultCopy.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "summary-vault-copy-mobile.png") });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByLabel(/^Чат/).selectOption("-100");
  await page.getByLabel(/^Собеседник/).selectOption("42");
  const personalGraph = await page.request.get(`${origin}/api/memory/chats/-100/graph`);
  assert.equal(personalGraph.status(), 200);
  const personalGraphData = await personalGraph.json();
  const summaryNodes = personalGraphData.nodes.filter(n => n.kind === "participant_summary");
  assert.equal(summaryNodes.length, 3);
  assert.equal(personalGraphData.nodes.filter(n => n.kind === "participant_source").length, 15);
  for (const node of summaryNodes) {
    assert.equal(personalGraphData.edges.filter(e => e.source === node.id && e.type === "derived_from").length, 5);
  }
  const summaryVault = await page.request.get(`${origin}/api/memory/chats/-100/graph/vault`);
  assert.equal(summaryVault.status(), 200);
  assert.ok(summaryVault.headers()["content-type"].includes("application/zip"));
  assert.equal((await summaryVault.body()).subarray(0, 2).toString(), "PK");
  const graphCopy = page.getByText(/Приватный снимок выбранного чата:/);
  await graphCopy.waitFor();
  await graphCopy.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(output, "summary-graph-copy-desktop.png") });
  await page.setViewportSize({ width: 360, height: 800 });
  await graphCopy.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "summary-graph-copy-mobile.png") });
  await page.setViewportSize({ width: 1440, height: 1000 });
  const personal = page.getByRole("region", { name: "Недавний контекст собеседника" });
  await personal.getByText("Предел окна", { exact: true }).waitFor();
  await personal.getByText("Все оригиналы окна", { exact: true }).click();
  await personal.getByText(/^Сводки в этом окне/).click();
  await personal.getByText("Обсуждали совместную поездку, прогулки и планы на выходные.", { exact: true }).first().waitFor();
  await personal.getByText("Оригиналы блока", { exact: true }).first().click();
  await personal.getByText("Обработка и расход", { exact: true }).first().click();
  await personal.locator(".context-message").first().waitFor();
  await page.screenshot({ path: path.join(output, "participant-memory-desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "participant-memory-mobile.png"), fullPage: true });
  // Focused mobile captures remain readable even with long synthetic originals.
  await personal.getByText("Все оригиналы окна", { exact: true }).click();
  await personal.getByText("Оригиналы блока", { exact: true }).first().click();
  await personal.getByText("Заменено сводками / блоков", { exact: true }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "summary-coverage-mobile.png") });
  await personal.getByText("Обработка и расход", { exact: true }).first().scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "summary-ledger-mobile.png") });
  await personal.getByText(/^Оригиналы без сводки/).click();
  await personal.getByText(/^Оригиналы без сводки/).scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "summary-originals-mobile.png") });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page
    .getByText("Любит Python и проверять источники.", { exact: true })
    .waitFor();
  await page
    .getByRole("button", { name: "Редактировать", exact: true })
    .click();
  await page
    .getByLabel("Текст записи")
    .fill("Любит Python, Rust и проверять источники.");
  await page
    .getByRole("button", { name: "Сохранить запись", exact: true })
    .click();
  await page
    .getByText("Запись обновлена. Следующие ответы учтут изменение.", {
      exact: true,
    })
    .waitFor();
  await page
    .getByText("Загружаем профиль чата…", { exact: true })
    .waitFor({ state: "hidden" });
  await page
    .getByText("Любит Python, Rust и проверять источники.", { exact: true })
    .waitFor();
  await page.screenshot({
    path: path.join(output, "memory.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "memory-mobile.png"),
    fullPage: true,
  });
  await page
    .getByRole("button", { name: "События и сводки", exact: true })
    .click();
  await page.waitForTimeout(250);
  await page.screenshot({
    path: path.join(output, "memory-summaries-mobile.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "Собеседники", exact: true }).click();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Удалить", exact: true }).click();
  await page
    .getByText("Запись удалена. Зависимый контекст очищен.", { exact: true })
    .waitFor();
  await page
    .getByText("Загружаем профиль чата…", { exact: true })
    .waitFor({ state: "hidden" });
  assert.equal(
    await page
      .getByText("Любит Python, Rust и проверять источники.", { exact: true })
      .count(),
    0,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Настройки");
  const findSetting = page.getByLabel("Найти настройку");
  await findSetting.fill("Имя собеседницы");
  const searchName = page.locator("label[data-field=display_name] input");
  const savedName = await searchName.inputValue();
  await searchName.fill("   ");
  await findSetting.fill("Модель");
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await page.locator("label[data-field=display_name] input:focus:invalid").waitFor({timeout:3000});
  assert.equal(await findSetting.inputValue(), "");
  await searchName.fill(savedName);
  for (const key of ["persona", "participant_summary_prompt"]) {
    const textarea = page.locator("label[data-field=" + key + "] textarea");
    const original = await textarea.inputValue();
    await findSetting.fill(key);
    await textarea.fill("   ");
    await findSetting.fill("Фото");
    await page.getByRole("button", { name: "Сохранить настройки" }).click();
    await page.locator("label[data-field=" + key + "] textarea:focus:invalid").waitFor({timeout:3000});
    assert.equal(await findSetting.inputValue(), "");
    await textarea.fill(original);
  }
  await searchName.fill("Тест поиска");
  await findSetting.fill("");
  await page.locator(".settings-save-bar .rt-SegmentedControlItem").last().click();
  assert.equal(await page.locator("label[data-field]:visible").count(), 1);
  page.once("dialog", dialog => dialog.accept());
  await page.locator(".settings-save-bar").getByText("Отменить", {exact:true}).click();
  assert.equal(await searchName.inputValue(), savedName);
  await openSettingsSection(page, "Близкий человек");
  await openSettingsSection(page, "Память");
  assert.equal(await page.getByLabel("Подбор долговременной памяти").inputValue(), "shadow");
  const depth = page.getByLabel(/^Последних человеческих сообщений/);
  assert.equal(await depth.inputValue(), "20");
  for (const invalid of ["0", "101", "2.5"]) {
    await depth.fill(invalid);
    assert.equal(await depth.evaluate((input) => input.checkValidity()), false);
  }
  await depth.fill("7");
  const topicPilot = page.getByLabel(/^Хронология топика · ID тестовой группы/);
  assert.equal(await topicPilot.inputValue(), "");
  await topicPilot.fill("100");
  assert.equal(await topicPilot.evaluate((input) => input.checkValidity()), false);
  await topicPilot.fill("-1001234");
  assert.equal(await topicPilot.evaluate((input) => input.checkValidity()), true);
  await page.getByLabel(/^Персональные сводки сообщений/).selectOption("off");
  const depthSave = page.waitForResponse((response) => response.url().endsWith("/api/settings") && response.request().method() === "PUT");
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  assert.equal((await depthSave).ok(), true);
  await page.reload();
  await navigate(page, "Настройки");
  await openSettingsSection(page, "Память");
  assert.equal(await depth.inputValue(), "7");
  assert.equal(await topicPilot.inputValue(), "-1001234");
  assert.equal(await page.getByLabel(/^Персональные сводки сообщений/).inputValue(), "off");
  await depth.fill("20");
  await topicPilot.fill("");
  await page.getByLabel(/^Персональные сводки сообщений/).selectOption("on");
  const depthRestore = page.waitForResponse((response) => response.url().endsWith("/api/settings") && response.request().method() === "PUT");
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  assert.equal((await depthRestore).ok(), true);
  await page.locator(".settings-save-bar:not(.is-sticky)").waitFor();
  assert.equal(await page.locator(".settings-save-bar").evaluate((el) => getComputedStyle(el).position), "static");
  await page.getByText("E5 ищет по смыслу в доступной истории до 90", { exact: false }).waitFor();
  await page.screenshot({ path: path.join(output, "retrieval-settings.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  await page.screenshot({ path: path.join(output, "retrieval-settings-mobile.png"), fullPage: true });
  await page.getByText("Инструкция персональной саммаризации", { exact: true }).click();
  await page.getByLabel(/^Инструкция для сводок/).scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "summary-instruction-mobile.png") });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByLabel(/^Инструкция для сводок/).scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "summary-instruction-desktop.png") });
  await openSettingsSection(page, "Интернет");
  await page.getByText("Вопросы и содержательные просьбы по умолчанию проходят", { exact: false }).waitFor();
  await page.screenshot({ path: path.join(output, "research-routing-settings.png"), fullPage: true });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  await page.screenshot({ path: path.join(output, "research-routing-settings-mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.getByLabel("Подбор долговременной памяти").selectOption("graph");
  const graphSave = page.waitForResponse((response) =>
    response.url().endsWith("/api/settings") && response.request().method() === "PUT",
  );
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  assert.equal((await graphSave).ok(), true);
  await page.reload();
  await navigate(page, "Настройки");
  await openSettingsSection(page, "Память");
  assert.equal(await page.getByLabel("Подбор долговременной памяти").inputValue(), "graph");
  await page.getByLabel("Подбор долговременной памяти").selectOption("shadow");
  const shadowSave = page.waitForResponse((response) =>
    response.url().endsWith("/api/settings") && response.request().method() === "PUT",
  );
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  assert.equal((await shadowSave).ok(), true);
  await openSettingsSection(page, "Близкий человек");
  await page.getByLabel("Как к тебе обращаться").fill("Тестовый владелец");
  await navigate(page, "Обзор");
  await navigate(page, "Настройки");
  const ownerSection = await openSettingsSection(page, "Близкий человек");
  assert.equal(
    await page.getByLabel("Как к тебе обращаться").inputValue(),
    "Тестовый владелец",
  );
  await page.getByLabel("Ник в Telegram").fill("not a valid username");
  await ownerSection.locator("summary").first().click();
  let invalidPuts = 0;
  const countPut = (request) => {
    if (request.url().endsWith("/api/settings") && request.method() === "PUT")
      invalidPuts++;
  };
  page.on("request", countPut);
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await page.getByLabel("Ник в Telegram").waitFor({ state: "visible" });
  await page.waitForFunction(() =>
    document.activeElement?.matches("input:invalid"),
  );
  assert.equal(
    await page
      .getByLabel("Ник в Telegram")
      .evaluate((el) => el === document.activeElement),
    true,
  );
  assert.equal(invalidPuts, 0);
  await page.getByLabel("Ник в Telegram").fill("");
  const mediaSection = await openSettingsSection(page, "Голос и видео");
  await mediaSection.getByText("Лимиты обработки", { exact: true }).click();
  await page.getByLabel("Максимум кадров").fill("0");
  await mediaSection.getByText("Лимиты обработки", { exact: true }).click();
  await mediaSection.locator("summary").first().click();
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await page.getByLabel("Максимум кадров").waitFor({ state: "visible" });
  await page.waitForFunction(() =>
    document.activeElement?.matches("input:invalid"),
  );
  assert.equal(
    await page
      .getByLabel("Максимум кадров")
      .evaluate((el) => el === document.activeElement),
    true,
  );
  assert.equal(invalidPuts, 0);
  page.off("request", countPut);
  await page.getByLabel("Максимум кадров").fill("24");
  assert.equal(
    await page.getByLabel("Глубина обработки кадров").inputValue(),
    "medium",
  );
  await page.getByLabel("Глубина обработки кадров").selectOption("high");
  let releaseSave;
  const saving = new Promise((resolve) => {
    releaseSave = resolve;
  });
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() === "PUT") await saving;
    await route.continue();
  });
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  assert.equal(
    await page.getByLabel("Как к тебе обращаться").isDisabled(),
    true,
  );
  releaseSave();
  await page.getByRole("status").waitFor();
  await page.unroute("**/api/settings");
  await page.reload();
  await navigate(page, "Настройки");
  assert.equal(
    await page.getByLabel("Как к тебе обращаться").inputValue(),
    "Тестовый владелец",
  );
  assert.equal(
    await page.getByLabel("Глубина обработки кадров").inputValue(),
    "high",
  );
  const other = await context.newPage();
  await other.goto(origin);
  await navigate(other, "Настройки");
  await openSettingsSection(other, "Близкий человек");
  await openSettingsSection(page, "Близкий человек");
  await other.getByLabel("Как к тебе обращаться").fill("Вторая вкладка");
  await page.getByLabel("Как к тебе обращаться").fill("После сохранения");
  await page.getByRole("button", { name: "Сохранить настройки" }).click();
  await page.getByRole("status").waitFor();
  await other.getByRole("button", { name: "Сохранить настройки" }).click();
  await other
    .getByRole("alert")
    .filter({ hasText: "другой вкладке" })
    .waitFor();
  await other.close();
  await page.screenshot({
    path: path.join(output, "settings.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  const mobileMenu = page.locator(".mobile-nav-toggle");
  assert.equal(await page.locator("#main-navigation").isVisible(), false);
  await mobileMenu.focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.locator("#main-navigation").isVisible(), true);
  await page.keyboard.press("Escape");
  assert.equal(
    await mobileMenu.evaluate((el) => el === document.activeElement),
    true,
  );
  assert.equal(await mobileMenu.getAttribute("aria-expanded"), "false");
  await navigate(page, "Обзор");
  await page.waitForFunction(() => document.activeElement?.tagName === "H1");
  assert.equal(
    await page.locator("h1").evaluate((el) => el === document.activeElement),
    true,
  );
  await navigate(page, "Настройки");
  await page.screenshot({
    path: path.join(output, "mobile.png"),
    fullPage: true,
  });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Поведение");
  await page.getByLabel("Настроение и план действий").selectOption("on");
  await page
    .getByRole("button", { name: "Активировать поведение", exact: true })
    .click();
  await page
    .getByText("Настройки поведения сохранены", { exact: true })
    .waitFor();
  await fetch(`${origin}/fixture-behavior?kind=addressed`);
  await page.getByText("Тёплая", { exact: true }).waitFor();
  await page.getByLabel(/^Чат/).selectOption("-100");
  await page.getByLabel("Режим инициативы").selectOption("shadow");
  await page.getByLabel("Шанс инициативы, %").fill("100");
  await page
    .getByRole("button", { name: "Сохранить инициативу", exact: true })
    .click();
  await fetch(`${origin}/fixture-behavior?kind=ambient`);
  await page.getByText("Заря предложила ответить", { exact: true }).waitFor();
  await page.getByText("Заря предложила ответить", { exact: true }).click();
  await page
    .getByText("О, вот это сюжетный поворот", { exact: true })
    .waitFor();
  await page.getByLabel("Шанс инициативы, %").fill("5");
  await page.waitForTimeout(5200);
  assert.equal(await page.getByLabel("Шанс инициативы, %").inputValue(), "5");
  assert.equal(
    await page.evaluate(() => {
      const e = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(e);
      return e.defaultPrevented;
    }),
    true,
  );
  await page
    .getByRole("button", { name: "Сохранить инициативу", exact: true })
    .click();
  await page
    .getByText("Настройка инициативы сохранена", { exact: true })
    .waitFor();
  await page
    .getByRole("button", {
      name: "Остановить ответы и реакции во всех чатах",
      exact: true,
    })
    .waitFor({ state: "visible" });
  await page.waitForTimeout(200);
  await page.screenshot({
    path: path.join(output, "behavior.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "behavior-mobile.png"),
    fullPage: true,
  });
  await page
    .getByRole("button", {
      name: "Сбросить настроение: Тестовый собеседник, чат -100, топик 0",
      exact: true,
    })
    .click();
  await page
    .getByText("Настроение этого разговора сброшено", { exact: true })
    .waitFor();
  await page.getByLabel("Выразительность").selectOption("expressive");
  let samePageDialogs = 0;
  const samePageDialog = async (dialog) => {
    samePageDialogs++;
    await dialog.accept();
  };
  page.on("dialog", samePageDialog);
  await navigate(page, "Поведение");
  page.off("dialog", samePageDialog);
  assert.equal(samePageDialogs, 0);
  let guardedTransition = false;
  page.once("dialog", async (dialog) => {
    guardedTransition = true;
    await dialog.dismiss();
  });
  await navigate(page, "Эксплуатация");
  assert.equal(guardedTransition, true);
  assert.equal(
    await page.getByLabel("Выразительность").inputValue(),
    "expressive",
  );
  await page.keyboard.press("Escape");

  await page
    .getByRole("button", {
      name: "Остановить ответы и реакции во всех чатах",
      exact: true,
    })
    .click();
  await page
    .getByText("Новые ответы и реакции остановлены", { exact: true })
    .waitFor();
  await page
    .getByRole("button", { name: "Активировать поведение", exact: true })
    .click();
  await page.getByRole("alert").filter({ hasText: "другой вкладке" }).waitFor();
  assert.equal(
    await page.getByLabel("Выразительность").inputValue(),
    "expressive",
  );
  await page
    .getByRole("button", { name: "Загрузить актуальные значения", exact: true })
    .click();
  await page.getByLabel("Область").selectOption("private");
  await page.getByLabel(/^Чат/).selectOption("42");
  assert.equal(
    await page.getByLabel("Режим инициативы", { exact: true }).count(),
    0,
  );
  await navigate(page, "Эксплуатация");
  await page
    .getByRole("heading", { name: "Расходы по направлениям", exact: true })
    .waitFor();
  await page.getByLabel("Период", { exact: true }).selectOption("30");
  await page
    .getByRole("heading", { name: "Очереди сейчас", exact: true })
    .waitFor();
  await page.getByRole("button", { name: "По моделям", exact: true }).click();
  await page
    .getByRole("button", { name: "Оценить: Характер и краткость", exact: true })
    .click();
  await page
    .getByLabel("Результат проверки", { exact: true })
    .selectOption("passed");
  await page
    .getByLabel("Заметка к проверке", { exact: true })
    .fill("Синтетическая браузерная проверка, не оценка живого поведения");
  page.once("dialog", (dialog) => dialog.dismiss());
  await page.getByRole("button", { name: "Обновить", exact: true }).click();
  assert.equal(
    await page.getByLabel("Заметка к проверке", { exact: true }).inputValue(),
    "Синтетическая браузерная проверка, не оценка живого поведения",
  );
  await page
    .getByRole("button", { name: "Сохранить оценку", exact: true })
    .click();
  await page.getByText("Оценка сохранена", { exact: true }).waitFor();
  await page
    .getByText("Характер и краткость · Пройдено", { exact: true })
    .waitFor();
  await page
    .getByRole("button", { name: "Настроить порог", exact: true })
    .click();
  await page.getByLabel("Порог за 30 дней, USD", { exact: true }).fill("5");
  await page
    .getByRole("button", { name: "Сохранить порог", exact: true })
    .click();
  await page.getByText("Порог сохранён", { exact: true }).waitFor();
  await page.getByRole("heading", { name: "Время текстовых ответов", exact: true }).waitFor();
  await page.getByText("Этапы времени · среднее / P95", { exact: true }).click();
  const timingSection = page.locator(".timing-diagnostics");
  assert.equal(await timingSection.locator("details").getAttribute("open"), "");
  await page.getByRole("button", { name: "Обновить", exact: true }).click();
  await page.getByRole("heading", { name: "Время текстовых ответов", exact: true }).waitFor();
  assert.equal(await timingSection.locator("details").getAttribute("open"), "");
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({
    path: path.join(output, "pilot.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 360, height: 800 });
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: path.join(output, "pilot-mobile.png"),
    fullPage: true,
  });
  await page.getByLabel("Область", { exact: true }).selectOption("private");
  await page
    .getByRole("heading", { name: "Журнал вызовов", exact: true })
    .waitFor();
  let budgetReady = false;
  for (let i = 0; i < 80; i++) {
    const result = await context.request.get(`${origin}/fixture-budget`);
    budgetReady = (await result.json()).ready;
    if (budgetReady) break;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  assert.equal(budgetReady, true);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await navigate(page, "Диалоги");
  await page.locator(".dialog-item").first().locator("button.entry").click();
  const blocked = page.getByText(/Запрос генерации не отправлен/);
  await blocked.waitFor();
  await page.getByText("Контекст и источники", { exact: true }).click();
  await page.getByText(/^Вместимость контекста ·/).click();
  await page.getByText("2 000 000 токенов", { exact: true }).waitFor();
  await blocked.scrollIntoViewIfNeeded();
  await page.screenshot({ path: path.join(output, "budget-blocked-desktop.png") });
  await page.setViewportSize({ width: 360, height: 800 });
  await blocked.evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.screenshot({ path: path.join(output, "budget-blocked-mobile.png") });
  await page.getByText("Подсчёт API", { exact: true }).evaluate(el => el.scrollIntoView({ block: "start" }));
  await page.waitForTimeout(200);
  await page.screenshot({ path: path.join(output, "budget-blocked-mobile-count.png") });
  await stop();
  await start(data);
  await page.reload();
  await page.getByRole("heading", { name: "Вход в панель" }).waitFor();
  await page.screenshot({
    path: path.join(output, "login-mobile.png"),
    fullPage: true,
  });
  await page.getByLabel("Пароль", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Войти →" }).click();
  await navigate(page, "Настройки");
  assert.equal(
    await page.getByLabel("Как к тебе обращаться").inputValue(),
    "После сохранения",
  );
  const prompts = page.locator(".configuration-panel");
  const promptText = prompts.getByRole("textbox", { name: /^Текст промпта/ });
  const promptSelect = prompts.getByLabel("Фрагмент", { exact: true });
  const readPrompts = async () => (await context.request.get(`${origin}/api/configuration/prompts`)).json();
  const originalPackage = await readPrompts();
  const testIdentity = "  Синтетическая роль для браузерной проверки\n" + "д".repeat(160);
  const testMemory = "\nСинтетическая инструкция памяти.\n ";
  await prompts.getByRole("button", { name: "Редактировать промпты" }).click();
  await promptText.fill(testIdentity);
  page.once("dialog", (dialog) => dialog.dismiss());
  await prompts.getByRole("button", { name: "Закрыть редактор" }).click();
  assert.equal(await promptText.inputValue(), testIdentity);
  await promptSelect.selectOption("memory.extract");
  await promptText.fill(testMemory);
  await promptSelect.selectOption("dialogue.identity");
  assert.equal(await promptText.inputValue(), testIdentity);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await prompts.locator(".prompt-editor").screenshot({ path: path.join(output, "prompt-editor-mobile.png") });
  await prompts.getByRole("button", { name: "Сохранить черновик" }).click();
  await prompts.getByText(/^Черновик сохранён/).waitFor();
  assert.deepEqual(await readPrompts(), originalPackage);
  await page.reload();
  await navigate(page, "Настройки");
  await prompts.getByRole("button", { name: "Продолжить черновик" }).click();
  assert.equal(await promptText.inputValue(), testIdentity);
  await promptSelect.selectOption("memory.extract");
  assert.equal(await promptText.inputValue(), testMemory);
  await prompts.locator(".prompt-editor").getByRole("button", { name: "Сравнить изменения" }).click();
  const comparison = prompts.locator(".configuration-comparison:not(.prompt-editor)");
  const changedFragment = comparison.getByLabel("Изменённый фрагмент");
  await changedFragment.selectOption("Инструкции/dialogue.identity.md");
  assert.deepEqual(
    await comparison.locator(".configuration-text").allTextContents(),
    [originalPackage.fragments["dialogue.identity"], testIdentity],
  );
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await comparison.screenshot({ path: path.join(output, "prompt-compare-mobile.png") });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await comparison.screenshot({ path: path.join(output, "prompt-compare-desktop.png") });
  const activate = comparison.getByRole("button", { name: "Активировать выпуск", exact: true });
  assert.equal(await activate.isEnabled(), false);
  await comparison.getByRole("checkbox").check();
  await activate.click();
  await prompts.getByText(`Выпуск №${originalPackage.version + 1} активирован`).waitFor();
  const activePackage = await readPrompts();
  assert.equal(activePackage.version, originalPackage.version + 1);
  assert.equal(activePackage.fragments["dialogue.identity"], testIdentity);
  assert.equal(activePackage.fragments["memory.extract"], testMemory);
  await prompts.getByText(/^История выпусков/).click();
  await prompts.getByRole("button", { name: `Подготовить откат к выпуску №${originalPackage.version}` }).click();
  await comparison.getByRole("checkbox").check();
  await comparison.getByRole("button", { name: "Активировать откат" }).click();
  await prompts.getByText(`Выпуск №${originalPackage.version + 2} активирован`).waitFor();
  assert.deepEqual(await readPrompts(), { ...originalPackage, version: originalPackage.version + 2 });

  await prompts.getByRole("button", { name: "Редактировать промпты" }).click();
  await promptText.fill("Черновик на старой основе");
  await prompts.getByRole("button", { name: "Сохранить черновик" }).click();
  await prompts.getByText(/^Черновик сохранён/).waitFor();
  const session = await (await context.request.get(`${origin}/api/session`)).json();
  const settings = await (await context.request.get(`${origin}/api/settings`)).json();
  const updated = await context.request.put(`${origin}/api/settings`, {
    headers: { Origin: origin, "X-CSRF-Token": session.csrf },
    data: { expected_version: settings.version, settings: { ...settings.settings, owner_name: "Новый выпуск" } },
  });
  assert.equal(updated.ok(), true);
  await prompts.locator(".prompt-editor").getByRole("button", { name: "Сравнить изменения" }).click();
  await comparison.getByText(/^Активный выпуск изменился/).waitFor();
  assert.equal(await activate.isEnabled(), false);
  assert.equal(await comparison.locator(".configuration-text").count(), 3);
  assert.equal(await comparison.getByText("Черновик на старой основе").isVisible(), true);
  await page.getByRole("button", { name: "Выйти ↗" }).click();
  await page.getByRole("heading", { name: "Вход в панель" }).waitFor();
  assert.deepEqual(errors, []);
  console.log(
    "Browser smoke passed: setup, access, dialogue/replay, settings/conflict, photos, research, media, memory, behavior/mood/reset/reaction/shadow/chance/polling/draft/stop/conflict/mobile360, pilot/filters/review/draft/threshold/mobile360, restart/login/logout, prompt editor/draft/activation/rollback/conflict/mobile360. Telegram and OpenAI adapters are synthetic; zero external calls.",
  );
})()
  .catch((error) => {
    console.error(error);
    process.exitCode = 1;
  })
  .finally(async () => {
    if (browser) await browser.close();
    await stop();
  });
