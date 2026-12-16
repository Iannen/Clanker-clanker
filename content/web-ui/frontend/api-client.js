const FAILURE_SNIPPET_LIMIT = 160;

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

    async ingestFileChanges(content, { repo_name = null, domain = null, prompt = null } = {}, errorCount = 0) {
        const payload = { content, error_count: errorCount };
        // The wire contract keeps domain and prompt both present or both absent.
        if (domain && prompt) {
            payload.repo_name = repo_name;
            payload.domain = domain;
            payload.prompt = prompt;
        }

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
        const paths = {
            desktop: '/api/mode/desktop',
            llama_cpp: '/api/mode/llama_cpp',
            strata: '/api/mode/strata'
        };
        return this.#post(paths[mode], {}, 'mode');
    }

    async streamChatCompletion({ messages, max_tokens, onContent, onReasoning, onPrefill, onPerformanceTimings } = {}) {
        const response = await fetch('/v1/chat/completions', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                //model: 'qwen-47k',
                model: 'default',
                //model: 'CyberTiel-4',
                messages,
                stream: true,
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