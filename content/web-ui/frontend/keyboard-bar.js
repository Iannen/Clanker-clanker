import { EzUI, register } from './ez-ui.js';
import { apiClient } from './api-client.js';

const projectKeys = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0'];
const domainKeys = ['q', 'w', 'e', 'r', 't', 'y'];
const promptKeys = ['a', 's', 'd', 'f'];
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown']);
const boundKeys = new Set([...projectKeys, ...domainKeys, ...promptKeys, 'Enter']);

const BTN_BASE = 'kb-btn inline-flex items-center justify-center min-w-9 min-h-9 px-2 py-1 rounded-md border text-xs font-mono cursor-pointer transition-colors gap-1';
const BTN_STATES = {
    inactive: ['bg-[#030712]', 'text-[#6b7280]', 'border-[#1f2937]'],
    active: ['bg-[#064e3b]', 'text-[#6ee7b7]', 'border-[#10b981]'],
    highlighted: ['bg-[#111827]', 'text-[#f3f4f6]', 'border-[#374151]'],
};
const ALL_STATE_CLASSES = Object.values(BTN_STATES).flat();

function buildRow(label, keys) {
    const buttons = keys.map(key =>
        `<button type="button" class="${BTN_BASE} ${BTN_STATES.inactive.join(' ')}" data-key="${key}">
            <span class="key-badge font-bold">${key}</span>
            <span class="btn-label text-[0.625rem] max-w-32 overflow-hidden text-ellipsis whitespace-nowrap"></span>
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
    <div id="kb-wrap" tabindex="0" data-link="class:wrapClasses">
        <div id="kb-header" class="flex items-center gap-2 mb-2 border-l-2 border-[#10b981] pl-2 text-sm font-semibold">
            <span id="kb-glyph" class="text-xs select-none" data-link="textContent:glyph">▸</span>
            <span class="text-xs font-mono text-[#9ca3af] select-none">Ctrl+I</span>
            <span id="kb-status" class="text-sm text-[#e5e7eb] border-l border-[#374151] pl-2 ml-1" data-link="textContent:headerStatus"></span>
        </div>

        <div id="kb-zone2-wrap" data-link="class:zone2Classes">
            <div id="kb-zone2" class="flex flex-col flex-1 min-h-0">
                ${buildRow('Projects', projectKeys)}
                ${buildRow('Domains', domainKeys)}
                ${buildRow('Prompt', promptKeys)}

                <div id="kb-preview-label" class="text-sm font-mono text-[#d1d5db] mb-2 border-l-2 border-[#6ee7b7] pl-2 select-none" data-link="textContent:previewLabel">— → —</div>
                <div id="rendered" class="mt-1 font-mono text-sm flex-1 min-h-0 overflow-y-auto bg-[#030712] border border-[#1f2937] rounded p-2 whitespace-pre-wrap text-[#9ca3af]" data-link="textContent:rendered">No prompt rendered yet — select a project, domain, and prompt key</div>
            </div>
        </div>
    </div>
`;

class KeyboardBar extends EzUI {
    html = html;
    className = 'contents';

    props = {
        selectedRepo: null,
        selectedDomain: null,
        selectedPrompt: null,
        selectedRendered: null,
        previewRepo: null,
        previewDomains: null,
        previewDomain: null,
        previewPrompt: null,
        previewRendered: null,
        agent: null,
        collapsed: true,
    };

    refs = {
        wrap: '#kb-wrap',
    };
    focus() { this.wrap.focus(); }
    
    bindings = {
        glyph: () => this.collapsed ? '▸' : '▾',
        headerStatus: () => this.#selectionLabel(this.selectedRepo, this.selectedDomain, this.selectedPrompt, this.selectedRendered),
        previewLabel: () => this.#selectionLabel(this.previewRepo, this.previewDomain, this.previewPrompt, this.previewRendered),
        rendered: () => this.previewRendered?.text ?? 'No prompt rendered yet — select a project, domain, and prompt key',
        wrapClasses: () => this.collapsed
            ? 'w-full bg-[#111827] overflow-hidden flex flex-col p-4'
            : 'w-full bg-[#111827] overflow-hidden flex flex-col p-4 flex-1 min-h-0',
        zone2Classes: () => this.collapsed ? 'hidden' : 'flex flex-col flex-1 min-h-0',
    };

    listeners = [
        { target: 'self', event: 'keydown', handler: (e) => this.#onKeydown(e) },
        { target: 'self', event: 'click', handler: (e) => this.#onClick(e) },
        { target: '#kb-header', event: 'click', handler: (e) => {
            this.dispatchEvent(new CustomEvent('kb-bar-toggle', { bubbles: true }));
        } },
    ];

    #busy = false;
    #projects = [];

    setProjects(bootMap) {
        this.#projects = Object.entries(bootMap?.projects || {}).map(([name, result]) => ({
            name,
            result
        }));
        this.agent = bootMap?.agent ?? null;
        this.selectedRepo = null;
        this.selectedDomain = null;
        this.selectedPrompt = null;
        this.selectedRendered = null;
        this.previewRepo = null;
        this.previewDomains = null;
        this.previewDomain = null;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.#refreshAllStates();
    }

    #agentCount(repo) {
        return repo?.result?.agents?.length ?? 0;
    }

    #projectLabel(repo) {
        return `${repo.name} (${this.#agentCount(repo)})`;
    }

    #selectionLabel(repo, dom, prompt, rendered) {
        if (!repo) return 'Nothing selected';
        const repoLabel = this.#projectLabel(repo);
        if (!dom) return `Repo: ${repoLabel}, no domain selected`;
        if (!prompt) return `Repo: ${repoLabel}, Domain: ${dom.name}, no prompt selected`;
        if (!rendered) return `Repo: ${repoLabel}, Domain: ${dom.name}, Prompt: ${prompt.name} (rendering...)`;
        return `Repo: ${repoLabel}, Domain: ${dom.name}, Prompt: ${prompt.name} (${rendered.lines} lines, ${rendered.chars} chars)`;
    }

    #setBtn(btn, state, label) {
        btn.classList.remove(...ALL_STATE_CLASSES);
        btn.classList.add(...BTN_STATES[state]);
        const el = btn.querySelector('.btn-label');
        if (el) el.textContent = label || '';
    }

    #refreshAllStates() {
        const rows = [
            [projectKeys, this.#projects, this.previewRepo],
            [domainKeys, this.previewDomains, this.previewDomain],
            [promptKeys, this.previewDomain?.prompts, this.previewPrompt],
        ];
        rows.forEach(([keys, items, active], rowIndex) => {
            keys.forEach((key, i) => {
                const btn = this.querySelector(`.kb-btn[data-key="${key}"]`);
                if (!btn) return;
                const item = items?.[i];
                const state = !item ? 'inactive' : item === active ? 'highlighted' : 'active';
                const label = rowIndex === 0 && item ? this.#projectLabel(item) : item?.name;
                this.#setBtn(btn, state, label);
            });
        });
    }

    #onKeydown(event) {
        if (event.ctrlKey && event.key === 'Enter') {
            if (!this.previewRendered) return;
            event.stopPropagation();
            event.preventDefault();
            navigator.clipboard.writeText(this.previewRendered.text)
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
            if (!this.previewRepo || !this.previewDomain || !this.previewPrompt || !this.previewRendered) return;
            event.stopPropagation();
            event.preventDefault();
            this.selectedRepo = this.previewRepo;
            this.selectedDomain = this.previewDomain;
            this.selectedPrompt = this.previewPrompt;
            this.selectedRendered = this.previewRendered;
            this.dispatchEvent(new CustomEvent('prompt-selected', {
                detail: {
                    repo_name: this.previewRepo.name,
                    domain: this.previewDomain,
                    prompt: this.previewPrompt,
                    agent: this.agent,
                    basemsg: { role: 'user', content: this.previewRendered.text },
                }
            }));
            return;
        }

        event.stopPropagation();
        event.preventDefault();
        this.#dispatchKey(event.key);
    }

    #onClick(event) {
        const key = event.target.closest('.kb-btn')?.dataset.key;
        if (key) this.#dispatchKey(key);
    }

    #dispatchKey(key) {
        if (projectKeys.includes(key)) {
            this.#onProjectKey(key);
        } else if (domainKeys.includes(key)) {
            this.#onDomainKey(key);
        } else if (promptKeys.includes(key)) {
            this.#onPromptKey(key);
        }
    }

    #onProjectKey(key) {
        const repo = this.#projects[projectKeys.indexOf(key)];
        if (!repo) return;

        this.previewRepo = repo;
        this.previewDomains = [
            ...(repo.result.shared_domains || []),
            ...(repo.result.pud_domains || [])
        ];
        this.previewDomain = null;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.#refreshAllStates();
    }

    #onDomainKey(key) {
        const domain = this.previewDomains[domainKeys.indexOf(key)];
        if (!domain) return;

        this.previewDomain = domain;
        this.previewPrompt = null;
        this.previewRendered = null;
        this.#refreshAllStates();
    }

    async #onPromptKey(key) {
        if (this.#busy || !this.previewRepo || !this.previewDomain) return;
        const prompt = this.previewDomain.prompts?.[promptKeys.indexOf(key)];
        if (!prompt) return;

        this.#busy = true;
        try {
            const response = await apiClient.renderPrompt(this.previewRepo.name, this.previewDomain, prompt);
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
