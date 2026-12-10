const releasePath = "/api/v1/factory/outgoing/software/releases?product=rp1-monitor-app";
const form = document.querySelector("#publish");
const fields = form.querySelector("fieldset");
const progress = document.querySelector("#progress");
const status = document.querySelector("#status");
const releases = document.querySelector("#releases");
const maxPackageBytes = 512 * 1024 ** 2;

function showStatus(message, error = false) {
  status.textContent = message;
  status.toggleAttribute("data-error", error);
}

function problem(httpStatus, payload) {
  if (httpStatus === 401) return "请先在 8443 登录管理员账号，再刷新本页。";
  if (httpStatus === 403) return "当前账号没有量产软件发布权限。";
  return payload?.error?.message || `请求失败（HTTP ${httpStatus}）`;
}

async function refresh() {
  const response = await fetch(releasePath, { cache: "no-store" });
  const payload = await response.json().catch(() => null);
  if (!response.ok) throw new Error(problem(response.status, payload));
  const items = payload.data.items.map(item => {
    const row = document.createElement("li");
    row.textContent = `${item.version} · ${item.os_id} ${item.os_version} · ${item.architecture}${item.revoked_at ? " · 已撤销" : ""}`;
    if (!item.revoked_at) {
      const link = document.createElement("a");
      link.href = `/api/v1/hmi/updates/releases/${encodeURIComponent(item.release_id)}/package?product=rp1-monitor-app`;
      link.textContent = "下载 DEB";
      row.append(" · ", link);
    }
    return row;
  });
  if (!items.length) {
    const row = document.createElement("li");
    row.textContent = "暂无已发布版本";
    items.push(row);
  }
  releases.replaceChildren(...items);
}

function publish(body, releaseId, csrf) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", releasePath);
    request.responseType = "json";
    request.timeout = 300_000;
    request.setRequestHeader("X-CSRF-Token", csrf);
    request.setRequestHeader("Idempotency-Key", releaseId);
    request.upload.addEventListener("progress", event => {
      if (!event.lengthComputable) return;
      progress.value = (100 * event.loaded) / event.total;
      if (progress.value === 100) showStatus("上传完成，正在校验签名和安装包…");
    });
    request.addEventListener("error", () => reject(new Error("上传连接中断，请重试同一份清单和安装包。")));
    request.addEventListener("timeout", () => reject(new Error("上传等待超时，请先刷新核对发布列表。")));
    request.addEventListener("load", () => {
      if (request.status >= 200 && request.status < 300 && request.response?.data) {
        resolve(request.response.data);
      } else {
        reject(new Error(problem(request.status, request.response)));
      }
    });
    request.send(body);
  });
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const data = new FormData(form);
  fields.disabled = true;
  try {
    const envelopeFile = data.get("manifest");
    const deb = data.get("package");
    if (!envelopeFile.size || envelopeFile.size > 65_536 || !deb.size || deb.size > maxPackageBytes) {
      throw new Error("请选取有效的签名清单和不超过 512 MiB 的 DEB。");
    }
    const raw = await envelopeFile.text();
    const { manifest, signature } = JSON.parse(raw);
    if (manifest?.product !== "rp1-monitor-app" || typeof signature !== "string" ||
        !/^[a-f0-9]{32}$/.test(manifest.release_id) || manifest.filename !== deb.name ||
        manifest.size_bytes !== deb.size) {
      throw new Error("请核对清单中的量产包名、文件名和大小。");
    }
    const csrf = document.cookie.split("; ").find(value => value.startsWith("rp1_csrf="));
    if (!csrf) throw new Error("登录会话已过期，请重新登录 8443。");
    data.set("manifest", raw);
    data.set("signature", signature);
    progress.hidden = false;
    progress.value = 0;
    showStatus(`正在上传 ${manifest.version}…`);
    const result = await publish(data, manifest.release_id, decodeURIComponent(csrf.slice("rp1_csrf=".length)));
    showStatus(`已发布 ${result.version}`);
    form.reset();
    await refresh().catch(() => showStatus(`已发布 ${result.version}，请刷新查看版本列表。`));
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    fields.disabled = false;
    progress.hidden = true;
  }
});

refresh().then(() => {
  fields.disabled = false;
  showStatus("");
}).catch(error => showStatus(error.message, true));
