import { EzUI, register } from './ez-ui.js';

const html = `
    <div class="input-box-wrapper" data-link="class:wrapperClasses">
        <div class="max-w-[42rem] mx-auto w-full flex gap-3">
            <textarea
                id="prompt-input"
                rows="2"
                autofocus
                placeholder="Ask a follow-up or start a conversation (Esc to focus here)..."
                data-link="class:inputClasses"
            ></textarea>

            <button
                id="send-btn"
                type="button"
                data-link="disabled:disabled"
                class="w-auto flex items-center justify-center px-6 py-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#059669] hover:bg-[#10b981] disabled:opacity-50 disabled:cursor-not-allowed"
            >
                Send
            </button>
        </div>
    </div>
`;

const className = 'contents';

class InputBox extends EzUI {
    html = html;
    className = className;

    props = {
        hidden: false,
        highlighted: false,
    };

    refs = {
        promptInput: 'textarea',
        sendBtn: 'button',
    };

    bindings = {
        disabled: false,
        wrapperClasses: () => this.hidden ? 'hidden' : 'block bg-[#111827] border-t border-[#1f2937] p-4',
        inputClasses: () => {
            const base = 'flex-1 bg-[#030712] border rounded-lg p-3 text-[#f3f4f6] outline-none resize-none font-[inherit] focus:border-[#10b981]';
            const border = this.highlighted ? 'border-[#10b981]' : 'border-[#1f2937]';
            return `${base} ${border}`;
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
        this.highlighted = true;
        requestAnimationFrame(() => {
            this.promptInput.focus();
        });
        
        clearTimeout(this.#highlightTimeout);
        this.#highlightTimeout = setTimeout(() => {
            this.highlighted = false;
            //this.schedulePatch();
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