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

// The request config a context-dependent tool is defined by. Omitted rather
// than sent as null: the backend's deserialize_domain_prompt distinguishes an
// absent key from a present one, so a null arrives as present. The same null
// reaches here as in ingestFileChanges, because getConversation() yields null
// until a 'prompt-selected' has fired.
const requestContextFields = (repo_name, domain, prompt) => {
    const fields = {};
    if (repo_name != null) fields.repo_name = repo_name;
    if (domain != null) fields.domain = domain;
    if (prompt != null) fields.prompt = prompt;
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

    // `repo_name`, `domain` and `prompt` are the request config, carried on the
    // completions call so the backend can resolve the context a document-family
    // tool needs. `onTurnEntries` receives the ordered sequence this turn
    // produced: assistant entries and tool results in arrival order. A box that
    // never sends either delta field yields an empty array, so an ordinary chat
    // turn is unaffected and the caller falls back to the text aggregate.
    async streamChatCompletion({ messages, max_tokens, repo_name, domain, prompt, onContent, onReasoning, onPrefill, onPerformanceTimings, onTurnEntries } = {}) {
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
                ...(max_tokens !== undefined ? { max_tokens: max_tokens } : {}),
                ...requestContextFields(repo_name, domain, prompt)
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

        // --- tool sequence assembly ---
        // Ordered, and the caller's history is built from it rather than from
        // the text aggregate: one turn that goes text, call A, text, call B,
        // answer is five messages, and no single assistant message can carry
        // both results without losing where each text block sat.
        const entries = [];
        // index -> the call being folded. Engines split a call across deltas,
        // so index is the only key that ties the pieces together — the same
        // rule the proxy applies server-side in _merge_tool_call.
        let callSlots = new Map();
        // The assistant entry currently collecting. Null outside a sequence:
        // plain text with no preceding tool result is the aggregate's business,
        // not the sequence's.
        let openAssistant = null;

        const openAssistantEntry = () => {
            openAssistant = { kind: 'assistant', content: '', tool_calls: [] };
            entries.push(openAssistant);
            callSlots = new Map();
        };

        // A content frame belongs to the sequence only once the sequence has
        // something to be after — that is, after a tool result. Until then it
        // is streamed text and nothing else.
        const continuesSequence = () => entries.at(-1)?.kind === 'tool';

        // One frame in, one delta field of it read. The tool-call and
        // tool-result branches each finish the frame, so they return rather
        // than falling through to the content branch below — `continue` is not
        // available here, this being a callback and not a loop.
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
                    // An assembled call. Its content is the round's whole text
                    // and belongs to the entry, not to the display aggregate:
                    // anything already streamed was forwarded when it arrived.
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