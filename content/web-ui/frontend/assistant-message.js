import { BaseComponent, register } from './base-component.js';
import { renderMarkdown } from './markdown-renderer.js';

const html = `
    <details class="reasoning-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60" data-bind-attr="open:reasonContentExpand, hidden:reasoningHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-bind="reasoningIcon"></span>, ctrl+1) Reasoning: <span data-bind="reasoningLength"></span> characters
        </summary>
        <div class="reasoning-body px-3 pt-1 pb-3 text-xs leading-relaxed text-[#9ca3af] font-mono whitespace-pre-wrap" data-bind="reasoning"></div>
    </details>

    <details class="content-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60 w-full text-[#f3f4f6] max-w-[70%]" data-bind-attr="open:messageContentExpand, hidden:contentHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-bind="contentIcon"></span>, ctrl+2) Content: <span data-bind="contentLength"></span> characters
        </summary>
        <div class="content-body markdown-body text-sm text-[#f3f4f6] w-full text-left leading-[1.6] py-2 px-3" data-bind-html="renderedContent"></div>
    </details>

    <div class="stats-footer w-full max-w-[48rem] px-3 pt-2 mt-2 border-t border-[#1f2937]/50 text-xs leading-relaxed text-[#9ca3af] font-mono" data-bind="statsLine"></div>
`;

const className = 'flex flex-col w-full items-start transition-all duration-200 rounded-xl p-2 my-4';
const hostAttrs = { tabindex: '-1' };

class AssistantMessage extends BaseComponent {
    html = html;
    className = className;
    hostAttrs = hostAttrs;

    counter = 0;
    sentChars = 0;


    refs = {
        contentBody: '.content-section .content-body',
    };

    #reasoningStart = null;
    #reasoningEnd = null;
    #contentStart = null;
    #timerId = null;

    boundProps = {
        content: { initial: '' },
        reasoning: { initial: '' },
        prefillData: { initial: null },
        timings: { initial: null },
        phase: { initial: null },
        charsPerToken: { initial: 4 },
        waitingTime: { initial: 0 },
        reasonContentExpand: { initial: false },
        messageContentExpand: { initial: true },
        reasoningIcon: { derive: () => this.reasonContentExpand ? '▼' : '▶' },
        contentIcon: { derive: () => this.messageContentExpand ? '▼' : '▶' },
        reasoningLength: { derive: () => this.reasoning?.length ?? 0 },
        contentLength: { derive: () => this.content?.length ?? 0 },
        reasoningHidden: { derive: () => !this.reasoning },
        contentHidden: { derive: () => !this.content },
        renderedContent: { derive: () => this.content ? renderMarkdown(this.content) : '' },
        statsLine: { derive: () => this.#buildStatsLine() },
    };

    startWaiting() {
        this.phase = null;
        this.waitingTime = 0;
        if (this.#timerId) clearInterval(this.#timerId);
        this.#timerId = setInterval(() => {
            if (!this.isConnected) {
                this.stopWaiting();
                return;
            }
            this.waitingTime++;
        }, 1000);
    }

    stopWaiting() {
        if (this.#timerId) {
            clearInterval(this.#timerId);
            this.#timerId = null;
        }
    }

    toggleReasoning() { this.reasonContentExpand = !this.reasonContentExpand; }

    toggleContent() { this.messageContentExpand = !this.messageContentExpand; }

    onPrefill(pp) {
        this.stopWaiting();
        this.prefillData = pp;
        this.phase = 'prefill';
        if (pp.processed > 0) {
            this.charsPerToken = this.sentChars / pp.processed;
        }
    }

    onReasoning(token) {
        this.stopWaiting();
        const prev = this.reasoning;
        this.reasoning = (this.reasoning ?? '') + String(token ?? '');
        if (this.phase !== 'final') this.phase = 'reasoning';
        if (this.reasoning.length > 0 && prev.length === 0) {
            this.#reasoningStart = performance.now();
        }
        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    onContent(token) {
        this.stopWaiting();
        const prev = this.content;
        this.content = (this.content ?? '') + String(token ?? '');
        if (this.phase !== 'final') this.phase = 'content';
        if (this.content.length > 0 && prev.length === 0) {
            if (this.#reasoningStart != null) this.#reasoningEnd = performance.now();
            this.#contentStart = performance.now();
        }
        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    onPerformanceTimings(timings) {
        this.timings = timings;
        this.phase = 'final';
    }

    #getPrefillPart() {
        if (!this.prefillData) return `Prefill: N/A`;
        const pd = this.prefillData;
        const elapsed = ((pd.time_ms ?? 0) / 1000).toFixed(1);
        const tps = (pd.time_ms > 0 && pd.processed > 0) ? ` · ${Math.round(pd.processed / (pd.time_ms / 1000))} tok/s` : '';
        return `Prefill: ${pd.total} tok · ${elapsed}s${tps}`;
    }

    #buildStatsLine() {
        switch (this.phase) {
            case null:
                return `Waiting for server response ${this.waitingTime} s`;
            case 'prefill': {
                const pd = this.prefillData;
                if (!pd) return `Prefill: N/A`;
                const elapsed = ((pd.time_ms ?? 0) / 1000).toFixed(1);
                const pct = pd.total > 0 ? Math.round((pd.processed / pd.total) * 100) : 0;
                const tps = (pd.time_ms > 0 && pd.processed > 0) ? Math.round(pd.processed / (pd.time_ms / 1000)) : 0;
                return `Prefill: ${pd.processed}/${pd.total} tok (${pct}%) · ${elapsed}s  🕛 ${tps} tok/s`;
            }
            case 'reasoning': {
                const parts = [this.#getPrefillPart()];
                const rElapsed = ((performance.now() - this.#reasoningStart) / 1000).toFixed(1);
                const rTok = Math.round(this.reasoning.length / this.charsPerToken);
                const rTps = rElapsed > 0 ? Math.round(rTok / rElapsed) : 0;
                parts.push(`Reasoning: ~${rTok} t · ${rElapsed}s  🕛 ${rTps} tok/s`);
                return parts.join(' │ ');
            }
            case 'content': {
                const parts = [this.#getPrefillPart()];
                if (this.reasoning.length > 0) {
                    const rEnd = this.#reasoningEnd ?? performance.now();
                    const rElapsed = ((rEnd - this.#reasoningStart) / 1000).toFixed(1);
                    const rTok = Math.round(this.reasoning.length / this.charsPerToken);
                    parts.push(`Reasoning: ~${rTok} t · ${rElapsed}s`);
                }
                const cElapsed = ((performance.now() - this.#contentStart) / 1000).toFixed(1);
                const cTok = Math.round(this.content.length / this.charsPerToken);
                const cTps = cElapsed > 0 ? Math.round(cTok / cElapsed) : 0;
                parts.push(`Content: ~${cTok} t · ${cElapsed}s  🕛 ${cTps} tok/s`);
                return parts.join(' │ ');
            }
            case 'final': {
                const parts = [this.#getPrefillPart()];
                if (this.reasoning.length > 0) {
                    const rEnd = this.#reasoningEnd ?? performance.now();
                    const rElapsed = ((rEnd - this.#reasoningStart) / 1000).toFixed(1);
                    const rTok = Math.round(this.reasoning.length / this.charsPerToken);
                    parts.push(`Reasoning: ~${rTok} t · ${rElapsed}s`);
                }
                const cElapsed = ((performance.now() - this.#contentStart) / 1000).toFixed(1);
                const cTok = Math.round(this.content.length / this.charsPerToken);
                let finalTps = '';
                if (this.timings && this.timings.predicted_per_second) {
                    finalTps = ` · ${Math.round(this.timings.predicted_per_second)} tok/s`;
                }
                parts.push(`Content: ~${cTok} t · ${cElapsed}s${finalTps}`);
                return parts.join(' │ ');
            }
            default:
                return '';
        }
    }

    appendError(message) {
        this.content += `\n[Error: ${message}]`;
        this.contentBody.classList.remove('text-[#f3f4f6]');
        this.contentBody.classList.add('text-[#f87171]');
    }

    setSelected(selected) {
        this.classList.toggle('bg-[#111827]/80', Boolean(selected));
        this.classList.toggle('shadow-[0_0_0_1px_#10b981]', Boolean(selected));
    }

    scrollIntoView(options = {}) { super.scrollIntoView({ behavior: 'smooth', block: 'nearest', ...options }); }
}

register('assistant-message', AssistantMessage);