/* 实时：SSE 只敲门，数据仍走各页自己的片段接口——重连丢事件都不会让页面变错。
   收到某个 topic 的事件，就把 id="frag-<topic>" 的那一块换成服务端重算的 HTML。

   三条体验上的讲究（不然"开着详情看"会被刷回去）：
   1. 折叠块的展开状态按 `data-key` 记住，换完 HTML 再还原；
   2. 新旧 HTML 一样就什么都不做（不重排、不动滚动位置）；
   3. 事件合并成一次刷新（600ms），忙碌时（每几秒一条）不会把页面抖成筛子。 */
(function () {
  "use strict";

  var body = document.body;
  var runId = body.getAttribute("data-run");
  if (!runId) return;

  var live = document.getElementById("live");
  var openState = {};   // "topic|key" -> true/false
  var pending = {};
  var timer = null;

  function mark(ok, text) {
    if (!live) return;
    live.textContent = ok ? "● 实时" : "● " + (text || "未连接");
    live.classList.toggle("connected", ok);
    live.classList.toggle("lost", !ok);
  }

  function remember(container, topic) {
    container.querySelectorAll("details[data-key]").forEach(function (item) {
      openState[topic + "|" + item.dataset.key] = item.open;
    });
  }

  function restore(container, topic) {
    container.querySelectorAll("details[data-key]").forEach(function (item) {
      var key = topic + "|" + item.dataset.key;
      if (Object.prototype.hasOwnProperty.call(openState, key)) {
        item.open = openState[key];
      }
    });
  }

  function refresh(topic) {
    var target = document.getElementById("frag-" + topic);
    if (!target) return;
    fetch("/r/" + encodeURIComponent(runId) + "/frag/" + encodeURIComponent(topic), {
      headers: { "Accept": "text/html" },
      cache: "no-store"
    })
      .then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.text();
      })
      .then(function (html) {
        if (target.innerHTML === html) return;   // 没变就不动它：滚动与展开都保住
        remember(target, topic);
        target.innerHTML = html;
        restore(target, topic);
      })
      .catch(function () {
        mark(false, "刷新失败");
      });
  }

  function schedule(topic) {
    pending[topic] = true;
    // 实验详情跟着实验表一起刷（它不在同一个片段里）
    if (topic === "experiments") pending["experiment-detail"] = true;
    if (timer) return;
    timer = setTimeout(function () {
      timer = null;
      var topics = Object.keys(pending);
      pending = {};
      topics.forEach(refresh);
    }, 600);
  }

  function connect() {
    var source = new EventSource("/api/stream?run=" + encodeURIComponent(runId));
    source.addEventListener("open", function () {
      mark(true);
    });
    ["summary", "waits", "incidents", "chain", "experiments", "bus", "experience"].forEach(function (topic) {
      source.addEventListener(topic, function () {
        if (document.hidden) { pending[topic] = true; return; }
        schedule(topic);
      });
    });
    source.addEventListener("error", function () {
      mark(false, "已断开，重连中");
    });
  }

  // ---------------------------------------------------------------- 拷贝
  // 经验条目一行的"拷贝"：把服务端生成的可读文本放进剪贴板；不行就让人点旁边的"纯文本"。
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    var area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.top = "-1000px";
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
    } finally {
      area.remove();
    }
    return Promise.resolve();
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-copy]");
    if (!button) return;
    event.preventDefault();
    var source = document.getElementById(button.getAttribute("data-copy"));
    if (!source) {
      toast("找不到要拷贝的文本", false);
      return;
    }
    var text = source.textContent || "";
    copyText(text)
      .then(function () { toast("已拷贝 " + text.length + " 字", true); })
      .catch(function (error) { toast("拷贝失败：" + error + "（可以用旁边的「纯文本」链接）", false); });
  });

  // 表格行可点：`tr[data-href]` 整行跳转（键盘/无 JS 时用行内的链接）
  document.addEventListener("click", function (event) {
    var row = event.target.closest("tr[data-href]");
    if (!row) return;
    if (event.target.closest("a,button,select,input")) return;
    window.location.href = row.getAttribute("data-href");
  });

  // 用户自己展开/收起也要记住（toggle 不冒泡，用捕获）
  document.addEventListener("toggle", function (event) {
    var item = event.target;
    if (!item || !item.dataset || !item.dataset.key) return;
    var frag = item.closest("[data-frag]");
    if (!frag) return;
    openState[frag.dataset.frag + "|" + item.dataset.key] = item.open;
  }, true);

  // ---------------------------------------------------------------- 裁决
  // 三个按钮只做一件事：把 COMMAND experience.review 投给 workflow。
  // 页面自己不写文件，也不解释命令的效果——状态变化靠 SSE 刷新后照实显示。
  var DECISION_TEXT = { accept: "通过", skip: "跳过", reject: "不通过" };
  var DECISION_EFFECT = {
    accept: "项目内生效 + 提升到 hongteng 共享库",
    skip: "项目内生效，hongteng 共享库不生效（永不提升）",
    reject: "项目内和 hongteng 都不生效，已提升的会撤回"
  };

  function toast(text, ok) {
    var el = document.createElement("div");
    el.className = "toast " + (ok ? "ok" : "bad");
    el.textContent = text;
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 9000);
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-decision]");
    if (!button) return;
    var box = button.closest(".decide");
    if (!box) return;
    event.preventDefault();
    var ids = (box.getAttribute("data-ids") || "").split(",").filter(Boolean);
    var decision = button.getAttribute("data-decision");
    if (!ids.length) {
      toast("没有可裁决的条目", false);
      return;
    }
    var question = "把 " + ids.length + " 条经验判为「" + (DECISION_TEXT[decision] || decision) + "」？\n\n" +
      (DECISION_EFFECT[decision] || "") + "\n\n命令会投给 workflow 邮箱，撤不回来。";
    if (!window.confirm(question)) return;

    box.querySelectorAll("button").forEach(function (item) { item.disabled = true; });
    var payload = {
      experience_ids: ids,
      decision: decision,
      reviewer: "webui",
      note: "decided in web ui"
    };
    var reviewId = box.getAttribute("data-review");
    if (reviewId) payload.review_id = reviewId;
    fetch("/api/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_id: runId, message_type: "experience.review", payload: payload, confirm: true })
    })
      .then(function (response) {
        return response.json().then(function (body) { return { status: response.status, body: body }; });
      })
      .then(function (result) {
        var ok = result.body && result.body.ok;
        var message = ok
          ? "已投递 " + result.body.data.receipt.message_id.slice(0, 18) + "… · 等 workflow 处理，随后会自动刷新"
          : "没发出去：" + ((result.body && result.body.error && result.body.error.message) || ("HTTP " + result.status));
        toast(message, ok);
        var note = document.createElement("span");
        note.className = "result " + (ok ? "ok" : "bad");
        note.textContent = ok ? "已投递" : "失败";
        box.appendChild(note);
        if (!ok) box.querySelectorAll("button").forEach(function (item) { item.disabled = false; });
      })
      .catch(function (error) {
        toast("请求失败：" + error, false);
        box.querySelectorAll("button").forEach(function (item) { item.disabled = false; });
      });
  });

  // 页面在后台时不刷；切回来补一次
  document.addEventListener("visibilitychange", function () {
    if (document.hidden || !Object.keys(pending).length) return;
    var topics = Object.keys(pending);
    pending = {};
    topics.forEach(refresh);
  });

  mark(false, "连接中…");
  connect();
})();
