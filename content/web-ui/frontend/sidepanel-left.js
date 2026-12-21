import { EzUI, register } from './ez-ui.js';
import { apiClient } from './api-client.js';

const html = `
    <div class="text-sm font-bold text-[#34d399] tracking-wider uppercase border-b border-[#1f2937] pb-2">
        GPU Box Mode
    </div>

    <div class="flex flex-col gap-3">

        <button
            type="button"
            data-mode="desktop"
            class="w-full p-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#dc2626] hover:bg-[#ef4444]"
        >
            🖥️ Desktop
        </button>

        <button
            type="button"
            data-mode="llama"
            class="w-full p-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#059669] hover:bg-[#10b981]"
        >
            🤖 Llama
        </button>

        <button
            type="button"
            data-mode="strata"
            class="w-full p-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#2563eb] hover:bg-[#3b82f6]"
        >
            🤖 Strata
        </button>

        <button
            type="button"
            data-mode="basalt"
            class="w-full p-3 font-bold text-sm border-none rounded-lg cursor-pointer transition-colors text-white bg-[#7c3aed] hover:bg-[#8b5cf6]"
        >
            🤖 Basalt
        </button>

        <div
            id="status"
            role="status"
            aria-live="polite"
            data-link="textContent:status"
            class="mt-4 p-3 bg-[#030712] rounded-lg border border-[#1f2937]/60 text-xs text-[#9ca3af] font-mono text-center"
        >
            Ready
        </div>

    </div>
`;

const className = 'hidden lg:flex flex-col bg-[#111827] p-6 gap-4 overflow-y-auto border-r border-[#1f2937] w-full h-full';
const hostAttrs = { role: 'complementary' };

class SidepanelLeft extends EzUI {
    html = html;
    className = className;
    hostAttrs = hostAttrs;

    bindings = {
        status: 'Ready',
    };

    listeners = [
        { target: 'self', event: 'click', handler: (e) => { const btn = e.target.closest('[data-mode]'); if (btn) this.#switchMode(btn.dataset.mode); } },
    ];

    // Keyed on the box's response.mode, which the spec constrains to these four
    // values. The data-mode attributes now agree with these keys.
    #statusLabels = {
        desktop: 'Desktop',
        llama: 'Llama',
        strata: 'Strata',
        basalt: 'Basalt'
    };

    async #switchMode(mode) {
        this.status = 'Switching...';

        try {
            const response = await apiClient.switchMode(mode);
            this.status = this.#statusLabels[response.mode] ?? response.mode;
        } catch (error) {
            this.status = error.message || 'Error communicating with server.';
        }
    }
}

register('sidepanel-left', SidepanelLeft);