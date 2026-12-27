"use strict";
const $ = (id) => document.getElementById(id);
let config,
  jobs = [],
  selectedPreview,
  timer;
const statusNames = {
  queued: "排队中",
  running: "正在生成",
  paused: "已暂停",
  pausing: "本段完成后暂停",
  cancelled: "已取消",
  cancelling: "本段完成后取消",
  completed: "已完成",
  failed: "遇到错误",
  merging: "正在整理章节",
};
const kinds = {
  demo: "离线演示",
  bundle: "本地模型",
  openai: "兼容TTS",
  http: "HTTP语音",
  translation: "文本翻译",
};
const escapeHTML = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
function toast(message) {
  $("toast").textContent = message;
  $("toast").classList.add("show");
  clearTimeout(timer);
  timer = setTimeout(() => $("toast").classList.remove("show"), 5000);
}
async function api(url, body) {
  const r = await fetch(
    url,
    body === undefined
      ? { cache: "no-store" }
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
  );
  const data = await r.json().catch(() => {
    throw Error('服务未返回有效 JSON（HTTP ' + r.status + '）');
  });
  if (r.status === 401) {
    if (!$("login-dialog").open) $("login-dialog").showModal();
    throw new Error(data.error || "需要登录");
  }
  if (!r.ok) throw new Error(data.error || "请求失败");
  return data;
}
function go(tab) {
  document
    .querySelectorAll(".page")
    .forEach((e) => e.classList.toggle("active", e.id === tab));
  document
    .querySelectorAll(".nav")
    .forEach((e) => e.classList.toggle("active", e.dataset.tab === tab));
  $("page-name").textContent = {
    studio: "语音创作",
    books: "有声书工坊",
    models: "模型与连接",
    settings: "服务设置",
  }[tab];
}
document
  .querySelectorAll("[data-tab]")
  .forEach((e) => (e.onclick = () => go(e.dataset.tab)));
document
  .querySelectorAll("[data-go]")
  .forEach((e) => (e.onclick = () => go(e.dataset.go)));
document.querySelector(".bars").innerHTML = Array.from(
  { length: 35 },
  (_, i) =>
    `<b style="height:${8 + Math.abs(Math.sin(i * 1.9)) * Math.sin((Math.PI * (i + 1)) / 37) * 54}px"></b>`,
).join("");
function fileURL(j, name, download = false) {
  return `/files/${j.id}/${encodeURIComponent(name)}${download ? "?download=1" : ""}`;
}
function options(select, profiles) {
  const old = select.value;
  select.innerHTML =
    profiles
      .map(
        (p) =>
          `<option value="${escapeHTML(p.id)}">${escapeHTML(p.name)}</option>`,
      )
      .join("") || '<option value="">请先添加连接</option>';
  if (profiles.some((p) => p.id === old)) select.value = old;
}
async function loadConfig() {
  config = await api("/api/config");
  document.querySelectorAll(".tts-profiles").forEach((e) =>
    options(
      e,
      config.profiles.filter((p) => p.kind !== "translation"),
    ),
  );
  document.querySelectorAll(".translators").forEach((e) =>
    options(
      e,
      config.profiles.filter((p) => p.kind === "translation"),
    ),
  );
  if (!window.profilesLoaded) {
    $("preview-profile").value = $("book-profile").value =
      config.default_profile;
    window.profilesLoaded = true;
  }
  $("default-profile").value = config.default_profile;
  $("listen-host").value = config.network.host;
  $("listen-port").value = config.network.port;
  $("software-path").textContent = config.software_dir;
  $("data-path").textContent = config.data_dir;
  $("version").textContent = config.version;
  const active = config.active_network;
  $("active-address").textContent =
    `当前实际监听：${active.host}:${active.port}。保存的新配置：${config.network.host}:${config.network.port}。`;
  $("engine-info").textContent = config.engine.decoder
    ? `${config.engine.model_name} · ${config.engine.talker} / ${config.engine.decoder.replace("ExecutionProvider", "")}`
    : config.engine.status || "首次生成时加载";
  $("connection").textContent = "服务已连接";
  $("api-example").textContent =
    `POST http://电脑IP:${active.port}/v1/audio/speech\nAuthorization: Bearer TOKEN\nContent-Type: application/json\n\n${JSON.stringify({ model: config.default_profile, input: "今天也辛苦了。", language: "zh", response_format: "wav" }, null, 2)}`;
  renderProfiles();
}
function renderProfiles() {
  $("profile-list").innerHTML = config.profiles
    .map(
      (p) =>
        `<article class="card profile-card"><div class="card-heading"><h3>${escapeHTML(p.name)}</h3><span class="pill">${kinds[p.kind]}</span></div><p>${p.kind === "demo" ? "生成测试提示音，不朗读人声" : p.kind === "bundle" ? `基础：${escapeHTML(p.base_dir)}<br>训练：${escapeHTML(p.voice_dir)}` : escapeHTML(p.url)}</p><p class="hint">${p.kind === "demo" ? "无需权重或网络" : p.kind === "bundle" ? (p.acceleration === "CPU" ? "手动CPU模式" : "GPU · Vulkan + DirectML") : `${escapeHTML(p.model || p.voice || "自定义JSON")} · ${p.has_key ? "已保存密钥" : "未配置密钥"}`}</p><div class="button-row"><button class="secondary" data-edit="${p.id}" ${p.kind === "demo" ? "hidden" : ""}>编辑连接</button><span class="hint">ID: ${escapeHTML(p.id)}</span></div></article>`,
    )
    .join("");
  document
    .querySelectorAll("[data-edit]")
    .forEach(
      (e) =>
        (e.onclick = () =>
          editProfile(config.profiles.find((p) => p.id === e.dataset.edit))),
    );
}
function profileFields() {
  const kind = $("profile-kind").value;
  $("bundle-fields").hidden = kind !== "bundle";
  $("http-fields").hidden = kind === "bundle";
  $("template-label").hidden = kind !== "http";
  $("extra-label").hidden = kind !== "openai";
}
function editProfile(p = {}) {
  $("profile-editor").hidden = false;
  $("profile-editor-title").textContent = p.id
    ? "编辑模型连接"
    : "添加模型连接";
  const fields = {
    "profile-id": "id",
    "profile-name": "name",
    "profile-kind": "kind",
    "base-dir": "base_dir",
    "voice-dir": "voice_dir",
    "speaker-id": "speaker_id",
    acceleration: "acceleration",
    "profile-url": "url",
    "profile-model": "model",
    "profile-voice": "voice",
    "profile-timeout": "timeout",
  };
  const defaults = {
    kind: "bundle",
    base_dir: "../models/base",
    voice_dir: "../models/voice",
    speaker_id: 3000,
    acceleration: "DML",
    timeout: 180,
  };
  Object.entries(fields).forEach(
    ([id, k]) => ($(id).value = p[k] ?? defaults[k] ?? ""),
  );
  $("profile-key").value = "";
  $("clear-key").checked = false;
  $("profile-key").placeholder = p.has_key
    ? "仅接口地址和类型不变时保留原密钥"
    : "API密钥（可选）";
  $("profile-template").value = JSON.stringify(
    p.template || { text: "{text}", language: "{language}" },
    null,
    2,
  );
  $("profile-extra").value = JSON.stringify(p.extra || {}, null, 2);
  profileFields();
  $("profile-editor").scrollIntoView({ behavior: "smooth", block: "nearest" });
}
$("new-profile").onclick = () => editProfile();
$("close-editor").onclick = () => ($("profile-editor").hidden = true);
$("profile-kind").onchange = profileFields;
$("profile-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const p = {
      id: $("profile-id").value,
      name: $("profile-name").value,
      kind: $("profile-kind").value,
      base_dir: $("base-dir").value,
      voice_dir: $("voice-dir").value,
      speaker_id: Number($("speaker-id").value),
      acceleration: $("acceleration").value,
      url: $("profile-url").value,
      model: $("profile-model").value,
      voice: $("profile-voice").value,
      api_key: $("profile-key").value,
      clear_key: $("clear-key").checked,
      timeout: Number($("profile-timeout").value || 180),
      template: JSON.parse($("profile-template").value || "{}"),
      extra: JSON.parse($("profile-extra").value || "{}"),
    };
    await api("/api/profiles", p);
    $("profile-key").value = "";
    $("profile-editor").hidden = true;
    await loadConfig();
    toast("连接已保存；尚未发送任何文本");
  } catch (e) {
    toast(e.message);
  }
};
function updateCounts() {
  $("preview-count").textContent =
    $("preview-text").value.length.toLocaleString();
  $("book-count").textContent =
    $("book-text").value.length.toLocaleString() + " 字";
}
$("preview-text").oninput = updateCounts;
$("book-text").oninput = updateCounts;
$("clear-preview").onclick = () => {
  $("preview-text").value = "";
  updateCounts();
};
updateCounts();
function payload(prefix, kind) {
  return {
    kind,
    text: $(prefix + "-text").value,
    title: prefix === "book" ? $("book-title").value : "短文试听",
    profile_id: $(prefix + "-profile").value,
    language: $(prefix + "-language").value,
    translate: $(prefix + "-translate").checked,
    translator_id: $(prefix + "-translator").value,
    instruct: $(prefix + "-instruct").value,
    chunk_chars: prefix === "book" ? Number($("chunk-chars").value) : 180,
    gap_ms: prefix === "book" ? Number($("gap-ms").value) : 150,
  };
}
async function create(prefix, kind) {
  const button = $(kind === "book" ? "create-book" : "generate");
  button.disabled = true;
  try {
    const j = await api("/api/jobs", payload(prefix, kind));
    if (kind !== "book") {
      selectedPreview = j.id;
      $("preview-empty").hidden = false;
      $("preview-output").hidden = true;
      $("preview-empty").innerHTML =
        '<div class="record-icon">♪</div><h3>已加入生成队列</h3><p>首段将加载模型。可以继续使用其他页面。</p>';
    }
    toast(kind === "book" ? `已创建有声书：${j.total}段` : "试听任务已创建");
    await refreshJobs();
  } catch (e) {
    toast(e.message);
  } finally {
    button.disabled = false;
  }
}
$("generate").onclick = () => create("preview", "preview");
$("create-book").onclick = () => create("book", "book");
$("book-file").onchange = async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    if (file.size > 20 * 1024 * 1024) throw Error("文件超过20MB，请分卷导入");
    const data = await file.arrayBuffer();
    const [a, b, c] = new Uint8Array(data);
    const encoding = a === 255 && b === 254 ? "utf-16le"
      : a === 254 && b === 255 ? "utf-16be"
      : a === 239 && b === 187 && c === 191 ? "utf-8" : null;
    let text;
    try {
      text = new TextDecoder(encoding || "utf-8", { fatal: true }).decode(data);
    } catch (err) {
      if (encoding) throw err;
      text = new TextDecoder("gb18030", { fatal: true }).decode(data);
    }
    if (text.includes("\0")) throw Error("请将文件另存为 UTF-8 文本");
    $("book-text").value = text;
    $("book-title").value = file.name.replace(/\.(txt|md)$/i, "");
    updateCounts();
    toast("已导入文本，尚未开始生成");
  } catch (e) {
    toast("导入失败：" + e.message);
  } finally {
    e.target.value = "";
  }
};
$("split-preview").onclick = async () => {
  try {
    const r = await api("/api/split", {
      text: $("book-text").value,
      chunk_chars: Number($("chunk-chars").value),
    });
    $("split-result").textContent =
      `共${r.total}段 / ${r.chapters}章。开头：${r.samples.join(" / ")}`;
  } catch (e) {
    toast(e.message);
  }
};
function controls(j) {
  const s = j.status;
  return `<div class="job-actions">${["running", "queued"].includes(s) ? `<button class="secondary" data-job="${j.id}" data-action="pause">暂停</button>` : ""}${["failed", "paused", "cancelled"].includes(s) ? `<button class="secondary" data-job="${j.id}" data-action="resume">继续</button>` : ""}${["running", "queued", "paused", "failed"].includes(s) ? `<button class="subtle" data-job="${j.id}" data-action="cancel">取消</button>` : ""}${s === "completed" ? `<a class="secondary" href="${fileURL(j, "有声书.zip", true)}">下载ZIP</a>` : ""}${s === "completed" && j.kind === "preview" ? `<button class="secondary" data-play="${j.id}">播放</button>` : ""}</div>`;
}
function showPreview(j) {
  if (j.status !== "completed") return;
  selectedPreview = j.id;
  $("preview-empty").hidden = true;
  $("preview-output").hidden = false;
  $("preview-result-title").textContent = j.title;
  $("preview-result-info").textContent =
    `${j.profile_name} · ${j.seconds.toFixed(1)}秒 · ${j.outputs.length}个章节`;
  $("preview-player").src = fileURL(j, j.outputs[0]);
  $("preview-download").href = fileURL(j, j.outputs[0], true);
}
async function refreshJobs() {
  jobs = await api("/api/jobs");
  $("connection").textContent = "服务已连接";
  const short = jobs.filter((j) => j.kind === "preview").slice(0, 8),
    books = jobs.filter((j) => j.kind === "book");
  $("recent-jobs").innerHTML = short.length
    ? short
        .map(
          (j) =>
            `<div class="job-row"><div><h3>${escapeHTML(j.title)}</h3><small>${escapeHTML(j.profile_name)} · ${j.done}/${j.total}段</small>${j.status === "failed" ? `<p class="job-error">${escapeHTML(j.error)}</p>` : ""}</div><span class="status ${j.status}">${statusNames[j.status]}</span><span class="job-time muted">${new Date(j.created * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</span>${controls(j)}</div>`,
        )
        .join("")
    : '<p class="hint">还没有生成记录，先试一句吧。</p>';
  $("book-jobs").innerHTML =
    books
      .map(
        (j) =>
          `<article class="card job-card"><div class="card-heading"><h3>${escapeHTML(j.title)}</h3><span class="status ${j.status}">${statusNames[j.status]}</span></div><div class="job-meta"><span>${escapeHTML(j.profile_name)}</span><span>${j.chars.toLocaleString()}字</span><span>${j.done} / ${j.total}段</span><span>已生成 ${(j.seconds / 60).toFixed(1)}分钟</span>${j.translated ? "<span>翻译 → 朗读</span>" : ""}</div><div class="progress"><i style="width:${(j.done / j.total) * 100}%"></i></div>${j.error ? `<p class="job-error">${escapeHTML(j.error)}</p>` : ""}<div class="job-current">${escapeHTML(j.current_text || "")}</div>${controls(j)}<div class="outputs">${j.outputs.map((n) => `<a href="${fileURL(j, n, true)}">↓ ${escapeHTML(n)}</a>`).join("")}</div></article>`,
      )
      .join("") ||
    '<div class="card"><p class="hint">书架还是空的。导入第一本书，让故事开始。</p></div>';
  document.querySelectorAll("[data-action]").forEach(
    (e) =>
      (e.onclick = async () => {
        try {
          await api(`/api/jobs/${e.dataset.job}/${e.dataset.action}`, {});
          await refreshJobs();
        } catch (err) {
          toast(err.message);
        }
      }),
  );
  document.querySelectorAll("[data-play]").forEach(
    (e) =>
      (e.onclick = () => {
        showPreview(jobs.find((j) => j.id === e.dataset.play));
        go("studio");
      }),
  );
  const chosen = jobs.find((j) => j.id === selectedPreview);
  if (
    chosen &&
    chosen.status === "completed" &&
    !$("preview-player").src.includes("/" + chosen.id + "/")
  ) {
    showPreview(chosen);
    await loadEngine();
  } else if (chosen && chosen.status === "failed") {
    $("preview-empty").hidden = false;
    $("preview-output").hidden = true;
    $("preview-empty").innerHTML =
      `<div class="record-icon">!</div><h3>这次生成没有完成</h3><p>${escapeHTML(chosen.error)}</p>`;
  }
}
async function loadEngine() {
  const health = await api("/health");
  const e = health.engine;
  $("engine-info").textContent = e.decoder
    ? `${e.model_name} · ${e.talker} / ${e.decoder.replace("ExecutionProvider", "")}`
    : e.status;
}
$("refresh-jobs").onclick = () => refreshJobs().catch((e) => toast(e.message));
async function saveSettings() {
  await api("/api/settings", {
    network: {
      host: $("listen-host").value,
      port: Number($("listen-port").value),
    },
    default_profile: $("default-profile").value,
  });
  await loadConfig();
}
$("save-settings").onclick = async () => {
  try {
    await saveSettings();
    toast("已保存，网络设置重启后生效");
  } catch (e) {
    toast(e.message);
  }
};
$("restart-server").onclick = async () => {
  try {
    await saveSettings();
    const r = await api("/api/restart", {});
    toast("服务正在重启，稍后将打开新端口");
    setTimeout(async () => {
      try {
        const live = await api("/api/config");
        if (live.active_network.port !== r.network.port)
          toast("新端口不可用，服务已恢复原端口");
        await loadConfig();
      } catch {
        location.href = location.protocol + "//" + location.hostname + ":" + r.network.port + "/";
      }
    }, 1700);
  } catch (e) {
    toast(e.message);
  }
};
async function login(token) {
  await api("/api/session", { token });
  $("login-dialog").close();
  await loadConfig();
  await refreshJobs();
}
$("login-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    await login($("login-token").value);
    $("login-token").value = "";
  } catch (e) {
    $("login-error").textContent = e.message;
  }
};
$("login-settings").onclick = async () => {
  try {
    await login($("remote-token").value);
    $("remote-token").value = "";
    toast("已连接");
  } catch (e) {
    toast(e.message);
  }
};
(async () => {
  try {
    const fragment = new URLSearchParams(location.hash.slice(1));
    const token = fragment.get("token");
    if (token) {
      history.replaceState(null, "", location.pathname);
      await login(token);
    } else {
      await loadConfig();
      await refreshJobs();
    }
  } catch (e) {
    if (!$("login-dialog").open) toast(e.message);
  }
  setInterval(() => {
    if (!$("login-dialog").open)
      refreshJobs().catch((e) => {
        $("connection").textContent = "连接已中断";
      });
  }, 2500);
})();
