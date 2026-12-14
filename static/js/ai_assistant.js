(() => {
    const form = document.getElementById('ai-question-form');
    const question = form.elements.question;
    const send = form.querySelector('[type="submit"]');
    const transcript = document.querySelector('.ai-transcript');
    const loading = document.querySelector('.ai-loading');
    const error = document.querySelector('.ai-error');
    const suggestions = document.querySelector('.ai-suggestions');
    const dateTime = new Intl.DateTimeFormat('ru-RU', {
        timeZone: 'Asia/Bishkek', dateStyle: 'short', timeStyle: 'short',
    });

    function appendInline(element, text) {
        const inline = /(?:\x60([^\x60]+)\x60)|(?:\*\*(.+?)\*\*|__(.+?)__)|(?<!\w)(?:\*([^*\n]+)\*|_([^_\n]+)_)(?!\w)/g;
        let offset = 0;
        for (const match of text.matchAll(inline)) {
            element.append(text.slice(offset, match.index));
            const [, code, bold, altBold, italic, altItalic] = match;
            const node = document.createElement(code ? 'code' : bold || altBold ? 'strong' : 'em');
            if (bold || altBold) appendInline(node, bold || altBold);
            else node.textContent = code || italic || altItalic;
            element.append(node);
            offset = match.index + match[0].length;
        }
        element.append(text.slice(offset));
    }

    function appendAnswer(element, text) {
        const lines = text.split(/\r?\n/);
        let block;
        for (let index = 0; index < lines.length; index++) {
            const line = lines[index].trim();
            if (!line) {
                block = undefined;
                continue;
            }
            if (/^(?:\x60{3,}|~{3,})/.test(line)) {
                const fence = line.match(/^(\x60{3,}|~{3,})/)[1];
                const pre = document.createElement('pre');
                const code = document.createElement('code');
                const content = [];
                while (++index < lines.length && lines[index].trim() !== fence) content.push(lines[index]);
                code.textContent = content.join('\n');
                pre.append(code);
                element.append(pre);
                block = undefined;
                continue;
            }
            if (line.includes('|') && /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[index + 1] || '')) {
                const table = document.createElement('table');
                const cells = (row) => row.trim().replace(/^\||\|$/g, '').split('|');
                const head = table.createTHead().insertRow();
                for (const label of cells(line)) {
                    const cell = document.createElement('th');
                    cell.scope = 'col';
                    appendInline(cell, label.trim());
                    head.append(cell);
                }
                const body = table.createTBody();
                index++;
                while (lines[index + 1]?.includes('|')) {
                    const row = body.insertRow();
                    for (const cell of cells(lines[++index])) appendInline(row.insertCell(), cell.trim());
                }
                const wrapper = document.createElement('div');
                wrapper.className = 'ai-table';
                wrapper.append(table);
                element.append(wrapper);
                block = undefined;
                continue;
            }
            const bullet = line.match(/^(?:([-*+•])|(\d+)[.)])\s+(.+)$/);
            const heading = line.match(/^(#{1,6})\s+(.+)$/);
            const quote = line.match(/^>\s*(.+)$/);
            if (heading) {
                const title = document.createElement('h' + Math.min(6, heading[1].length + 2));
                appendInline(title, heading[2]);
                element.append(title);
                block = undefined;
                continue;
            }
            const tag = bullet ? (bullet[1] ? 'UL' : 'OL') : quote ? 'BLOCKQUOTE' : 'P';
            if (block?.tagName !== tag) {
                block = document.createElement(tag);
                if (tag === 'OL') block.start = Number(bullet[2]);
                element.append(block);
            }
            if (bullet) {
                const item = document.createElement('li');
                appendInline(item, bullet[3]);
                block.append(item);
            } else {
                if (block.hasChildNodes()) block.append(document.createElement('br'));
                appendInline(block, quote ? quote[1] : line);
            }
        }
    }

    function appendSources(message, sources) {
        const links = document.createElement('ol');
        for (const source of sources || []) {
            if (typeof source.url !== 'string' || typeof source.title !== 'string') continue;
            try {
                const url = new URL(source.url);
                if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) continue;
                const link = document.createElement('a');
                link.href = url.href;
                link.target = '_blank';
                link.rel = 'noopener noreferrer';
                link.textContent = source.title;
                const item = document.createElement('li');
                item.value = source.id;
                item.append(link);
                links.append(item);
            } catch {
                continue;
            }
        }
        if (links.hasChildNodes()) {
            const footer = document.createElement('footer');
            footer.className = 'ai-sources';
            const heading = document.createElement('strong');
            heading.textContent = 'Источники поиска';
            footer.append(heading, links);
            message.append(footer);
        }
    }

    function renderMessage(result) {
        const text = result.content;
        const fromUser = result.role === 'user';
        const message = document.createElement('article');
        message.className = fromUser ? 'ai-message ai-message-user' : 'ai-message';
        const author = document.createElement('strong');
        author.textContent = fromUser ? 'Вы' : 'Бизнес-ассистент';
        message.append(author);
        if (result.created_at) {
            const timestamp = document.createElement('time');
            timestamp.dateTime = result.created_at;
            timestamp.textContent = dateTime.format(new Date(result.created_at));
            message.append(timestamp);
        }
        if (fromUser) {
            const paragraph = document.createElement('p');
            paragraph.textContent = text;
            message.append(paragraph);
        } else {
            const labels = new Map([['bms', 'Данные BMS'], ['general', 'Общие знания ИИ'], ['web', 'Веб-поиск']]);
            const indicator = document.createElement('div');
            indicator.className = 'ai-basis';
            indicator.textContent = (result.basis || []).map((key) => labels.get(key)).filter(Boolean).join(' · ');
            if (indicator.textContent) message.append(indicator);
            appendAnswer(message, text);
            appendSources(message, result.sources);
        }
        return message;
    }

    const workspace = document.querySelector('.ai-workspace');
    const chatList = workspace.querySelector('.ai-chat-list');
    const historyPanel = document.getElementById('ai-history');
    const historyToggle = document.getElementById('ai-history-toggle');
    const historyStatus = workspace.querySelector('.ai-history-status');
    const title = document.getElementById('ai-chat-title');
    const actions = workspace.querySelector('.ai-chat-actions');
    const newChat = workspace.querySelector('.ai-new-chat');
    const rename = workspace.querySelector('.ai-rename-chat');
    const remove = workspace.querySelector('.ai-delete-chat');
    const older = workspace.querySelector('.ai-older');
    const welcome = workspace.querySelector('.ai-empty');
    const mobile = window.matchMedia('(max-width: 920px)');
    const conversationUrl = workspace.dataset.conversations;
    let chatId = null;
    let before = null;
    let pending = null;
    let busy = false;
    let historyOpen = false;

    function makeId() {
        return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
            byte.toString(16).padStart(2, '0')).join('');
    }

    function showError(message) {
        error.textContent = message || '';
        error.hidden = !message;
    }

    function syncHistory(open, restoreFocus = false) {
        historyOpen = mobile.matches && open;
        if (restoreFocus && mobile.matches) historyToggle.focus();
        historyPanel.hidden = mobile.matches && !historyOpen;
        historyToggle.setAttribute('aria-expanded', String(!mobile.matches || historyOpen));
    }

    function setBusy(value) {
        busy = value;
        question.readOnly = value;
        transcript.setAttribute('aria-busy', String(value));
        for (const button of [send, newChat, rename, remove, older, ...chatList.querySelectorAll('button')]) {
            button.disabled = value;
        }
    }

    async function requestJson(url, method = 'GET', body) {
        const response = await fetch(url, {
            method,
            headers: method === 'GET' ? {} : {
                'Content-Type': 'application/json',
                'X-CSRF-Token': form.elements.csrf_token.value,
            },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        if (response.status === 204) return;
        const result = response.headers.get('content-type')?.includes('application/json')
            ? await response.json() : {};
        if (!response.ok || response.redirected) {
            const failure = new Error(result.error || (response.redirected || response.status === 403
                ? 'Доступ к ассистенту недоступен. Войдите в BMS снова.'
                : 'Не удалось выполнить запрос. Попробуйте немного позже.'));
            failure.status = response.redirected ? 401 : response.status;
            throw failure;
        }
        return result;
    }

    function updateSelection(id) {
        chatId = id;
        const url = new URL(location.href);
        if (id) url.searchParams.set('chat', id);
        else url.searchParams.delete('chat');
        history.replaceState(null, '', url);
        chatList.querySelectorAll('button[data-chat-id]').forEach((button) => {
            if (button.dataset.chatId === id) button.setAttribute('aria-current', 'true');
            else button.removeAttribute('aria-current');
        });
    }

    function clearChat() {
        updateSelection(null);
        pending = null;
        before = null;
        title.textContent = 'Новый чат';
        transcript.replaceChildren(welcome);
        actions.hidden = true;
        older.hidden = true;
        suggestions.hidden = false;
        question.value = '';
    }

    async function reportFailure(failure) {
        if ([401, 403, 404].includes(failure.status)) {
            clearChat();
            chatList.replaceChildren();
            historyStatus.textContent = 'История недоступна.';
            historyStatus.hidden = false;
            if (failure.status === 404) {
                try { await refreshList(); } catch { /* Keep the unavailable state. */ }
            }
        }
        showError(failure.status ? failure.message : 'Связь с BMS прервалась. Проверьте подключение и повторите попытку.');
    }

    function showConversation(chat, focusTitle = false) {
        updateSelection(chat.id);
        title.textContent = chat.title;
        actions.hidden = false;
        before = chat.before;
        older.hidden = !before;
        transcript.replaceChildren(...chat.messages.map(renderMessage));
        if (!chat.messages.length) transcript.append(welcome);
        transcript.scrollTop = transcript.scrollHeight;
        suggestions.hidden = !!chat.messages.length;
        if (focusTitle) title.focus();
    }

    async function refreshList() {
        const { conversations, today } = await requestJson(conversationUrl);
        const yesterday = new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10);
        const fragments = document.createDocumentFragment();
        let group;
        for (const chat of conversations) {
            const day = chat.updated_at.slice(0, 10);
            if (day !== group) {
                const heading = document.createElement('h3');
                heading.textContent = day === today ? 'Сегодня'
                    : day === yesterday ? 'Вчера' : day.split('-').reverse().join('.');
                fragments.append(heading);
                group = day;
            }
            const button = document.createElement('button');
            button.className = 'text-btn';
            button.type = 'button';
            button.dataset.chatId = chat.id;
            button.textContent = chat.title;
            button.disabled = busy;
            if (chat.id === chatId) button.setAttribute('aria-current', 'true');
            fragments.append(button);
        }
        chatList.replaceChildren(fragments);
        historyStatus.textContent = conversations.length ? '' : 'Сохранённых чатов пока нет.';
        historyStatus.hidden = !!conversations.length;
    }

    async function openChat(id) {
        if (busy) return;
        setBusy(true);
        showError('');
        try {
            showConversation(await requestJson(conversationUrl + '/' + id), true);
            syncHistory(false);
            pending = null;
            question.value = '';
        } catch (failure) {
            await reportFailure(failure);
        } finally {
            setBusy(false);
        }
    }

    historyToggle.addEventListener('click', () => {
        syncHistory(!historyOpen);
        if (historyOpen) newChat.focus();
    });
    historyPanel.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && historyOpen) syncHistory(false, true);
    });
    mobile.addEventListener('change', () => syncHistory(false, historyPanel.contains(document.activeElement)));
    syncHistory(false);

    newChat.addEventListener('click', () => {
        clearChat();
        showError('');
        syncHistory(false);
        question.focus();
    });

    chatList.addEventListener('click', (event) => {
        const button = event.target.closest('button[data-chat-id]');
        if (button) openChat(button.dataset.chatId);
    });

    rename.addEventListener('click', async () => {
        const name = window.prompt('Название чата', title.textContent);
        if (name === null) return;
        setBusy(true);
        showError('');
        try {
            const chat = await requestJson(conversationUrl + '/' + chatId, 'PATCH', { title: name });
            title.textContent = chat.title;
            await refreshList();
        } catch (failure) {
            await reportFailure(failure);
        } finally {
            setBusy(false);
        }
    });

    remove.addEventListener('click', async () => {
        if (!window.confirm('Удалить чат и все его сообщения?')) return;
        setBusy(true);
        showError('');
        try {
            await requestJson(conversationUrl + '/' + chatId, 'DELETE');
            clearChat();
            await refreshList();
            question.focus();
        } catch (failure) {
            await reportFailure(failure);
        } finally {
            setBusy(false);
        }
    });

    older.addEventListener('click', async () => {
        if (!before) return;
        setBusy(true);
        showError('');
        try {
            const page = await requestJson(conversationUrl + '/' + chatId + '?before=' + before);
            const offset = transcript.scrollHeight - transcript.scrollTop;
            transcript.prepend(...page.messages.map(renderMessage));
            transcript.scrollTop = transcript.scrollHeight - offset;
            before = page.before;
            older.hidden = !before;
        } catch (failure) {
            await reportFailure(failure);
        } finally {
            setBusy(false);
        }
    });

    suggestions.addEventListener('click', (event) => {
        const button = event.target.closest('[data-question]');
        if (button) {
            question.value = button.dataset.question;
            question.focus();
        }
    });

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (busy) return;
        const text = question.value.trim();
        if (!text || [...text].length > Number(question.maxLength)) {
            showError('Введите вопрос допустимой длины.');
            question.focus();
            return;
        }

        showError('');
        setBusy(true);
        loading.hidden = false;
        if (!pending || pending.text !== text) {
            pending = { text, requestId: makeId(), chatId: chatId || makeId() };
        }
        const draft = renderMessage({ content: text, role: 'user' });
        welcome.remove();
        transcript.append(draft);
        transcript.scrollTop = transcript.scrollHeight;
        try {
            if (!chatId) {
                await requestJson(conversationUrl, 'POST', { id: pending.chatId });
                updateSelection(pending.chatId);
            }
            await requestJson(form.action, 'POST', {
                question: text, conversation_id: chatId, request_id: pending.requestId,
            });
            showConversation(await requestJson(conversationUrl + '/' + chatId));
            pending = null;
            question.value = '';
            await refreshList();
        } catch (failure) {
            draft.remove();
            if (!transcript.children.length) transcript.append(welcome);
            await reportFailure(failure);
        } finally {
            loading.hidden = true;
            setBusy(false);
        }
    });

    (async () => {
        const selected = new URL(location.href).searchParams.get('chat');
        try {
            await refreshList();
            if (selected && /^[0-9a-f]{32}$/.test(selected)) await openChat(selected);
        } catch (failure) {
            historyStatus.textContent = 'Не удалось загрузить историю.';
            showError(failure.message);
        }
    })();
})();
