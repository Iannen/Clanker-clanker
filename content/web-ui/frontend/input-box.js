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
                data-link="class:sendBtnClasses"
            >
                Send
            </button>

            <label
                id="manual-mode-label"
                class="flex items-center gap-2 px-1 text-xs font-mono text-[#9ca3af] select-none cursor-pointer whitespace-nowrap"
                title="Manual mode: paste the model reply here instead of calling the model"
            >
                <input
                    id="manual-mode-toggle"
                    type="checkbox"
                    class="w-4 h-4 cursor-pointer accent-[#10b981]"
                />
                <span>manual</span>
            </label>
        </div>
    </div>
`;

const className = 'contents';

class InputBox extends EzUI {
    html = html;
    className = className;

    props = {
        hidden: false,
        focused: false,
        disabled: false,
    };

    manualMode = false;

    refs = {
        promptInput: 'textarea',
        sendBtn: 'button',
        manualToggle: '#manual-mode-toggle',
    };

    bindings = {
        wrapperClasses: () => this.hidden ? 'hidden' : 'block bg-[#111827] border-t border-[#1f2937] p-4',
        sendBtnClasses: () => this.disabled
            ? 'w-auto flex items-center justify-center px-6 py-3 font-bold text-sm border-none rounded-lg transition-colors text-white bg-[#4b5563] cursor-not-allowed'
            : 'w-auto flex items-center justify-center px-6 py-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#059669] hover:bg-[#10b981]',
        inputClasses: () => {
            const base = 'flex-1 bg-[#030712] border rounded-lg p-3 text-[#f3f4f6] outline-none resize-none font-[inherit] focus:border-[#10b981]';
            if (this.focused) {
                this.promptInput.focus();
            }
            const border = this.focused ? 'border-[#10b981]' : 'border-[#1f2937]';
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
        { target: 'manualToggle', event: 'change', handler: () => this.#dispatchManualMode() },
        { target: 'self', event: 'focusout', handler: (e) => {
            if (e.target === this.promptInput && !this.contains(e.relatedTarget)) {
                this.focused = false;
            }
        } },
    ];

    #dispatchSubmit() {
        if (this.disabled) return;

        const prompt = this.promptInput.value.trim();
        if (!prompt) return;

        this.promptInput.value = '';
        this.dispatchEvent(new CustomEvent('engage-scroll-lock', { bubbles: true }));
        this.dispatchEvent(new CustomEvent('submit', { detail: prompt }));
    }

    #dispatchManualMode() {
        this.manualMode = this.manualToggle.checked;
        this.dispatchEvent(new CustomEvent('manual-mode-change', { detail: this.manualMode }));
    }
}

register('input-box', InputBox);