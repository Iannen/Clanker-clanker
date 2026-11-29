import { BaseComponent, register } from './base-component.js';

const html = `
    <div tabindex="-1" class="flex flex-col w-full items-end transition-all duration-200 rounded-xl p-2">
        <details class="reasoning-section hidden mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60">
            <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
                Reasoning
            </summary>
            <div class="reasoning-body px-3 pt-1 pb-3 text-xs leading-relaxed text-[#9ca3af] font-mono whitespace-pre-wrap"></div>
        </details>

        <details open class="content-section mb-2 rounded-2xl max-w-[70%] w-full text-[#e5e7eb]">
            <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
                Content: 0 characters
            </summary>
            <div class="content-body px-4 whitespace-pre-wrap w-full text-left leading-[1.6]"></div>
        </details>

        <div class="stats-footer hidden w-full max-w-[48rem] px-3 pt-2 mt-2 border-t border-[#1f2937]/50 text-xs leading-relaxed text-[#9ca3af] font-mono"></div>
    </div>
`;

const className = 'flex flex-col w-full my-4';

class UserMessage extends BaseComponent {
    html = html;
    className = className;

    counter = 0;

    refs = {
        wrapper: ':scope > div',
        contentElement: '.content-section',
        contentSummary: '.content-section > summary',
        contentBody: '.content-section .content-body',
    };

    #content = '';

    get content() { return this.#content; }

    set content(value) {
        this.#content = String(value ?? '');
        if (this.initialized) {
            this.#renderContent();
            this.#renderSummary();
        }
    }

    async setup() {
        this.#renderContent();
        this.#renderSummary();
    }

    focus() { this.wrapper.focus(); }

    toggleContent() {
        this.contentElement.toggleAttribute('open');
        this.#renderSummary();
    }

    #renderSummary() {
        if (!this.contentElement || !this.contentSummary) return;
        const icon = this.contentElement?.open ? '▼' : '▶';
        this.contentSummary.textContent = `(${icon}, ctrl+2) Content: ${this.#content.length} characters`;
    }

    #renderContent() {
        if (!this.contentBody) return;
        this.contentBody.textContent = this.#content;
    }

    setSelected(selected) {
        this.wrapper.classList.toggle('bg-[#111827]/80', Boolean(selected));
        this.wrapper.classList.toggle('shadow-[0_0_0_1px_#10b981]', Boolean(selected));
    }

    scrollIntoView(options = {}) { this.wrapper.scrollIntoView({ behavior: 'smooth', block: 'nearest', ...options }); }
}

register('user-message', UserMessage);