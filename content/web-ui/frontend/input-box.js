import { BaseComponent, register } from './base-component.js';

const html = `
    <div class="max-w-[42rem] mx-auto w-full flex gap-3">
        <textarea
            id="prompt-input"
            rows="2"
            autofocus
            placeholder="Ask a follow-up or start a conversation (Esc to focus here)..."
            class="flex-1 bg-[#030712] border border-[#1f2937] rounded-lg p-3 text-[#f3f4f6] outline-none resize-none font-[inherit] focus:border-[#10b981]"
        ></textarea>

        <button
            id="send-btn"
            type="button"
            data-bind-attr="disabled:disabled"
            class="w-auto flex items-center justify-center px-6 py-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#059669] hover:bg-[#10b981] disabled:opacity-50 disabled:cursor-not-allowed"
        >
            Send
        </button>
    </div>
`;

const className = 'block bg-[#111827] border-t border-[#1f2937] p-4';

class InputBox extends BaseComponent {
    html = html;
    className = className;

    refs = {
        promptInput: 'textarea',
        sendBtn: 'button',
    };

    boundProps = {
        disabled: {
            initial: false,
        },
    };

    #handleKeydown = (event) => {
        if (event.ctrlKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
            event.stopPropagation();
            event.preventDefault();
            const detail = event.key === 'ArrowUp' ? 'last' : 'first';
            this.dispatchEvent(new CustomEvent('focus-message', { detail }));
            return;
        }

        if (event.key === 'Escape' && !event.ctrlKey && !event.altKey && !event.metaKey) {
            event.stopPropagation();
            event.preventDefault();
            this.dispatchEvent(new CustomEvent('engage-scroll-lock', { bubbles: true }));
            return;
        }

        if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
        if (event.key !== 'Enter') return;

        event.preventDefault();
        this.#dispatchSubmit();
    };

    listeners = [
        { target: 'sendBtn', event: 'click', handler: () => this.#dispatchSubmit() },
        { target: 'promptInput', event: 'keydown', handler: this.#handleKeydown },
    ];

    #highlightTimeout = null;
    #halted = false;

    focus() {
        this.promptInput.focus();
        this.promptInput.classList.add('!border-[#10b981]');

        clearTimeout(this.#highlightTimeout);
        this.#highlightTimeout = setTimeout(() => {
            this.promptInput.classList.remove('!border-[#10b981]');
            this.#highlightTimeout = null;
        }, 1000);
    }

    setDisabled(disabled) {
        this.#halted = disabled;
        this.disabled = disabled;
    }

    #dispatchSubmit() {
        if (this.#halted) return;

        const prompt = this.promptInput.value.trim();
        if (!prompt) return;

        this.promptInput.value = '';
        this.dispatchEvent(new CustomEvent('engage-scroll-lock', { bubbles: true }));
        this.dispatchEvent(new CustomEvent('submit', { detail: prompt }));
    }
}

register('input-box', InputBox);