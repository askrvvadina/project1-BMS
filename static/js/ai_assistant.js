(() => {
    const form = document.getElementById('ai-question-form');
    const question = form.elements.question;
    const send = form.querySelector('[type="submit"]');
    const transcript = document.querySelector('.ai-transcript');
    const loading = document.querySelector('.ai-loading');
    const error = document.querySelector('.ai-error');
    const suggestions = document.querySelector('.ai-suggestions');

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

    function addMessage(text, fromUser, result) {
        const message = document.createElement('article');
        message.className = fromUser ? 'ai-message ai-message-user' : 'ai-message';
        const author = document.createElement('strong');
        author.textContent = fromUser ? 'Вы' : 'AI-ассистент';
        message.append(author);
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
        transcript.append(message);
        transcript.scrollTop = transcript.scrollHeight;
    }

    suggestions.addEventListener('click', (event) => {
        const button = event.target.closest('[data-question]');
        if (button) {
            question.value = button.dataset.question;
            question.focus();
        }
    });

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (send.disabled) return;
        const text = question.value.trim();
        if (!text || [...text].length > Number(question.maxLength)) {
            error.textContent = `Введите вопрос длиной до ${question.maxLength} символов.`;
            error.hidden = false;
            question.focus();
            return;
        }

        error.hidden = true;
        loading.hidden = false;
        send.disabled = true;
        try {
            addMessage(text, true);
            question.value = '';
            const response = await fetch(form.action, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRF-Token': form.elements.csrf_token.value,
                },
                body: JSON.stringify({ question: text }),
            });
            const result = response.headers.get('content-type')?.includes('application/json')
                ? await response.json() : {};
            if (response.ok && typeof result.answer === 'string') {
                addMessage(result.answer, false, result);
            } else {
                error.textContent = result.error || (response.redirected || response.status === 403
                    ? 'Доступ к ассистенту недоступен. Войдите в BMS снова.'
                    : 'Не удалось получить ответ. Попробуйте немного позже.');
                error.hidden = false;
            }
        } catch {
            error.textContent = 'Связь с BMS прервалась. Проверьте подключение и повторите попытку.';
            error.hidden = false;
        } finally {
            loading.hidden = true;
            send.disabled = false;
            if (!error.hidden && !question.value) question.value = text;
        }
    });
})();
