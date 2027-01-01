import { EzUI, register } from './ez-ui.js';
import { apiClient, Conversation } from './api-client.js';
import './toast.js';
import './messages-box.js';
import './input-box.js';
import './keyboard-bar.js';
import './sidepanel-left.js';
import './sidepanel-right.js';

const html = `
    <sidepanel-left></sidepanel-left>
    <div class="flex flex-col flex-1 min-h-0">
        <keyboard-bar></keyboard-bar>
        <messages-box></messages-box>
        <input-box></input-box>
    </div>
    <sidepanel-right></sidepanel-right>
    <toast-notification></toast-notification>
`;

const className = 'flex flex-col h-screen overflow-hidden antialiased lg:grid lg:grid-cols-[260px_1fr_260px] bg-[#030712] text-[#f3f4f6] font-sans';

class ClankerApp extends EzUI {
    html = html;
    className = className;

    refs = {
        inputBox: 'input-box',
        messagesBox: 'messages-box',
        keyboardBar: 'keyboard-bar',
        toast: 'toast-notification',
    };

    #handleGlobalKeydown = (event) => {
        if (event.shiftKey) return;

        if (event.ctrlKey && (event.key === 'I' || event.key === 'i')) {
            event.preventDefault();
            this.#toggleKeyboardBar();
            return;
        }

        if (event.ctrlKey && event.key === 'Enter') {
            event.preventDefault();
            this.#copySelected();
            return;
        }

        if (event.ctrlKey && event.key === '1') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleReasoning();
            return;
        }

        if (event.ctrlKey && event.key === '2') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleContent();
            return;
        }

        if (event.ctrlKey && event.key === '3') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleTools();
            return;
        }
    };

    listeners = [
        { target: 'inputBox', event: 'submit', handler: async (e) => {
            const prompt = e.detail;
            this.inputBox.disabled = true;
            try {
                await this.#handleViaApi(prompt);
            } catch (error) {
                this.toast.show('❌ ' + (error.message || 'Turn failed'));
            } finally {
                this.inputBox.disabled = false;
            }
        } },
        { target: 'keyboardBar', event: 'prompt-selected', handler: (e) => {
            this.messagesBox.clear();
            this.messagesBox.setConversation(e.detail);
            this.keyboardBar.collapsed = true;
            this.messagesBox.hidden = false;
            this.inputBox.hidden = false;
            this.inputBox.focused = true
        } },
        { target: 'keyboardBar', event: 'kb-bar-toggle', handler: () => {
            this.#toggleKeyboardBar();
        } },
        { target: 'keyboardBar', event: 'prompt-copied', handler: (e) => {
            this.toast.show('📋 Prompt copied to clipboard');
        } },
        { target: 'keyboardBar', event: 'kb-bar-error', handler: (e) => {
            this.toast.show(e.detail);
        } },
        { target: 'self', event: 'engage-scroll-lock', handler: () => {
            this.messagesBox.scrollLock = true;
        } },
        { target: 'messagesBox', event: 'focus-input', handler: () => {
            this.inputBox.focused = true
        } },
        { target: 'inputBox', event: 'focus-message', handler: (e) => {
            if (!this.messagesBox.hasMessages()) {
                this.toast.show('No messages yet');
                return;
            }
            const detail = e.detail;
            if (detail === 'first') {
                this.messagesBox.selectMsg('first');
            } else if (detail === 'last') {
                this.messagesBox.selectMsg('last');
            }
        } },
        { target: 'document', event: 'keydown', handler: this.#handleGlobalKeydown },
    ];

    async setup() {
        this.inputBox.disabled = true;
        try {
            const bootMap = await apiClient.boot();
            this.keyboardBar.setProjects(bootMap);
            this.messagesBox.welcomeText = "Bootstrap completed successfully";
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Boot failed'));
        }
        this.inputBox.disabled = false;
        this.inputBox.focused = true
    }

    #toggleKeyboardBar() {
        let input_selected = this.keyboardBar.collapsed
        this.keyboardBar.collapsed = !input_selected;
        this.messagesBox.hidden = input_selected;
        this.inputBox.hidden = input_selected;
        if (!input_selected) {
            this.inputBox.focused = true
        } else {
        this.keyboardBar.focus();
        }
    }

    async #copySelected() {
        const msg = this.messagesBox.getSelectedMsg();
        if (!msg || !msg.content) {
            this.toast.show('No message selected');
            return;
        }
        try {
            await navigator.clipboard.writeText(msg.content);
            this.toast.show(`📋 Copied message #${msg.counter + 1} (raw markdown)!`);
        } catch (error) {
            this.toast.show(`❌ Failed to copy to clipboard: ${error.message}`);
        }
    }

    async #handleViaApi(prompt) {
        const userMsg = document.createElement('user-message');
        userMsg.content = prompt;
        const assistantMsg = document.createElement('assistant-message');

        this.messagesBox.addMessages(userMsg, assistantMsg);
        const base = this.messagesBox.getConversation()?.basemsg ?? null;
        const fullHistory = [...(base ? [base] : []), ...this.messagesBox.getHistory()];
        const totalChars = fullHistory.reduce((sum, m) => sum + (m.content?.length ?? 0), 0);
        assistantMsg.sentChars = totalChars;

        const conversation = this.messagesBox.getConversation() ?? {};

        const selection = this.keyboardBar;

        try {
            const request = new Conversation({
                subject: conversation.agent ?? selection.agent ?? null,
                history: fullHistory,
            });
            await apiClient.streamChatCompletion(
                request,
                {
                    onContent: (token) => assistantMsg.onContent(token),
                    onReasoning: (reasoningToken) => assistantMsg.onReasoning(reasoningToken),
                    onPrefill: (pp) => assistantMsg.onPrefill(pp),
                    onPerformanceTimings: (t) => assistantMsg.onPerformanceTimings(t),
                    onTurnEntries: (entries) => assistantMsg.onTurnEntries(entries),
                },
                {
                    domain: conversation.domain ?? null,
                    prompt: conversation.prompt ?? null,
                }
            );
        } catch (error) {
            assistantMsg?.appendError(error.message);
            throw error;
        }
    }
}

register('clanker-app', ClankerApp);
