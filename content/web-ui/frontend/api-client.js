const FAILURE_SNIPPET_LIMIT = 160;

const MODE_PATHS = {
    desktop: '/api/mode/desktop',
    llama: '/api/mode/llama',
    strata: '/api/mode/strata',
    basalt: '/api/mode/basalt'
};

const requestContextFields = (repo_name, domain, prompt, agent) => {
    const fields = {};
    if (repo_name != null) fields.repo_name = repo_name;
    if (domain != null) fields.domain = domain;
    if (prompt != null) fields.prompt = prompt;
    if (agent != null) fields.agent = agent;
    return fields;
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

    async streamChatCompletion({ messages, max_tokens, repo_name, domain, prompt, agent, onContent, onReasoning, onPrefill, onPerformanceTimings, onTurnEntries } = {}) {
        const response = await fetch('/v1/chat/completions', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                messages,
                stream: true,
                return_progress: true,
                ...(max_tokens !== undefined ? { max_tokens: max_tokens } : {}),
                ...requestContextFields(repo_name, domain, prompt, agent)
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

        const entries = [];
        let callSlots = new Map();
        let openAssistant = null;

        const openAssistantEntry = () => {
            openAssistant = { kind: 'assistant', content: '', tool_calls: [] };
            entries.push(openAssistant);
            callSlots = new Map();
        };

        const continuesSequence = () => entries.at(-1)?.kind === 'tool';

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

                const fragments = Array.isArray(delta.tool_calls) ? delta.tool_calls : null;

                if (fragments && fragments.length) {
                    if (!openAssistant || entries.at(-1) !== openAssistant) {
                        openAssistantEntry();
                    }

                    const entryText = toDeltaString(delta.content);
                    if (entryText) openAssistant.content = entryText;

                    for (const fragment of fragments) {
                        if (!fragment || typeof fragment !== 'object') continue;

                        const index = Number.isInteger(fragment.index) ? fragment.index : 0;
                        let call = callSlots.get(index);
                        if (!call) {
                            call = { id: '', name: '', arguments: '' };
                            callSlots.set(index, call);
                            openAssistant.tool_calls.push(call);
                        }

                        if (fragment.id) call.id = fragment.id;

                        const fn = fragment.function;
                        if (fn && typeof fn === 'object') {
                            if (typeof fn.name === 'string') call.name += fn.name;
                            if (typeof fn.arguments === 'string') call.arguments += fn.arguments;
                        }
                    }

                    return;
                }

                const results = Array.isArray(delta.tool_results) ? delta.tool_results : null;
                if (results && results.length) {
                    for (const result of results) {
                        if (!result || typeof result !== 'object') continue;
                        entries.push({
                            kind: 'tool',
                            tool_call_id: result.tool_call_id ?? '',
                            name: result.name ?? '',
                            content: toDeltaString(result.content)
                        });
                    }
                    openAssistant = null;
                    return;
                }

                const token = toDeltaString(delta.content);

                if (token) {
                    onContent(token);

                    if (!openAssistant || entries.at(-1) !== openAssistant) {
                        openAssistant = null;
                        if (continuesSequence()) {
                            openAssistantEntry();
                        }
                    }

                    if (openAssistant) openAssistant.content += token;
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

        if (onTurnEntries) onTurnEntries(entries);

        if (timings) onPerformanceTimings(timings);
    }
}

export const apiClient = new ApiClient();