(function () {
  "use strict";
  const PREFIX = "panel";
  const FALLBACK_BASE = "/api/v1/plugins/extensions/astrbot_plugin_touch_companion/panel";
  let currentGesture = "tap";
  let currentImageId = "";
  let customGestures = [];
  let busy = false;

  const $ = (id) => document.getElementById(id);

  function unwrap(resp) {
    if (!resp || typeof resp !== "object") throw new Error("宿主返回空响应");
    if (resp.status === "error") throw new Error(resp.message || "接口返回错误");
    if (resp.status === "ok" && resp.data !== undefined) return resp.data;
    return resp;
  }

  function safeFallbackHeaders() {
    try {
      const token = window.localStorage ? (window.localStorage.getItem("token") || "") : "";
      return token ? { Authorization: "Bearer " + token } : {};
    } catch (_) {
      return {};
    }
  }

  async function apiGet(subpath, params) {
    const sdk = window.AstrBotPluginView;
    if (sdk && typeof sdk.apiGet === "function") {
      return unwrap(await sdk.apiGet(PREFIX + subpath, params || {}));
    }
    const qs = params && Object.keys(params).length
      ? "?" + new URLSearchParams(params).toString()
      : "";
    const res = await fetch(FALLBACK_BASE + subpath + qs, {
      headers: safeFallbackHeaders(),
      credentials: "same-origin",
    });
    return unwrap(await res.json());
  }

  async function apiPost(subpath, body) {
    const sdk = window.AstrBotPluginView;
    if (sdk && typeof sdk.apiPost === "function") {
      return unwrap(await sdk.apiPost(PREFIX + subpath, body || {}));
    }
    const res = await fetch(FALLBACK_BASE + subpath, {
      method: "POST",
      headers: Object.assign({ "Content-Type": "application/json" }, safeFallbackHeaders()),
      credentials: "same-origin",
      body: JSON.stringify(body || {}),
    });
    return unwrap(await res.json());
  }

  function setStatus(msg) {
    const el = $("statusLine");
    if (el) el.textContent = msg;
  }

  function showReply(part, mood, text) {
    if (!text) return;
    $("replyPart").textContent = part ? "触碰 · " + part : "实时回应";
    $("replyMood").textContent = mood || "";
    $("replyText").textContent = text;
    $("replyOverlay").style.display = "block";
  }

  function playVoice(voice) {
    if (!voice || !voice.audio_base64) return;
    try {
      const mime = voice.mime_type || "audio/mpeg";
      const audio = new Audio("data:" + mime + ";base64," + voice.audio_base64);
      audio.play().catch(() => {});
    } catch (_) {}
  }

  function renderGestureBar() {
    const bar = $("gestureBar");
    if (!bar) return;
    const builtins = [
      { id: "tap", title: "轻触" },
      { id: "stroke", title: "轻抚" },
      { id: "hold_hand", title: "牵手" },
      { id: "pat", title: "拍一拍" },
      { id: "long_press", title: "轻按" },
    ];
    const all = builtins.concat(customGestures || []);
    if (!all.some((g) => g.id === currentGesture)) {
      currentGesture = "tap";
    }
    bar.innerHTML = "";
    all.forEach((g) => {
      const btn = document.createElement("button");
      btn.className = "chip" + (g.id === currentGesture ? " active" : "");
      btn.setAttribute("data-gesture", g.id);
      btn.title = g.prompt_hint || "";
      btn.textContent = g.is_custom ? "✦ " + g.title : g.title;
      bar.appendChild(btn);
    });
    const addBtn = document.createElement("button");
    addBtn.className = "chip";
    addBtn.id = "addGestureBtn";
    addBtn.textContent = "+ 自定义交互";
    addBtn.onclick = async (ev) => {
      ev.stopPropagation();
      const title = window.prompt("输入自定义交互方式名称（如：递花、靠肩、递热可可）：");
      if (!title || !title.trim()) return;
      const promptHint = window.prompt("输入该交互对应的生图/改图反应提示词（中英文均可）：");
      if (!promptHint || !promptHint.trim()) return;
      try {
        const res = await apiPost("/gestures/save", { title: title.trim(), prompt_hint: promptHint.trim() });
        customGestures = res.custom_gestures || [];
        currentGesture = res.gesture?.id || currentGesture;
        renderGestureBar();
        setStatus("已添加自定义交互「" + title.trim() + "」，点击画面即可触发。");
      } catch (e) {
        setStatus("保存自定义交互失败：" + (e.message || e));
      }
    };
    bar.appendChild(addBtn);
  }

  async function loadPortrait(imageId) {
    const data = await apiGet("/portrait", imageId ? { image_id: imageId } : {});
    if (data && data.image_base64) {
      const mime = data.mime_type || "image/jpeg";
      const img = $("portraitImg");
      img.src = "data:" + mime + ";base64," + data.image_base64;
      img.style.display = "block";
      $("emptyHint").style.display = "none";
      currentImageId = data.image_id || "";
    }
  }

  function renderOverview(data) {
    const cep = $("cepBadge");
    cep.textContent = data.cep_connected ? "CEP v2 已联动" : "等待陪伴插件";
    cep.className = "pill " + (data.cep_connected ? "ok" : "warn");

    const imgBadge = $("imgBadge");
    imgBadge.textContent = data.image_backend_ready ? "生图就绪" : "生图未就绪";
    imgBadge.className = "pill " + (data.image_backend_ready ? "ok" : "warn");

    customGestures = data.custom_gestures || [];
    renderGestureBar();

    const thumbs = $("thumbsBar");
    thumbs.innerHTML = "";
    (data.portraits || []).forEach((p, idx) => {
      const btn = document.createElement("button");
      btn.className = "thumb-btn" + (p.image_id === data.current_image_id ? " active" : "");
      btn.textContent = (p.kind === "base" ? "基础" : (p.body_part || "反馈")) + " #" + (idx + 1);
      btn.onclick = async () => {
        try {
          await apiPost("/select", { image_id: p.image_id });
          await loadPortrait(p.image_id);
          await refresh();
        } catch (e) {
          setStatus("切换失败：" + (e.message || e));
        }
      };
      thumbs.appendChild(btn);
    });

    const list = $("historyList");
    const items = data.interactions || [];
    $("countBadge").textContent = items.length + " 条";
    if (!items.length) {
      list.innerHTML = '<div class="empty" style="padding:14px">暂无互动记录。轻触左侧画面或从 iOS「与你」右上角开启牵手互动。</div>';
    } else {
      list.innerHTML = "";
      items.slice(0, 12).forEach((it) => {
        const el = document.createElement("div");
        el.className = "log-item";
        const ts = new Date((it.created_at || 0) * 1000).toLocaleTimeString();
        el.innerHTML =
          '<div class="log-head"><span>' +
          (it.body_part || "互动") + " · " + (it.gesture || "tap") + " (" + (it.source || "panel") + ")" +
          "</span><span>" + ts + "</span></div>" +
          "<div>" + (it.reply_text || "") + "</div>";
        list.appendChild(el);
      });
    }

    if (data.last_reply) {
      showReply(data.last_body_part, data.last_mood, data.last_reply);
    }
  }

  async function refresh() {
    try {
      const data = await apiGet("/overview");
      renderOverview(data);
      if (data.has_portrait && data.current_image_id !== currentImageId) {
        await loadPortrait(data.current_image_id);
      }
    } catch (e) {
      setStatus("连接异常：" + (e.message || e));
    }
  }

  $("gestureBar").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-gesture]");
    if (!btn) return;
    currentGesture = btn.getAttribute("data-gesture") || "tap";
    renderGestureBar();
  });

  $("stage").addEventListener("click", async (ev) => {
    if (busy || $("portraitImg").style.display === "none") return;
    const rect = $("stage").getBoundingClientRect();
    const x = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    const y = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));

    const rip = document.createElement("div");
    rip.className = "ripple";
    rip.style.left = (x * 100) + "%";
    rip.style.top = (y * 100) + "%";
    $("stage").appendChild(rip);
    setTimeout(() => rip.remove(), 1000);

    busy = true;
    setStatus("正在通过识图模型识别触碰部位并触发人格回应与形象变化…");
    try {
      const d = await apiPost("/touch", {
        x, y,
        gesture: currentGesture,
        user_note: $("touchNote").value || "",
      });
      showReply(d.recognition?.body_part, d.mood, d.reply_text);
      if (d.voice) playVoice(d.voice);
      if (d.portrait && d.portrait.image_id) {
        await loadPortrait(d.portrait.image_id);
      }
      $("touchNote").value = "";
      setStatus("已识别部位「" + (d.recognition?.body_part || "未知") + "」并完成互动反馈。");
      await refresh();
    } catch (e) {
      setStatus("互动请求失败：" + (e.message || e));
    } finally {
      busy = false;
    }
  });

  $("genBtn").addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    $("genBtn").disabled = true;
    setStatus("正在调用陪伴插件生图生成真实陪伴形象，请稍候…");
    try {
      const d = await apiPost("/generate", {
        scene: $("sceneInput").value || "",
        outfit: $("outfitInput").value || "",
        mood: $("moodInput").value || "",
      });
      setStatus("真实陪伴形象生成完成，现在可以轻触画面互动。");
      await loadPortrait(d.portrait?.image_id || "");
      await refresh();
    } catch (e) {
      setStatus("生成请求异常：" + (e.message || e));
    } finally {
      busy = false;
      $("genBtn").disabled = false;
    }
  });

  $("resetBaseBtn").addEventListener("click", async () => {
    try {
      const d = await apiPost("/select", { image_id: "base" });
      if (d.portrait) {
        await loadPortrait(d.portrait.image_id);
        setStatus("已切回初始基础形象。");
        await refresh();
      }
    } catch (e) {
      setStatus("切回失败：" + (e.message || e));
    }
  });

  $("uploadBtn").addEventListener("click", () => {
    if (busy) return;
    $("uploadFileInput").value = "";
    $("uploadFileInput").click();
  });

  $("uploadFileInput").addEventListener("change", async (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file || busy) return;
    busy = true;
    setStatus("正在上传陪伴形象并同步到手机端…");
    try {
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = () => reject(new Error("读取图片文件失败"));
        reader.readAsDataURL(file);
      });
      const d = await apiPost("/upload", {
        image_base64: dataUrl,
        mime_type: file.type || "image/jpeg",
        caption: file.name || "手动上传形象",
        set_as_base: true,
      });
      setStatus("形象已上传并经 CEP 同步到手机端。");
      await loadPortrait(d.portrait?.image_id || "");
      await refresh();
    } catch (e) {
      setStatus("上传失败：" + (e.message || e));
    } finally {
      busy = false;
    }
  });

  $("refreshBtn").addEventListener("click", refresh);
  refresh();
})();
