function uploadResponse(response) {
  if (response.body?.code === 0) return response.body.data;
  throw new Error(response.body?.msg || `请求失败（${response.status}）`);
}

async function uploadDocument(file, kbId, message, targetDocumentId = "") {
  // Hash in bounded chunks so large documents do not need to fit in memory.
  showMsg(message, `正在校验文件：${file.name}`, true, 0);
  const hash = sha256.create();
  const hashBlock = 2 * 1024 * 1024;
  for (let offset = 0; offset < file.size; offset += hashBlock) {
    hash.update(await file.slice(offset, offset + hashBlock).arrayBuffer());
  }
  const digest = hash.hex();
  const userId = document.getElementById("chatUserId")?.value.trim() || "admin";
  const uploadKeyParts = [currentTenant(), userId, kbId, file.name, digest];
  if (targetDocumentId) uploadKeyParts.push(targetDocumentId);
  const localKey = "yfDocumentUpload:" + JSON.stringify(uploadKeyParts);
  let clientId = localStorage.getItem(localKey);
  if (!clientId) {
    const random = crypto.getRandomValues(new Uint8Array(16));
    clientId = Array.from(random, byte => byte.toString(16).padStart(2, "0")).join("");
    // Save before POST so losing the creation response still allows resume.
    localStorage.setItem(localKey, clientId);
  }
  let session = uploadResponse(await api("/v1/document/uploads", {
    method: "POST",
    body: JSON.stringify({
      client_id: clientId, kb_id: kbId, file_name: file.name, size: file.size,
      content_sha256: digest, content_type: file.type || "application/octet-stream",
      target_document_id: targetDocumentId,
    }),
  }));
  const path = `/v1/document/uploads/${session.upload_id}`;
  while (session.offset < file.size) {
    const start = session.offset;
    showMsg(message, `正在上传 ${file.name}（${Math.floor(100 * start / file.size)}% 已确认）`, true, 0);
    const reply = await api(path, {
      method: "PATCH",
      headers: { "Content-Type": "application/octet-stream", "Upload-Offset": String(start) },
      body: file.slice(start, start + session.patch_bytes),
    });
    if (reply.status === 409 && reply.body?.data) {
      // A concurrent retry can move the offset. Use the server's current value.
      const current = uploadResponse(await api(path));
      if (current.offset !== start) {
        session = current;
        continue;
      }
    }
    session = uploadResponse(reply);
  }

  showMsg(message, `正在登记文档：${file.name}`, true, 0);
  const reply = await api(path + "/complete", { method: "POST" });
  if (reply.status === 410) localStorage.removeItem(localKey);
  const result = uploadResponse(reply);
  localStorage.removeItem(localKey);
  return result;
}

async function uploadDocs() {
  const kbId = document.getElementById("docKb").value;
  const files = Array.from(document.getElementById("docFile").files);
  const message = document.getElementById("docMsg");
  const button = document.getElementById("docUploadBtn");
  if (!kbId) { showMsg(message, "请先选择知识库", false); return; }
  if (!files.length) { showMsg(message, "请选择文件", false); return; }
  button.disabled = true;
  const results = [];
  const failures = [];
  try {
    for (const file of files) {
      try {
        results.push(await uploadDocument(file, kbId, message));
      } catch (error) {
        failures.push(`${file.name}：${error.message || "连接中断"}`);
      }
    }
    const duplicates = results.filter(item => item.duplicate);
    const lines = [`新增 ${results.length - duplicates.length} 个，重复跳过 ${duplicates.length} 个，失败 ${failures.length} 个。`];
    for (const item of duplicates) {
      const status = `${runText(item.run)} / ${item.status === "1" ? "启用" : "未启用"}`;
      lines.push(`• ${item.uploaded_name || item.name} → 《${item.name || ""}》（${status}，ID ${item.id}）`);
    }
    if (failures.length) {
      lines.push(...failures, "点击「继续上传」重试。刷新页面后请重新选择同一文件。");
    }
    showMsg(message, lines.join("\n"), !failures.length, 0);
    if (results.length) refreshDocs();
  } finally {
    button.disabled = false;
    button.textContent = failures.length ? "继续上传" : "上传";
  }
}
