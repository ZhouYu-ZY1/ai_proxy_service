function initChatPage() {
    onModelChange();
}

let chatHistory = [];
let isGenerating = false;
let uploadedImages = [];

const CHAT_IMAGE_MODELS = new Set(['gpt-image-2', 'dall-e-3', 'dall-e-2']);

function isImageModel(model) {
    return CHAT_IMAGE_MODELS.has(model);
}

function onModelChange() {
    const model = document.getElementById('modelSelect')?.value;
    if (!model) return;

    const imgMode = isImageModel(model);
    document.getElementById('sectionStream').style.display = imgMode ? 'none' : '';
    document.getElementById('sectionSystem').style.display = imgMode ? 'none' : '';
    document.getElementById('imgUploadArea').style.display = imgMode ? 'block' : 'none';
    if (!imgMode) clearUploadedImages();
    document.getElementById('userInput').placeholder = imgMode
        ? '输入图像描述（prompt），Enter 发送…'
        : '输入消息，Shift+Enter 换行，Enter 发送…';
}

function autoResize(el) {
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 160) + 'px';
}

function handleKey(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
    }
}

function scrollToBottom() {
    const messages = document.getElementById('messages');
    if (messages) messages.scrollTop = messages.scrollHeight;
}

function clearChat() {
    chatHistory = [];
    const messages = document.getElementById('messages');
    if (!messages) return;
    messages.innerHTML = `<div class="empty-state" id="emptyState">
        <div class="empty-icon">💬</div>
        <div class="empty-title">开始一段对话</div>
        <div class="empty-sub">在左侧选择模型和参数，然后在下方输入消息发送</div>
    </div>`;
}

function appendUserMsg(text, imageUrls) {
    const empty = document.getElementById('emptyState');
    if (empty) empty.remove();
    const el = document.createElement('div');
    el.className = 'msg user';
    let imagesHtml = '';
    if (imageUrls && imageUrls.length > 0) {
        imagesHtml = '<div class="msg-images">' +
            imageUrls.map(url => `<img src="${url}" alt="" onclick="window.open(this.src,'_blank')">`).join('') +
            '</div>';
    }
    el.innerHTML = `<div class="msg-avatar">你</div>
        <div class="msg-content">${imagesHtml}${escapeHtml(text).replace(/\n/g, '<br>')}</div>`;
    document.getElementById('messages').appendChild(el);
    scrollToBottom();
}

function createAssistantMsg() {
    const el = document.createElement('div');
    el.className = 'msg assistant';
    el.innerHTML = `<div class="msg-avatar">AI</div>
        <div class="msg-content">
            <div class="msg-loading"><span></span><span></span><span></span></div>
        </div>`;
    document.getElementById('messages').appendChild(el);
    scrollToBottom();
    return el.querySelector('.msg-content');
}

function escapeHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function renderMarkdown(text) {
    text = text.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, lang, code) => {
        return `<pre><code>${escapeHtml(code.trim())}</code></pre>`;
    });
    text = text.replace(/`([^`]+)`/g, (_, c) => `<code>${escapeHtml(c)}</code>`);
    text = text.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    text = text.replace(/\*(.+?)\*/g, '<em>$1</em>');
    return text.split(/\n\n+/).map(p => {
        if (p.startsWith('<pre>')) return p;
        return `<p>${p.replace(/\n/g, '<br>')}</p>`;
    }).join('');
}

async function sendMessage() {
    if (isGenerating) return;
    const input = document.getElementById('userInput');
    const text = input.value.trim();
    if (!text) return;

    const model = document.getElementById('modelSelect').value;
    const apiKey = document.getElementById('apiKey').value.trim();
    const stream = document.getElementById('streamToggle').checked;
    const systemPrompt = document.getElementById('systemPrompt').value.trim();

    input.value = '';
    input.style.height = 'auto';
    isGenerating = true;
    document.getElementById('sendBtn').disabled = true;

    const imageUrls = uploadedImages.map(i => i.url);
    const imageFiles = uploadedImages.map(i => i.file);

    appendUserMsg(text, imageUrls);
    if (imageFiles.length > 0) {
        uploadedImages = [];
        renderThumbs();
    }
    const contentEl = createAssistantMsg();

    chatHistory.push({ role: 'user', content: text });

    try {
        if (isImageModel(model)) {
            if (imageUrls.length > 0) {
                await callImageEdit(model, apiKey, text, contentEl, imageFiles);
            } else {
                await callImageGen(model, apiKey, text, contentEl);
            }
        } else if (model.startsWith('openai-')) {
            await callOpenAI(model, apiKey, stream, systemPrompt, contentEl);
        } else {
            await callAnthropic(model, apiKey, stream, systemPrompt, contentEl);
        }
    } catch (e) {
        contentEl.innerHTML = `<span style="color:#ef4444">错误：${escapeHtml(e.message)}</span>`;
        chatHistory.pop();
    } finally {
        isGenerating = false;
        document.getElementById('sendBtn').disabled = false;
        scrollToBottom();
    }
}

async function callOpenAI(model, apiKey, stream, systemPrompt, contentEl) {
    const messages = [];
    if (systemPrompt) messages.push({ role: 'system', content: systemPrompt });
    messages.push(...chatHistory);

    const resp = await fetch(proxyUrl('/v1/chat/completions'), {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'Authorization': `Bearer ${apiKey}`,
        },
        body: JSON.stringify({ model, messages, stream }),
    });

    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);

    let fullText = '';
    if (stream) {
        contentEl.innerHTML = '<span class="cursor"></span>';
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = '';

        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            const lines = buf.split('\n');
            buf = lines.pop();
            for (const line of lines) {
                if (!line.startsWith('data:')) continue;
                const data = line.slice(5).trim();
                if (data === '[DONE]') continue;
                try {
                    const parsed = JSON.parse(data);
                    const delta = parsed.choices?.[0]?.delta?.content || '';
                    fullText += delta;
                    contentEl.innerHTML = renderMarkdown(fullText) + '<span class="cursor"></span>';
                    scrollToBottom();
                } catch {}
            }
        }
        contentEl.innerHTML = renderMarkdown(fullText);
    } else {
        const data = await resp.json();
        fullText = data.choices?.[0]?.message?.content || '';
        contentEl.innerHTML = renderMarkdown(fullText);
    }

    if (fullText) chatHistory.push({ role: 'assistant', content: fullText });
}

async function callAnthropic(model, apiKey, stream, systemPrompt, contentEl) {
    const messages = chatHistory.map(m => ({ role: m.role, content: m.content }));
    const body = { model, messages, stream };
    if (systemPrompt) body.system = systemPrompt;

    const resp = await fetch(proxyUrl('/v1/messages'), {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'x-api-key': apiKey,
            'anthropic-version': '2023-06-01',
        },
        body: JSON.stringify(body),
    });

    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);

    let fullText = '';
    let thinkingText = '';

    if (stream) {
        contentEl.innerHTML = '<span class="cursor"></span>';
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = '';

        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            const lines = buf.split('\n');
            buf = lines.pop();
            for (const line of lines) {
                if (!line.startsWith('data:')) continue;
                try {
                    const ev = JSON.parse(line.slice(5).trim());
                    if (ev.type === 'content_block_delta') {
                        const delta = ev.delta;
                        if (delta.type === 'thinking_delta') thinkingText += delta.thinking || '';
                        if (delta.type === 'text_delta') fullText += delta.text || '';
                    }
                    contentEl.innerHTML = buildAnthropicHTML(thinkingText, fullText, true);
                    scrollToBottom();
                } catch {}
            }
        }
        contentEl.innerHTML = buildAnthropicHTML(thinkingText, fullText, false);
    } else {
        const data = await resp.json();
        for (const block of data.content || []) {
            if (block.type === 'thinking') thinkingText += block.thinking || '';
            if (block.type === 'text') fullText += block.text || '';
        }
        contentEl.innerHTML = buildAnthropicHTML(thinkingText, fullText, false);
    }

    if (fullText) chatHistory.push({ role: 'assistant', content: fullText });
}

function buildAnthropicHTML(thinking, text, streaming) {
    let html = '';
    if (thinking) {
        html += `<div class="thinking-block">
            <div class="thinking-header" onclick="toggleThinking(this)">
                <span class="thinking-toggle">▶</span>
                <span>思考过程</span>
            </div>
            <div class="thinking-content">${escapeHtml(thinking)}</div>
        </div>`;
    }
    html += renderMarkdown(text);
    if (streaming) html += '<span class="cursor"></span>';
    return html;
}

function toggleThinking(headerEl) {
    const content = headerEl.nextElementSibling;
    const arrow = headerEl.querySelector('.thinking-toggle');
    const visible = content.classList.toggle('visible');
    arrow.classList.toggle('open', visible);
}

function onFileSelect(e) {
    addFiles(Array.from(e.target.files));
    e.target.value = '';
}

function onDragOver(e) {
    e.preventDefault();
    e.currentTarget.classList.add('drag-over');
}

function onDragLeave(e) {
    e.currentTarget.classList.remove('drag-over');
}

function onDrop(e) {
    e.preventDefault();
    e.currentTarget.classList.remove('drag-over');
    addFiles(Array.from(e.dataTransfer.files).filter(f => f.type.startsWith('image/')));
}

function addFiles(files) {
    const remaining = 16 - uploadedImages.length;
    files.slice(0, remaining).forEach(f => {
        uploadedImages.push({ file: f, url: URL.createObjectURL(f) });
    });
    if (files.length > remaining) showToast('最多 16 张，已忽略多余图片');
    renderThumbs();
}

function removeImage(idx) {
    URL.revokeObjectURL(uploadedImages[idx].url);
    uploadedImages.splice(idx, 1);
    renderThumbs();
}

function clearUploadedImages() {
    uploadedImages.forEach(i => URL.revokeObjectURL(i.url));
    uploadedImages = [];
    const zone = document.getElementById('imgUploadZone');
    if (zone) renderThumbs();
}

function renderThumbs() {
    const zone = document.getElementById('imgUploadZone');
    if (!zone) return;
    const hint = uploadedImages.length === 0
        ? '<span class="img-upload-hint">📎 点击或拖入参考图进行图生图（最多 16 张）</span>'
        : '';
    const thumbs = uploadedImages.map((img, i) => `
        <div class="img-thumb-wrap">
            <img class="img-thumb" src="${img.url}" alt="">
            <button class="img-thumb-del" onclick="event.stopPropagation();removeImage(${i})">×</button>
        </div>`).join('');
    const count = uploadedImages.length > 0
        ? `<span class="img-count">${uploadedImages.length}/16</span>`
        : '';
    zone.innerHTML = hint + thumbs + count;
}

async function callImageGen(model, apiKey, prompt, contentEl) {
    const resp = await fetch(proxyUrl('/v1/images/generations'), {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'Authorization': `Bearer ${apiKey}`,
        },
        body: JSON.stringify({ model, prompt, n: 1 }),
    });

    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);

    const data = await resp.json();
    const item = data.data?.[0];
    if (!item) throw new Error('响应中无图像数据');

    const src = item.b64_json ? `data:image/png;base64,${item.b64_json}` : item.url;
    if (!src) throw new Error('响应中无图像 URL 或 base64 数据');

    let html = `<img class="msg-image" src="${escapeHtml(src)}" alt="generated image" onclick="window.open(this.src,'_blank')">`;
    if (item.revised_prompt) html += `<div class="revised-prompt">✏️ ${escapeHtml(item.revised_prompt)}</div>`;
    contentEl.innerHTML = html;
    chatHistory.pop();
}

async function callImageEdit(model, apiKey, prompt, contentEl, imageFiles) {
    const form = new FormData();
    form.append('model', model);
    form.append('prompt', prompt);
    form.append('n', '1');
    imageFiles.forEach(f => form.append('image[]', f, f.name));

    const resp = await fetch(proxyUrl('/v1/images/edits'), {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${apiKey}` },
        body: form,
    });

    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);

    const data = await resp.json();
    const items = data.data || [];
    if (!items.length) throw new Error('响应中无图像数据');

    let html = items.map(item => {
        const src = item.b64_json ? `data:image/png;base64,${item.b64_json}` : item.url;
        return `<img class="msg-image" src="${escapeHtml(src)}" alt="edited image" onclick="window.open(this.src,'_blank')">`;
    }).join('');
    if (items[0]?.revised_prompt) html += `<div class="revised-prompt">✏️ ${escapeHtml(items[0].revised_prompt)}</div>`;
    contentEl.innerHTML = html;
    chatHistory.pop();
}
