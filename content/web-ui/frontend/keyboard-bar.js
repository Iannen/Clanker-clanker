import { EzUI, register } from './ez-ui.js';
import { apiClient } from './api-client.js';

const sharedDomKeys = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0'];
const pudDomKeys = ['q', 'w', 'e', 'r'];
const promptKeys = ['a', 's', 'd', 'f'];
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown']);
const boundKeys = new Set([...sharedDomKeys, ...pudDomKeys, ...promptKeys, 'Enter']);

function buildRow(label, keys) {
    const buttons = keys.map(key =>
        `<button type="button" class="kb-btn kb-inactive" data-key="${key}">
            <span class="key-badge">${key}</span>
            <span class="btn-label"></span>
        </button>`
    ).join('\n            ');

    return `
        <div class="kb-row mb-3" data-row="${label}">
            <div class="text-xs font-mono text-[#6b7280] mb-1 uppercase tracking-wider">${label}</div>
            <div class="flex gap-1 flex-wrap">
                ${buttons}
            </div>
        </div>`;
}

const html = `
    <style>
        .kb-btn {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            min-width: 2.25rem;
            min-height: 2.25rem;
            padding: 0.25rem 0.5rem;
            border-radius: 0.375rem;
            border: 1px solid #1f2937;
            background: #030712;
            color: #9ca3af;
            font-family: monospace;
            font-size: 0.75rem;
            cursor: pointer;
            transition: background 0.15s, color 0.15s, border-color 0.15s;
            gap: 0.25rem;
        }
        .kb-btn .key-badge { font-weight: 700; }
        .kb-btn .btn-label {
            font-size: 0.625rem;
            max-width: 8rem;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .kb-inactive { background: #030712; color: #6b7280; border-color: #1f2937; }
        .kb-active { background: #064e3b; color: #6ee7b7; border-color: #10b981; }
        .kb-highlighted { background: #111827; color: #f3f4f6; border-color: #374151; }
        #kb-zone2[hidden] { display: none; }
    </style>

    <div id="kb-header" class="flex items-center gap-2 mb-2 border-l-2 border-[#10b981] pl-2 text-sm font-semibold">
        <span id="kb-glyph" class="text-xs select-none" data-link="textContent:glyph">▸</span>
        <span class="text-xs font-mono text-[#9ca3af] select-none">Ctrl+I</span>
        <span id="kb-status" class="text-sm text-[#e5e7eb] border-l border-[#374151] pl-2 ml-1" data-link="textContent:headerStatus"></span>
    </div>

    <div id="kb-zone2" class="flex flex-col flex-1 min-h-0" data-link="hidden:collapsed">
        ${buildRow('Shared-Dom', sharedDomKeys)}
        ${buildRow('Pud-Dom', pudDomKeys)}
        ${buildRow('Prompt', promptKeys)}

        <div id="kb-preview-label" class="text-sm font-mono text-[#d1d5db] mb-2 border-l-2 border-[#6ee7b7] pl-2 select-none" data-link="textContent:previewLabel">— → —</div>
        <div id="rendered" class="mt-1 font-mono text-sm flex-1 overflow-y-auto bg-[#030712] border border-[#1f2937] rounded p-2 whitespace-pre-wrap text-[#9ca3af]" data-link="textContent:rendered">No prompt rendered yet — select a domain and prompt key</div>
    </div>
`;

class KeyboardBar extends EzUI {
    html = html;
    className = 'w-full bg-[#111827] overflow-hidden flex flex-col p-4';

    props = {
        selectedDomain: null,
        selectedPrompt: null,
        selectedRendered: null,
        previewDomain: null,
        previewPrompt: null,
        previewRendered: null,
    };

    bindings = {
        collapsed: true,
        glyph: () => this.collapsed ? '▸' : '▾',
        headerStatus: () => this.#selectionLabel(this.selectedDomain, this.selectedPrompt, this.selectedRendered),
        previewLabel: () => this.#selectionLabel(this.previewDomain, this.previewPrompt, this.previewRendered),
        rendered: () => this.previewRendered?.text ?? 'No prompt rendered yet — select a domain and prompt key',
    };

    listeners = [
        { target: 'self', event: 'keydown', handler: (e) => this.#onKeydown(e) },
        { target: 'self', event: 'click', handler: (e) => this.#onClick(e) },
    ];

    #busy = false;
    #sharedDomains = [];
    #pudDomains = [];
    basemsg = null;

    isExpanded() { return !this.collapsed; }
    getSelected() { return { domain: this.selectedDomain, prompt: this.selectedPrompt }; }

    setExpanded(expanded) {
        this.collapsed = !expanded;
        this.classList.toggle('flex-1', expanded);
        this.classList.toggle('min-h-0', expanded);
    }

    toggleExpanded() { this.setExpanded(!this.isExpanded()); }

    setDomains(shared, pud) {
        this.#sharedDomains = shared || [];
        this.#pudDomains = pud || [];
        this.selectedDomain = null;
        this.selectedPrompt = null;
        this.selectedRendered = null;
        this.previewDomain = null;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.basemsg = null;
        this.#refreshAllStates();
    }

    async setSelected(data) {
        if (!data) return;

        this.selectedDomain = data.domain ?? null;
        this.selectedPrompt = data.prompt ?? null;
        this.selectedRendered = null;
        this.previewDomain = null;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.#refreshAllStates();

        if (!this.selectedDomain || !this.selectedPrompt) {
            this.basemsg = null;
            return;
        }

        const response = await apiClient.renderPrompt(this.selectedDomain, this.selectedPrompt);
        this.selectedRendered = response;
        this.basemsg = { role: 'user', content: response.text };
    }

    #selectionLabel(dom, prompt, rendered) {
        if (!dom && !prompt) return 'Nothing selected';
        if (!prompt) return `Domain: ${dom.name}, no prompt selected`;
        if (!rendered) return `Domain: ${dom.name}, Prompt: ${prompt.name} (rendering...)`;
        return `Domain: ${dom.name}, Prompt: ${prompt.name} (${rendered.lines} lines, ${rendered.chars} chars)`;
    }

    #setBtn(btn, state, label) {
        btn.classList.remove('kb-active', 'kb-highlighted', 'kb-inactive');
        btn.classList.add(`kb-${state}`);
        const el = btn.querySelector('.btn-label');
        if (el) el.textContent = label || '';
    }

    #refreshAllStates() {
        const rows = [
            [sharedDomKeys, this.#sharedDomains, this.previewDomain],
            [pudDomKeys, this.#pudDomains, this.previewDomain],
            [promptKeys, this.previewDomain?.prompts, this.previewPrompt],
        ];
        for (const [keys, items, active] of rows) {
            keys.forEach((key, i) => {
                const btn = this.querySelector(`.kb-btn[data-key="${key}"]`);
                if (!btn) return;
                const item = items?.[i];
                const state = !item ? 'inactive' : item === active ? 'highlighted' : 'active';
                this.#setBtn(btn, state, item?.name);
            });
        }
    }

    #onKeydown(event) {
        if (event.ctrlKey && event.key === 'Enter') {
            if (!this.basemsg) return;
            event.stopPropagation();
            event.preventDefault();
            navigator.clipboard.writeText(this.basemsg.content)
                .then(() => this.dispatchEvent(new CustomEvent('prompt-copied')))
                .catch(() => this.dispatchEvent(new CustomEvent('kb-bar-error', { detail: '❌ Failed to copy to clipboard' })));
            return;
        }

        if (event.ctrlKey || event.altKey || event.metaKey) return;

        if (SCROLL_KEYS.has(event.key)) {
            const pane = this.querySelector('#rendered');
            if (!pane) return;
            event.stopPropagation();
            event.preventDefault();
            const amount = event.key === 'ArrowUp' ? -40
                : event.key === 'ArrowDown' ? 40
                : event.key === 'PageUp' ? -pane.clientHeight * 0.75
                : pane.clientHeight * 0.75;
            pane.scrollBy({ top: amount, behavior: event.repeat ? 'auto' : 'smooth' });
            return;
        }

        if (!boundKeys.has(event.key)) return;

        if (event.key === 'Enter') {
            if (!this.previewRendered) return;
            event.stopPropagation();
            event.preventDefault();
            this.selectedDomain = this.previewDomain;
            this.selectedPrompt = this.previewPrompt;
            this.selectedRendered = this.previewRendered;
            this.basemsg = { role: 'user', content: this.previewRendered.text };
            this.dispatchEvent(new CustomEvent('prompt-selected'));
            return;
        }

        event.stopPropagation();
        event.preventDefault();
        this.#dispatchKey(event.key);
    }

    #onClick(event) {
        if (this.collapsed) {
            this.setExpanded(true);
            return;
        }
        const key = event.target.closest('.kb-btn')?.dataset.key;
        if (key) this.#dispatchKey(key);
    }

    #dispatchKey(key) {
        if (sharedDomKeys.includes(key) || pudDomKeys.includes(key)) {
            this.#onDomainKey(key);
        } else if (promptKeys.includes(key)) {
            this.#onPromptKey(key);
        }
    }

    #onDomainKey(key) {
        const isShared = sharedDomKeys.includes(key);
        const domains = isShared ? this.#sharedDomains : this.#pudDomains;
        const keys = isShared ? sharedDomKeys : pudDomKeys;
        const domain = domains[keys.indexOf(key)];
        if (!domain) return;

        this.previewDomain = domain;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.#refreshAllStates();
    }

    async #onPromptKey(key) {
        if (this.#busy || !this.previewDomain) return;
        const prompt = this.previewDomain.prompts?.[promptKeys.indexOf(key)];
        if (!prompt) return;

        this.#busy = true;
        try {
            const response = await apiClient.renderPrompt(this.previewDomain, prompt);
            this.previewPrompt = prompt;
            this.previewRendered = response;
            this.#refreshAllStates();
        } catch (error) {
            this.dispatchEvent(new CustomEvent('kb-bar-error', { detail: '❌ ' + (error.message || 'Prompt render failed') }));
        } finally {
            this.#busy = false;
        }
    }
}

register('keyboard-bar', KeyboardBar);