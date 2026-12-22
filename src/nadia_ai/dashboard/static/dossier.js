/* NadiaAI — dossier page behaviour: copy buttons, registry form, outcomes, notes. */
(function () {
    const root = document.getElementById('dossier');
    if (!root) return;
    const leadId = root.dataset.lead;
    const toastEl = document.getElementById('toast');
    let toastTimer;

    function toast(msg) {
        toastEl.textContent = msg;
        toastEl.classList.add('show');
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toastEl.classList.remove('show'), 1800);
    }

    /* ── copy to clipboard (works on http://localhost and falls back for older browsers) ── */
    async function copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (e) {
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            let ok = false;
            try { ok = document.execCommand('copy'); } catch (e2) { /* ignore */ }
            ta.remove();
            return ok;
        }
    }

    document.addEventListener('click', async (e) => {
        const btn = e.target.closest('.copy-btn');
        if (!btn || btn.disabled) return;
        const ok = await copyText(btn.dataset.copy || '');
        if (ok) {
            const old = btn.textContent;
            btn.textContent = '✓ Copiado';
            btn.classList.add('copied');
            setTimeout(() => { btn.textContent = old; btn.classList.remove('copied'); }, 1200);
        } else {
            toast('No se pudo copiar: selecciona el texto a mano');
        }
    });

    /* ── refresh server-rendered sections after a write, without losing scroll/form state ── */
    const SECTIONS = ['sec-status', 'sec-registry-history', 'sec-timeline', 'sec-outreach-history'];
    async function refreshSections() {
        try {
            const html = await (await fetch(location.pathname, { cache: 'no-store' })).text();
            const doc = new DOMParser().parseFromString(html, 'text/html');
            SECTIONS.forEach((id) => {
                const fresh = doc.getElementById(id);
                const cur = document.getElementById(id);
                if (fresh && cur) cur.innerHTML = fresh.innerHTML;
            });
        } catch (err) { /* the write already succeeded; a manual reload will show it */ }
    }

    async function api(url, opts) {
        const resp = await fetch(url, opts);
        let data = {};
        try { data = await resp.json(); } catch (e) { /* non-JSON error */ }
        return { ok: resp.ok, data };
    }

    /* ── registry result form (the "15 seconds" path) ── */
    const form = document.getElementById('reg-form');
    const statusEl = document.getElementById('reg-status');
    const ownerBlock = form.querySelector('.owner-only');
    const ownerInput = form.elements.owner_name;

    form.addEventListener('change', (e) => {
        if (e.target.name !== 'result') return;
        statusEl.textContent = '';
        statusEl.className = 'form-status';
        const showOwner = e.target.value === 'owner_confirmed' || e.target.value === 'owner_other';
        ownerBlock.hidden = !showOwner;
        // Confirmed owner is usually the deceased: pre-fill, the agent can overwrite.
        if (e.target.value === 'owner_confirmed' && !ownerInput.value) {
            ownerInput.value = form.dataset.causante || '';
        }
        if (showOwner) ownerInput.focus();
    });

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const fd = new FormData(form);
        if (!fd.get('result')) {
            statusEl.textContent = 'Elige un resultado';
            statusEl.className = 'form-status err';
            return;
        }
        const body = Object.fromEntries(fd.entries());
        if (ownerBlock.hidden) { body.owner_name = ''; body.share = ''; body.property_description = ''; }
        statusEl.textContent = 'Guardando…';
        statusEl.className = 'form-status';
        const { ok, data } = await api(`/api/leads/${leadId}/registry-checks`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        if (!ok) {
            statusEl.textContent = data.error || 'Error al guardar';
            statusEl.className = 'form-status err';
            return;
        }
        statusEl.textContent = '✓ Guardado';
        statusEl.className = 'form-status ok';
        ['owner_name', 'share', 'property_description', 'notes'].forEach((n) => { form.elements[n].value = ''; });
        form.querySelectorAll('input[name=result]').forEach((r) => { r.checked = false; });
        ownerBlock.hidden = true;
        await refreshSections();
        toast('Resultado registrado');
    });

    /* ── undo a registry check ── */
    root.addEventListener('click', async (e) => {
        const btn = e.target.closest('.del-check');
        if (!btn) return;
        if (!confirm('¿Borrar esta comprobación? Cambiará la tasa de titularidad.')) return;
        const { ok, data } = await api(`/api/registry-checks/${btn.dataset.id}`, { method: 'DELETE' });
        if (ok) { await refreshSections(); toast('Comprobación borrada'); }
        else toast(data.error || 'No se pudo borrar');
    });

    /* ── outcome buttons (reuse the board endpoint) ── */
    const LABELS = { no_answer: 'Sin respuesta', interested: 'Interesado', listed: 'Captado',
                     not_interested: 'No interesado', opted_out: 'No contactar' };
    const ocStatus = document.getElementById('oc-status');
    document.querySelectorAll('.outcome-bar .oc-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
            const outcome = btn.dataset.outcome;
            ocStatus.textContent = '…';
            ocStatus.className = 'oc-status';
            const { ok, data } = await api(`/api/leads/${leadId}/outcome`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ outcome, channel: 'call' }),
            });
            if (ok && data.ok) {
                ocStatus.textContent = `✓ ${LABELS[outcome]}`;
                ocStatus.className = 'oc-status ok';
                await refreshSections();
            } else {
                ocStatus.textContent = data.error || 'Error';
                ocStatus.className = 'oc-status err';
            }
        });
    });

    /* ── agent notes ── */
    const notesStatus = document.getElementById('notes-status');
    document.getElementById('save-notes').addEventListener('click', async () => {
        notesStatus.textContent = 'Guardando…';
        notesStatus.className = 'form-status';
        const { ok } = await api(`/api/leads/${leadId}/notes`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ notes: document.getElementById('notes').value }),
        });
        notesStatus.textContent = ok ? '✓ Guardado' : 'Error al guardar';
        notesStatus.className = 'form-status ' + (ok ? 'ok' : 'err');
    });
})();
