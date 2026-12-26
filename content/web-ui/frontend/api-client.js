const FAILURE_SNIPPET_LIMIT = 160;

// Every mode path the GPU Box spec declares. switchMode validates against this
// map, so an unrecognised mode fails here rather than POSTing to undefined —
// which would resolve to the current page URL.
const MODE_PATHS = {
    desktop: '/api/mode/desktop',
    llama: '/api/mode/llama',
    strata: '/api/mode/strata',
    basalt: '/api/mode/basalt'
};

export class ApiClient {
    async #post(endpoint, options = {}, origin) {
        const response = await fetch(endpoint, {
            method: 'POST',
            ...options
        });

        if (!response.ok) {
            throw new Error(`${origin}: ${await this.#describeFailure(response)}`);
        }

        return response.json();
    }

    async #describeFailure(response) {
        const text = await response.text().catch(() => '');
        const detail = text.trim() || response.statusText;
        return detail.length > FAILURE_SNIPPET_LIMIT
            ? detail.slice(0, FAILURE_SNIPPET_LIMIT) + '…'
            : detail;
    }

    async boot() {
        const response = await fetch('/api/boot');
        if (!response.ok) throw new Error(response.statusText);
        return response.json();
    }

    async clankerize(repo_name) {
        return this.#post('/api/clankerize', {
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ repo_name })
        }, 'clankerize');
    }

    async renderPrompt(repo_name, domain, prompt) {
        return this.#post('/api/render-prompt', {
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ repo_name, domain, prompt })
        }, 'render');
    }

    // `selection` is taken undecorated: a parameter default only applies to
    // undefined, but messagesBox.getConversation() yields null until a
    // 'prompt-selected' has fired — which has not happened after boot, where
    // the keyboard bar is still collapsed. Destructuring in the body lets
    // `?? {}` absorb both cases, and the per-key defaults below then express
    // the all-nulls payload the backend accepts.
    async ingestFileChanges(content, selection, errorCount = 0) {
        const { repo_name = null, domain = null, prompt = null } = selection ?? {};

        const payload = {
            content,
            error_count: errorCount,
            repo_name,
            domain,
            prompt
        };

        const response = await fetch('/api/ingest', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });

        if (!response.ok) {
            throw new Error(`ingest: ${await this.#describeFailure(response)}`);
        }

        return response.json();
    }

    async switchMode(mode) {
        const path = MODE_PATHS[mode];
        if (!path) {
            throw new Error(`mode: unknown mode '${mode}'`);
        }
        return this.#post(path, {}, 'mode');
    }

    async streamChatCompletion({ messages, max_tokens, onContent, onReasoning, onPrefill, onPerformanceTimings } = {}) {
        // No model field is sent: the box resolves an omitted model to
        // "default". Pinning one here would override that for every caller.
        const response = await fetch('/v1/chat/completions', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                messages,
                stream: true,
                // Not declared by the spec, but undeclared fields are forwarded
                // and consumers tolerate unknown delta fields. Engines may
                // ignore it, so onPrefill may simply never fire.
                return_progress: true,
                ...(max_tokens !== undefined ? { max_tokens: max_tokens } : {})
            })
        });
        if (!response.ok) throw new Error('stream: Server error: ' + response.statusText);

        const reader = response.body.getReader();
        const decoder = new TextDecoder();

        const toDeltaString = (value) => {
            if (typeof value === 'string') return value;

            if (Array.isArray(value)) return value.filter(part => typeof part === 'string').join('');

            return '';
        };

        let buffer = '';
        let timings = null;

        const processLine = (line) => {
            if (!line.startsWith('data: ')) return;

            const dataStr = line.replace('data: ', '').trim();

            if (dataStr === '[DONE]') return;

            try {
                const json = JSON.parse(dataStr);

                if (
                    json.timings &&
                    typeof json.timings === 'object'
                ) timings = json.timings;

                if (json.prompt_progress) {
                    onPrefill(json.prompt_progress);
                }

                const delta = json.choices?.[0]?.delta ?? {};

                const reasoningToken =
                    toDeltaString(delta.reasoning_content) ||
                    toDeltaString(delta.reasoning);

                if (reasoningToken) {
                    onReasoning(reasoningToken);
                }

                const token = toDeltaString(delta.content);

                if (token) {
                    onContent(token);
                }
            } catch {}
        };

        while (true) {
            const { done, value } = await reader.read();

            if (done) break;

            buffer += decoder.decode(value, {
                stream: true
            });

            const lines = buffer.split('\n');
            buffer = lines.pop();

            for (const line of lines) {
                processLine(line);
            }
        }

        if (buffer) processLine(buffer);

        if (timings) onPerformanceTimings(timings);
    }
}

export const apiClient = new ApiClient();